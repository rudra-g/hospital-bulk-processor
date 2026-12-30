"""Database tables and connections."""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, DateTime, Engine, ForeignKey, Text, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import InternalError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

from app.config import get_settings


class BatchStatus(StrEnum):
    VALID = "valid"  # checked only, never saved
    REJECTED = "rejected"
    QUEUED = "queued"
    PROCESSING = "processing"
    ACTIVATING = "activating"
    COMPLETED = "completed"
    PARTIALLY_FAILED = "partially_failed"
    FAILED = "failed"
    ACTIVATION_FAILED = "activation_failed"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    CANCEL_FAILED = "cancel_failed"


UNFINISHED = (
    BatchStatus.QUEUED,
    BatchStatus.PROCESSING,
    BatchStatus.ACTIVATING,
    BatchStatus.CANCELLING,
)


class RowStatus(StrEnum):
    PENDING = "pending"
    CREATING = "creating"
    CREATED = "created"
    CREATED_AND_ACTIVATED = "created_and_activated"
    FAILED = "failed"
    CANCELLED = "cancelled"


NOT_CREATED_YET = (RowStatus.PENDING, RowStatus.CREATING)
CREATED = (RowStatus.CREATED, RowStatus.CREATED_AND_ACTIVATED)

# Each process keeps this many open. docker-compose.yml sets how many Postgres allows in total.
CONNECTIONS_PER_PROCESS = 10
WAIT_FOR_CONNECTION_SECONDS = 10
# Fail quickly and visibly. No query here should take long.
CONNECT_SECONDS = 5
QUERY_MILLISECONDS = 10_000

# Postgres raises an InternalError when it ends a transaction that was idle for too long.
DATABASE_DOWN = (OperationalError, InternalError, PoolTimeoutError)


def now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map = {  # noqa: RUF012
        datetime: DateTime(timezone=True),
        str: Text,
        dict: JSONB(none_as_null=True),
    }


class Work:
    """What a unit of work needs, so that any worker can take it over. Rows and batches share it."""

    tries: Mapped[int] = mapped_column(default=0)
    claim_token: Mapped[UUID | None]
    claim_expires_at: Mapped[datetime | None]
    next_try_at: Mapped[datetime | None]

    def claim(self) -> UUID:
        self.tries += 1
        self.claim_token = uuid4()
        self.claim_expires_at = now() + timedelta(seconds=get_settings().claim_expiry_seconds)
        self.next_try_at = None
        return self.claim_token

    def release(self) -> None:
        self.claim_token = None
        self.claim_expires_at = None

    def start_over(self) -> None:
        self.release()
        self.tries = 0
        self.next_try_at = None

    @property
    def was_abandoned(self) -> bool:
        return self.claim_expires_at is not None and self.claim_expires_at <= now()


class Batch(Work, Base):
    __tablename__ = "batches"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    status: Mapped[str] = mapped_column(index=True)
    error: Mapped[dict | None]
    total: Mapped[int]
    file_name: Mapped[str | None]  # only shown, never used as a path
    file_hash: Mapped[str]
    idempotency_key: Mapped[str | None] = mapped_column(unique=True)
    # Missing hospitals are recreated once per run, so that we cannot loop forever.
    recreated: Mapped[bool] = mapped_column(default=False)
    client: Mapped[str | None]  # the uploader's address, so that people can take turns
    # Set when a create may still arrive after we gave up on it, so we look again later.
    late_checks_left: Mapped[int] = mapped_column(default=0)
    check_again_at: Mapped[datetime | None] = mapped_column(index=True)
    created_at: Mapped[datetime] = mapped_column(index=True)
    started_at: Mapped[datetime]  # of the latest run, so a resume changes it
    deadline_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]

    rows: Mapped[list["BatchRow"]] = relationship(
        order_by="BatchRow.number", cascade="all, delete-orphan"
    )


class BatchRow(Work, Base):
    __tablename__ = "batch_rows"

    batch_id: Mapped[UUID] = mapped_column(ForeignKey("batches.id"), primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    line: Mapped[int]
    name: Mapped[str]
    address: Mapped[str]
    phone: Mapped[str | None]
    match_key: Mapped[str] = mapped_column(index=True)
    status: Mapped[str] = mapped_column(default=RowStatus.PENDING)
    hospital_id: Mapped[int | None] = mapped_column(BigInteger)
    sent_at: Mapped[datetime | None] = mapped_column(index=True)  # when the last create began
    # True once we may have sent a create, so the hospital might exist without us knowing.
    attempted: Mapped[bool] = mapped_column(default=False)
    error: Mapped[dict | None]


class Pace(Base):
    """How fast we may create hospitals. There is only one row. See `app/pace.py`."""

    __tablename__ = "pace"

    id: Mapped[int] = mapped_column(primary_key=True)
    per_minute: Mapped[int]
    lowest: Mapped[int]  # as slow as the current burst of refusals may make us
    paused_until: Mapped[datetime | None]
    # When we first sent as many as allowed without a refusal since.
    full_since: Mapped[datetime | None]


class UploadCount(Base):
    """How many uploads, checks, resumes and cancels one address sent within one minute.

    The sweeper deletes old ones.
    """

    __tablename__ = "upload_counts"

    client: Mapped[str] = mapped_column(primary_key=True)
    minute: Mapped[datetime] = mapped_column(primary_key=True)
    count: Mapped[int]


@lru_cache
def engine() -> Engine:
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        hide_parameters=True,  # or errors would put uploaded data in the logs
        # They stay open, because reopening them is slow when many users arrive at once.
        pool_size=CONNECTIONS_PER_PROCESS,
        max_overflow=0,
        pool_timeout=WAIT_FOR_CONNECTION_SECONDS,
        connect_args={
            "connect_timeout": CONNECT_SECONDS,
            "options": f"-c statement_timeout={QUERY_MILLISECONDS} "
            # So that a worker that froze cannot hold a lock for ever.
            f"-c idle_in_transaction_session_timeout={QUERY_MILLISECONDS}",
        },
    )


def session() -> Session:
    return Session(engine(), expire_on_commit=False)

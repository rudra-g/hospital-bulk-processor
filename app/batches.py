"""The rules of a batch: who may work on it, what state it is in, and what happens next.

Every change locks the batch first. Without that, two workers finishing the last two rows could
each see the other as unfinished, and nobody would finish the batch. The lock is held only for a
few milliseconds, and never during a call to the hospital directory.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

import structlog
from sqlalchemy import ColumnElement, Row, Select, func, literal, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload

from app import metrics, pace
from app.config import SECONDS_DECIMALS, get_settings
from app.csv_file import HospitalRow, ParsedFile, check_rows, printable
from app.db import (
    CREATED,
    NOT_CREATED_YET,
    UNFINISHED,
    Batch,
    BatchRow,
    BatchStatus,
    RowStatus,
    now,
    session,
)
from app.errors import CANCEL_AGAIN, ApiError, Code, Problem, problem

log = structlog.get_logger(__name__)

QUEUE_FULL_RETRY_SECONDS = 30  # when a person or the service has too many unfinished batches
LONGEST_FILE_NAME = 255
MOST_EARLIER_ROWS = 1000  # when looking for duplicates
# Much longer than a minute, or everyone looks new each time that the pace lets more rows go.
TURNS_REMEMBERED = timedelta(hours=1)
# Each hospital still to create counts like uploading the file this much later. So small files
# overtake big ones, but a file with 20 hospitals can be overtaken for less than 5 minutes.
DELAY_PER_HOSPITAL = timedelta(seconds=15)

RESUMABLE = (
    BatchStatus.REJECTED,
    BatchStatus.PARTIALLY_FAILED,
    BatchStatus.FAILED,
    BatchStatus.ACTIVATION_FAILED,
)
CANCELLABLE = (
    BatchStatus.QUEUED,
    BatchStatus.PROCESSING,
    BatchStatus.ACTIVATING,
    BatchStatus.PARTIALLY_FAILED,
    BatchStatus.FAILED,
    BatchStatus.ACTIVATION_FAILED,
    BatchStatus.CANCEL_FAILED,
)


@dataclass(frozen=True)
class Claim:
    """Proof that a worker holds a row or a batch. Results count only while the token matches."""

    batch_id: UUID
    token: UUID
    rows: tuple[HospitalRow, ...]
    row_number: int | None = None  # None for a whole batch
    # True if an earlier try may have created the hospital.
    may_exist: bool = False
    # For a whole batch: the directory IDs we have on record, by row number.
    hospital_ids: dict[int, int] = field(default_factory=dict)
    cancelling: bool = False


# Reading


def get(batch_id: UUID) -> Batch:
    with session() as db:
        # One query, so that the batch and its rows are always from the same moment.
        batch = db.scalar(select(Batch).where(Batch.id == batch_id).options(joinedload(Batch.rows)))
    if batch is None:
        raise ApiError(Code.BATCH_NOT_FOUND)
    return batch


def recent(limit: int) -> list[Batch]:
    """The latest uploads, newest first."""
    with session() as db:
        return list(
            db.scalars(
                select(Batch)
                .order_by(Batch.created_at.desc())
                .limit(limit)
                .options(selectinload(Batch.rows))
            )
        )


def created_before(match_keys: list[str]) -> Sequence[Row]:
    """Rows of earlier batches that made, or are making, any of these hospitals. Newest first."""
    with session() as db:
        return db.execute(
            select(BatchRow.match_key, BatchRow.batch_id, Batch.status.label("batch_status"))
            .join(Batch, Batch.id == BatchRow.batch_id)
            .where(
                BatchRow.match_key.in_(match_keys),
                BatchRow.status.in_((*CREATED, *NOT_CREATED_YET)),
                Batch.status != BatchStatus.REJECTED,
            )
            .order_by(Batch.created_at.desc())
            .limit(MOST_EARLIER_ROWS)
        ).all()


def status_of(batch_id: UUID) -> str | None:
    with session() as db:
        return db.scalar(select(Batch.status).where(Batch.id == batch_id))


def count_unfinished() -> tuple[int, int]:
    """How many batches are in progress, and how many of their rows are not created yet."""
    waiting = func.count().filter(BatchRow.status.in_(NOT_CREATED_YET))
    with session() as db:
        batches, rows = db.execute(
            select(func.count(Batch.id.distinct()), waiting)
            .join(Batch.rows)
            .where(Batch.status.in_(UNFINISHED))
        ).one()
        return batches, rows


def unfinished_ids() -> list[UUID]:
    with session() as db:
        return list(
            db.scalars(
                select(Batch.id).where(Batch.status.in_(UNFINISHED)).order_by(Batch.started_at)
            )
        )


@contextmanager
def _locked(batch_id: UUID) -> Iterator[Batch]:
    with session() as db, db.begin():
        batch = db.get(Batch, batch_id, with_for_update=True)
        if batch is None:
            raise ApiError(Code.BATCH_NOT_FOUND)
        yield batch


@contextmanager
def _finished_work(claim: Claim) -> Iterator[Batch | None]:
    """Locks the batch and ends the claim. Gives None if another worker has taken over since."""
    with _locked(claim.batch_id) as batch:
        work = _row(batch, claim.row_number) if claim.row_number else batch
        if work.claim_token != claim.token:
            log.warning("late_result_ignored", row=claim.row_number)
            yield None
        else:
            work.release()
            yield batch


# Starting, resuming and cancelling


def start(
    parsed: ParsedFile, file_name: str | None, file_hash: str, key: str | None, client: str | None
) -> UUID:
    """Saves an upload. Rejected files are saved too, so that they can be corrected."""
    if key and (existing := _find_by_key(key, file_hash)):
        return existing
    if parsed.valid:
        _refuse_if_full(client)

    batch = build(parsed, file_name)
    batch.file_hash, batch.idempotency_key, batch.client = file_hash, key, client
    try:
        with session() as db, db.begin():
            db.add(batch)
    except IntegrityError:
        # The same key arrived twice at once, and the other request won.
        if key and (existing := _find_by_key(key, file_hash)):
            return existing
        raise

    log.info("batch_received", batch_id=str(batch.id), status=batch.status, rows=batch.total)
    if not parsed.valid:
        metrics.BATCHES.labels(BatchStatus.REJECTED).inc()
    return batch.id


def build(parsed: ParsedFile, file_name: str | None) -> Batch:
    """Makes a batch without saving it."""
    started = now()
    return Batch(
        status=BatchStatus.QUEUED if parsed.valid else BatchStatus.REJECTED,
        error=_dump(parsed.problem),
        total=parsed.total,
        file_name=printable(file_name)[:LONGEST_FILE_NAME] if file_name else None,
        created_at=started,
        started_at=started,
        deadline_at=_deadline(),
        finished_at=None if parsed.valid else started,
        rows=[
            BatchRow(
                number=row.number,
                line=row.line,
                name=_shorten(row.name),
                address=_shorten(row.address),
                phone=_shorten(row.phone) if row.phone else None,
                match_key=row.match_key,
                status=RowStatus.FAILED if row.problem else RowStatus.PENDING,
                error=_dump(row.problem),
            )
            for row in parsed.rows
        ],
    )


def _shorten(value: str) -> str:
    """Safe to store. A value that we cut stays too long, so it can never pass for a good one."""
    longest = get_settings().max_field_length
    value = printable(value)
    return value if len(value) <= longest else f"{value[:longest]}…"


def resume(batch_id: UUID, corrections: ParsedFile | None) -> None:
    """Retries whatever failed. Corrections either all work, or change nothing."""
    # Before locking, because this needs a connection of its own.
    _refuse_if_full(get(batch_id).client)
    with _locked(batch_id) as batch:
        if batch.status not in RESUMABLE:
            raise ApiError(Code.CANNOT_RESUME, status=_words(batch.status))
        if batch.status == BatchStatus.REJECTED:
            if not batch.rows:
                raise ApiError(Code.NEEDS_NEW_UPLOAD)
            if corrections is None:
                raise ApiError(Code.NEEDS_CORRECTIONS)
        if corrections:
            _correct(batch, corrections)

        batch.status = BatchStatus.QUEUED
        batch.recreated = False
        _restart(batch)
        for row in batch.rows:
            if row.status not in CREATED:
                row.start_over()
                row.status, row.error = RowStatus.PENDING, None
        log.info("batch_resumed", batch_id=str(batch.id))
        # With nothing left to create, this goes straight to activation.
        _advance(batch)


def cancel(batch_id: UUID) -> None:
    with _locked(batch_id) as batch:
        if batch.status == BatchStatus.CANCELLING:
            return
        if batch.status not in CANCELLABLE:
            raise ApiError(Code.CANNOT_CANCEL, status=_words(batch.status))
        for row in batch.rows:
            if row.status in (RowStatus.PENDING, RowStatus.FAILED):
                row.status, row.error = RowStatus.CANCELLED, None
        batch.status = BatchStatus.CANCELLING
        _restart(batch)
        log.info("batch_cancelling", batch_id=str(batch.id))


# Creating hospitals


def claim_next_rows(most: int) -> list[Claim]:
    """Takes the rows that should go next, whichever files they are in, if we may send any now."""
    with session() as db, db.begin():
        saved_pace = pace.lock(db)
        chosen = [tuple(row) for row in db.execute(_waiting_rows_in_order().limit(most))]
        if chosen:
            chosen = chosen[: pace.room(db, saved_pace)]
        if not chosen:
            return []
        ids = {batch_id for batch_id, _ in chosen}
        locked = select(Batch).where(Batch.id.in_(ids)).order_by(Batch.id).with_for_update()
        batches = {batch.id: batch for batch in db.scalars(locked)}
        # Leaves out rows of a batch that was cancelled or ended just before we locked it.
        still_waiting = select(BatchRow).where(
            tuple_(BatchRow.batch_id, BatchRow.number).in_(chosen),
            BatchRow.status == RowStatus.PENDING,
        )
        return [_start_row(batches[row.batch_id], row) for row in db.scalars(still_waiting)]


def _waiting_rows_in_order() -> Select[tuple[UUID, int]]:
    """A file is worth nothing until all of its hospitals exist, so files that have begun go first.

    Then people take turns, one file each: whoever has the fewest files under way goes first. Among
    those, size and waiting time decide together. Small files first gives the shortest wait on
    average, and counting the time means that a big one cannot be overtaken forever. A person's wait
    begins again whenever they are served.
    """
    begun = Batch.status == BatchStatus.PROCESSING
    to_create = (  # not the total, because a resumed file may have only one left
        select(func.count())
        .where(BatchRow.batch_id == Batch.id, BatchRow.status.in_(NOT_CREATED_YET))
        .scalar_subquery()
    )
    delay = to_create * literal(DELAY_PER_HOSPITAL)
    files = (
        select(
            Batch.id,
            Batch.client,
            Batch.started_at,
            delay.label("delay"),
            begun.label("begun"),
            func.count().filter(begun).over(partition_by=Batch.client).label("under_way"),
            func.row_number()
            .over(partition_by=(Batch.client, begun), order_by=(Batch.started_at + delay, Batch.id))
            .label("turn"),
        )
        .where(Batch.status.in_((BatchStatus.QUEUED, BatchStatus.PROCESSING)))
        .subquery()
    )
    served = (
        select(Batch.client, func.max(BatchRow.sent_at).label("at"))
        .join(Batch.rows)
        .where(BatchRow.sent_at > now() - TURNS_REMEMBERED)
        .group_by(Batch.client)
        .subquery()
    )
    return (
        select(BatchRow.batch_id, BatchRow.number)
        .join(files, files.c.id == BatchRow.batch_id)
        .outerjoin(served, served.c.client == files.c.client)
        .where(BatchRow.status == RowStatus.PENDING, _is_due(BatchRow))
        .order_by(
            files.c.begun.desc(),
            files.c.under_way + files.c.turn,
            func.greatest(files.c.started_at, served.c.at) + files.c.delay,
            files.c.id,
            BatchRow.number,
        )
    )


def row_created(claim: Claim, hospital_id: int) -> None:
    with _finished_work(claim) as batch:
        if batch:  # Otherwise the final check, or a late one, deletes any extra hospital.
            row = _row(batch, claim.row_number)
            row.status, row.hospital_id, row.error = RowStatus.CREATED, hospital_id, None
            _advance(batch)


def row_failed(claim: Claim, why: Problem) -> None:
    with _finished_work(claim) as batch:
        if batch is None:
            return
        row = _row(batch, claim.row_number)
        if why.code in (Code.DIRECTORY_TIMEOUT, Code.DIRECTORY_UNAVAILABLE):
            _expect_late_hospitals(batch)
        if batch.status == BatchStatus.CANCELLING:
            row.status = RowStatus.CANCELLED
        elif why.can_retry and row.tries < get_settings().max_tries:
            row.status = RowStatus.PENDING
            _retry(row, why)
        else:
            row.status, row.error = RowStatus.FAILED, _dump(_with_tries(why, row.tries))
            log.warning("row_failed", code=why.code, tries=row.tries)
            _advance(batch)


def row_refused(claim: Claim) -> None:
    """Puts a row back because the directory is accepting no more for now."""
    with _finished_work(claim) as batch:
        if batch:
            row = _row(batch, claim.row_number)
            _give_back(batch, row)
            row.sent_at, row.attempted = None, claim.may_exist  # because nothing was created


# Finishing the batch


def claim_next_batch() -> Claim | None:
    """Takes a batch that is ready to be activated or removed."""
    # Creates that are still running must end first, or they could land after a delete.
    still_creating = (
        select(BatchRow.number)
        .where(BatchRow.batch_id == Batch.id, BatchRow.status == RowStatus.CREATING)
        .exists()
    )
    with session() as db, db.begin():
        batch = db.scalar(
            select(Batch)
            .where(
                Batch.status.in_((BatchStatus.ACTIVATING, BatchStatus.CANCELLING)),
                Batch.claim_token.is_(None),
                _is_due(Batch),
                ~still_creating,
            )
            .order_by(Batch.started_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if batch is None:
            return None
        return Claim(
            batch.id,
            batch.claim(),
            tuple(map(_plain, batch.rows)),
            hospital_ids={r.number: r.hospital_id for r in batch.rows if r.hospital_id is not None},
            cancelling=batch.status == BatchStatus.CANCELLING,
        )


def batch_activated(claim: Claim, hospital_ids: dict[int, int]) -> None:
    with _finished_work(claim) as batch:
        if batch:
            for row in batch.rows:
                row.status = RowStatus.CREATED_AND_ACTIVATED
                row.hospital_id = hospital_ids[row.number]
            _finish(batch, BatchStatus.COMPLETED)


def rows_missing(claim: Claim, missing: list[int]) -> None:
    """The directory lost hospitals that it had confirmed, so create them again, once."""
    with _finished_work(claim) as batch:
        if batch is None:
            return
        if batch.recreated:
            _finish(batch, BatchStatus.ACTIVATION_FAILED, problem(Code.BATCH_MISMATCH))
            return
        log.warning("hospitals_missing", rows=missing)
        batch.recreated = True
        batch.status = BatchStatus.PROCESSING
        for number in missing:
            row = _row(batch, number)
            row.start_over()
            row.status, row.hospital_id = RowStatus.PENDING, None


def batch_removed(claim: Claim) -> None:
    with _finished_work(claim) as batch:
        if batch:
            for row in batch.rows:
                row.status, row.hospital_id = RowStatus.CANCELLED, None
            _finish(batch, BatchStatus.CANCELLED)


def batch_step_failed(claim: Claim, why: Problem) -> None:
    with _finished_work(claim) as batch:
        if batch is None:
            return
        if batch.tries < get_settings().max_tries:
            _retry(batch, why)
        else:
            _finish(batch, _failure_status(batch), _with_tries(why, batch.tries))


def next_late_check() -> UUID | None:
    """An ended batch that should be looked at again, in case a hospital arrived late."""
    with session() as db, db.begin():
        batch = db.scalar(
            select(Batch)
            .where(Batch.check_again_at <= now())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if batch is None:
            return None
        # The same check comes again, unless `late_check_done` says that this one worked.
        batch.check_again_at = _late_check_time(batch)
        return batch.id


def late_check_done(batch_id: UUID) -> None:
    with _locked(batch_id) as batch:
        batch.late_checks_left = max(batch.late_checks_left - 1, 0)
        batch.check_again_at = _late_check_time(batch)


# Recovery


def recover(batch_id: UUID) -> None:
    """Frees work that a dead worker was holding, and ends the batch if it is out of time."""
    with _locked(batch_id) as batch:
        for work in (batch, *batch.rows):
            if work.was_abandoned:
                work.release()
                number = None if work is batch else work.number
                log.warning("work_recovered", batch_id=str(batch.id), row=number)
                if work is not batch:
                    _give_back(batch, work)
                    _expect_late_hospitals(batch)

        if batch.status == BatchStatus.QUEUED or batch.deadline_at > now():
            return
        why = problem(Code.OUT_OF_TIME)
        if batch.status == BatchStatus.PROCESSING:
            for row in batch.rows:
                if row.status == RowStatus.PENDING:
                    row.status, row.error = RowStatus.FAILED, _dump(why)
                    log.warning(
                        "row_failed", batch_id=str(batch.id), code=why.code, tries=row.tries
                    )
            # Creates that are still running may finish. The last one ends the batch.
            _advance(batch)
        elif batch.claim_token is None and not _any(batch, RowStatus.CREATING):
            _finish(batch, _failure_status(batch), why)


# Helpers. Those that change a batch expect it to be locked.


def _advance(batch: Batch) -> None:
    """Moves the batch on, if all of its rows are done."""
    if batch.status == BatchStatus.CANCELLING or _any(batch, *NOT_CREATED_YET):
        return
    if _any(batch, RowStatus.FAILED):
        some = _any(batch, *CREATED)
        _finish(batch, BatchStatus.PARTIALLY_FAILED if some else BatchStatus.FAILED)
    else:
        batch.status = BatchStatus.ACTIVATING
        batch.start_over()


def _start_row(batch: Batch, row: BatchRow) -> Claim:
    if batch.status == BatchStatus.QUEUED:
        batch.status = BatchStatus.PROCESSING
        batch.deadline_at = _deadline()  # waiting for its turn does not count
    row.status = RowStatus.CREATING
    row.sent_at = now()
    may_exist, row.attempted = row.attempted, True
    return Claim(batch.id, row.claim(), (_plain(row),), row.number, may_exist)


def _give_back(batch: Batch, row: BatchRow) -> None:
    """Ends a try that was not the row's fault, so it does not count."""
    row.tries -= 1
    cancelling = batch.status == BatchStatus.CANCELLING
    row.status = RowStatus.CANCELLED if cancelling else RowStatus.PENDING


def _restart(batch: Batch) -> None:
    """Gives the batch a fresh clock. Any claim ends, so a worker still busy with it is ignored."""
    batch.start_over()
    batch.error = None
    batch.started_at = now()
    batch.deadline_at = _deadline()
    batch.finished_at = None


def _expect_late_hospitals(batch: Batch) -> None:
    batch.late_checks_left = len(get_settings().late_check_delays_seconds)


def _late_check_time(batch: Batch) -> datetime | None:
    delays = get_settings().late_check_delays_seconds
    if not delays or not batch.late_checks_left:
        return None
    # Counted from the end, so that shortening the setting cannot break batches that are waiting.
    delays = delays[-batch.late_checks_left :]
    return now() + timedelta(seconds=delays[0])


def _finish(batch: Batch, status: BatchStatus, why: Problem | None = None) -> None:
    if why and status == BatchStatus.CANCEL_FAILED:
        why = why.model_copy(update={"how_to_fix": CANCEL_AGAIN})  # it cannot be resumed
    batch.status = status
    batch.error = _dump(why)
    batch.finished_at = now()
    # Otherwise the hospitals can still be resumed or cancelled, and both look at all of them.
    if status in (BatchStatus.COMPLETED, BatchStatus.CANCELLED):
        batch.check_again_at = _late_check_time(batch)
    seconds = (batch.finished_at - batch.started_at).total_seconds()
    metrics.BATCHES.labels(status).inc()
    metrics.BATCH_SECONDS.observe(seconds)
    log.info(
        "batch_finished",
        batch_id=str(batch.id),
        status=status,
        seconds=round(seconds, SECONDS_DECIMALS),
        code=why.code if why else None,
    )


def _is_due(work: type[Batch] | type[BatchRow]) -> ColumnElement[bool]:
    return or_(work.next_try_at.is_(None), work.next_try_at <= now())


def _retry(work: Batch | BatchRow, why: Problem) -> None:
    delay = get_settings().retry_delays_seconds[work.tries - 1]
    work.next_try_at = now() + timedelta(seconds=delay)
    log.warning("retry_planned", code=why.code, tries=work.tries, delay=delay)


def _refuse_if_full(client: str | None) -> None:
    settings = get_settings()
    with session() as db:
        count, own = db.execute(
            select(func.count(), func.count().filter(Batch.client == client)).where(
                Batch.status.in_(UNFINISHED)
            )
        ).one()
    # Uploads arriving together can pass this at the same time. A small overshoot is harmless.
    if own >= settings.max_queued_batches_per_user:
        raise ApiError(
            Code.TOO_MANY_UNFINISHED,
            retry_after=QUEUE_FULL_RETRY_SECONDS,
            limit=settings.max_queued_batches_per_user,
        )
    if count >= settings.max_queued_batches:
        raise ApiError(Code.QUEUE_FULL, retry_after=QUEUE_FULL_RETRY_SECONDS)


def _find_by_key(key: str, file_hash: str) -> UUID | None:
    with session() as db:
        batch = db.scalar(select(Batch).where(Batch.idempotency_key == key))
    if batch and batch.file_hash != file_hash:
        raise ApiError(Code.KEY_REUSED)
    return batch.id if batch else None


def _correct(batch: Batch, corrections: ParsedFile) -> None:
    def refuse(reason: str) -> ApiError:
        return ApiError(Code.BAD_CORRECTIONS, reason=reason)

    if corrections.problem:
        raise refuse(corrections.problem.message)
    failed = {row.number: row for row in batch.rows if row.status == RowStatus.FAILED}
    sent = {row.number: row for row in corrections.rows}
    if len(sent) != len(corrections.rows):
        raise refuse("A row number appears twice.")
    if unexpected := sent.keys() - failed.keys():
        raise refuse(f"Row {min(unexpected)} did not fail, so it cannot be changed.")
    if batch.status == BatchStatus.REJECTED and (left := failed.keys() - sent.keys()):
        raise refuse(f"Row {min(left)} is missing. To leave it out, upload a new file.")

    for number, row in sent.items():
        before = failed[number]
        if before.error["code"] == Code.EXTRA_VALUES and row.key == _plain(before).key:
            raise refuse(
                f"Row {number} had more values than columns, and what was left out is missing."
            )

    # Check every row together, because a correction could duplicate another row.
    merged = [sent.get(row.number) or _plain(row) for row in batch.rows]
    check_rows(merged, get_settings().max_field_length)
    if faults := [f"Row {row.number}: {row.problem.message}" for row in merged if row.problem]:
        raise refuse(" ".join(faults))
    for number, row in sent.items():
        failed[number].name, failed[number].address, failed[number].phone = row.key
        failed[number].match_key = row.match_key


def _failure_status(batch: Batch) -> BatchStatus:
    cancelling = batch.status == BatchStatus.CANCELLING
    return BatchStatus.CANCEL_FAILED if cancelling else BatchStatus.ACTIVATION_FAILED


def _with_tries(why: Problem, tries: int) -> Problem:
    if tries <= 1:
        return why
    return why.model_copy(update={"message": f"{why.message} We tried {tries} times."})


def _any(batch: Batch, *statuses: RowStatus) -> bool:
    return any(row.status in statuses for row in batch.rows)


def _row(batch: Batch, number: int | None) -> BatchRow:
    return next(row for row in batch.rows if row.number == number)


def _plain(row: BatchRow) -> HospitalRow:
    return HospitalRow(row.number, row.line, row.name, row.address, row.phone)


def _dump(why: Problem | None) -> dict | None:
    return why.model_dump() if why else None


def _deadline() -> datetime:
    return now() + timedelta(seconds=get_settings().batch_deadline_seconds)


def _words(status: str) -> str:
    return status.replace("_", " ")

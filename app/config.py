"""Every setting in one place. Override any of them with an environment variable."""

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Self

from pydantic import Field, HttpUrl, PositiveFloat, PositiveInt, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DIRECTORY_CONNECT_SECONDS = 5
# Check whether the hospital exists, then create it. An activation can need more calls, but doing
# it twice is harmless.
CALLS_PER_TRY = 2
CLAIM_SPARE_SECONDS = 5
BYTES_PER_KB = 1024
SECONDS_DECIMALS = 2  # for times that people read


class Mode(StrEnum):
    AUTO = "auto"
    SYNC = "sync"
    ASYNC = "async"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Services
    hospital_api_url: HttpUrl = HttpUrl("https://hospital-directory.onrender.com")
    database_url: str = "postgresql+psycopg://hospital:hospital@localhost:5432/hospital"

    # Each process can use its own core. Python runs only one thread at a time within a process.
    web_processes: PositiveInt = 2
    worker_processes: PositiveInt = 4

    # Uploads
    max_rows: PositiveInt = 20
    max_file_kb: PositiveInt = 256
    max_field_length: PositiveInt = 255
    uploads_per_minute: PositiveInt = 200  # the page sends each file up to three times
    max_queued_batches: PositiveInt = 100
    max_queued_batches_per_user: PositiveInt = 40

    # Waiting for results
    auto_wait_seconds: PositiveFloat = 60

    # Calls to the hospital directory
    max_concurrent_calls: PositiveInt = 40  # shared by all worker processes
    # Where to begin. From then on, `pace.py` follows what the directory accepts. The live one says
    # that it allows 30, but refused only 2 of 110 at this rate.
    first_creates_per_minute: PositiveInt = 60
    max_creates_per_minute: PositiveInt = 600
    # Generous, because a busy directory makes creates wait. Giving up on one does not stop it.
    request_timeout_seconds: PositiveFloat = 30
    # NoDecode lets us write "5,15,30,60" instead of a JSON list.
    retry_delays_seconds: Annotated[tuple[PositiveFloat, ...], NoDecode] = (5, 15, 30, 60, 120, 300)

    # Recovery
    sweep_interval_seconds: PositiveFloat = 10
    batch_deadline_seconds: PositiveFloat = 3600
    # When to look for hospitals that arrived after we gave up on them. Counted from the last look.
    late_check_delays_seconds: Annotated[tuple[PositiveFloat, ...], NoDecode] = (60, 300, 900)

    # Monitoring
    log_level: Annotated[str, Field(pattern="^(DEBUG|INFO|WARNING|ERROR)$")] = "INFO"

    @field_validator("retry_delays_seconds", "late_check_delays_seconds", mode="before")
    @classmethod
    def split_delays(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @model_validator(mode="after")
    def reject_unsafe_combinations(self) -> Self:
        if self.max_concurrent_calls < self.worker_processes:
            raise ValueError("MAX_CONCURRENT_CALLS must be at least WORKER_PROCESSES")

        slowest_row = self.slowest_try_seconds * self.max_tries + sum(self.retry_delays_seconds)
        if self.batch_deadline_seconds <= slowest_row:
            raise ValueError(
                f"BATCH_DEADLINE_SECONDS must be more than {slowest_row:g}, "
                "or batches would end before their rows run out of tries"
            )
        return self

    @property
    def slowest_try_seconds(self) -> float:
        return CALLS_PER_TRY * (DIRECTORY_CONNECT_SECONDS + self.request_timeout_seconds)

    @property
    def claim_expiry_seconds(self) -> float:
        """If a claim ended before its try, a second worker could create the same hospital."""
        return self.slowest_try_seconds + CLAIM_SPARE_SECONDS

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_kb * BYTES_PER_KB

    @property
    def calls_per_process(self) -> int:
        return self.max_concurrent_calls // self.worker_processes

    @property
    def max_tries(self) -> int:
        return len(self.retry_delays_seconds) + 1


@lru_cache
def get_settings() -> Settings:
    return Settings()

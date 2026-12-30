"""Calls the Hospital Directory API, and turns every way it can fail into one kind of error."""

import time
from collections.abc import Callable
from functools import lru_cache
from http import HTTPStatus
from uuid import UUID

import httpx
import structlog
from pydantic import BaseModel, TypeAdapter, ValidationError

from app import metrics
from app.config import DIRECTORY_CONNECT_SECONDS, SECONDS_DECIMALS, get_settings
from app.csv_file import HospitalRow, printable
from app.errors import Code, Problem, problem

log = structlog.get_logger(__name__)

LONGEST_REPLY_LOGGED = 200  # characters
# These say something about the hospital we sent. Other 4xx codes, such as a 404 while the
# directory is being redeployed, say nothing about it and are worth another try.
REFUSALS = {
    HTTPStatus.CONFLICT,
    HTTPStatus.CONTENT_TOO_LARGE,
    HTTPStatus.UNPROCESSABLE_CONTENT,
}


class Hospital(BaseModel):
    id: int
    name: str
    address: str
    phone: str | None = None
    creation_batch_id: UUID | None = None
    active: bool

    @property
    def key(self) -> tuple[str, str, str | None]:
        return (self.name, self.address, self.phone)


HOSPITALS = TypeAdapter(list[Hospital])


class DirectoryError(Exception):
    def __init__(self, code: Code, retry_after: float | None = None) -> None:
        super().__init__(code)
        self.retry_after = retry_after  # in seconds, if the directory said so
        self.problem: Problem = problem(code)


class Directory:
    def __init__(self, base_url: str, timeout: float) -> None:
        self._http = httpx.Client(
            base_url=base_url,
            # Our own limits decide how many calls run at once. Keep every connection for reuse.
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=None),
            timeout=httpx.Timeout(timeout, connect=min(timeout, DIRECTORY_CONNECT_SECONDS)),
        )

    def create(self, batch_id: UUID, row: HospitalRow) -> Hospital:
        body = {
            "name": row.name,
            "address": row.address,
            "phone": row.phone,
            "creation_batch_id": str(batch_id),
        }
        response = self._send("create", "POST", "/hospitals/", json=body)
        if response.status_code in REFUSALS:
            raise DirectoryError(Code.DIRECTORY_REFUSED)
        # "Batch cannot exceed 20 hospitals". Ours never do, so an earlier create landed late.
        if response.status_code == HTTPStatus.BAD_REQUEST:
            raise DirectoryError(Code.DIRECTORY_BATCH_FULL)
        # The live API has a firewall in front of it, which dislikes names such as "DROP TABLE".
        if response.status_code == HTTPStatus.FORBIDDEN:
            self.list_batch(batch_id)  # fails if it blocks all of our requests, not just this one
            raise DirectoryError(Code.DIRECTORY_BLOCKED)
        return self._read(response, Hospital.model_validate_json)

    def list_batch(self, batch_id: UUID, timeout: float | None = None) -> list[Hospital]:
        options = {"timeout": timeout} if timeout else {}
        response = self._send("list", "GET", f"/hospitals/batch/{batch_id}", **options)
        if self._is_empty_batch(response):
            return []
        hospitals = self._read(response, HOSPITALS.validate_json)
        # Deleting depends on this list, so never trust one that is about another batch.
        if any(hospital.creation_batch_id != batch_id for hospital in hospitals):
            raise DirectoryError(Code.DIRECTORY_UNAVAILABLE)
        return hospitals

    def activate(self, batch_id: UUID) -> None:
        response = self._send("activate", "PATCH", f"/hospitals/batch/{batch_id}/activate")
        # A 400 means that something is already active. The next try looks at the batch first, so it
        # succeeds if everything is.
        if response.status_code == HTTPStatus.BAD_REQUEST:
            raise DirectoryError(Code.ACTIVATION_REFUSED)
        self._require_success(response)

    def delete_hospital(self, hospital_id: int) -> None:
        response = self._send("delete", "DELETE", f"/hospitals/{hospital_id}")
        if response.status_code != HTTPStatus.NOT_FOUND:
            self._require_success(response)

    def delete_batch(self, batch_id: UUID) -> None:
        response = self._send("delete", "DELETE", f"/hospitals/batch/{batch_id}")
        if not self._is_empty_batch(response):
            self._require_success(response)

    def _send(self, operation: str, method: str, path: str, **kwargs: object) -> httpx.Response:
        started = time.monotonic()
        outcome = "failed"
        try:
            response = self._http.request(method, path, **kwargs)
            outcome = str(response.status_code)
        except httpx.TimeoutException as error:
            outcome = "timeout"
            raise DirectoryError(Code.DIRECTORY_TIMEOUT) from error
        except httpx.HTTPError as error:
            raise DirectoryError(Code.DIRECTORY_UNAVAILABLE) from error
        finally:
            seconds = time.monotonic() - started
            metrics.DIRECTORY_SECONDS.labels(operation, outcome).observe(seconds)
            rounded = round(seconds, SECONDS_DECIMALS)
            log.info("directory_call", operation=operation, outcome=outcome, seconds=rounded)
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            retry_after = response.headers.get("Retry-After", "")
            # The limit is not in the directory's docs, only in this reply.
            reply = printable(response.text)[:LONGEST_REPLY_LOGGED]
            log.warning("directory_refused_more", retry_after=retry_after, reply=reply)
            raise DirectoryError(
                Code.DIRECTORY_BUSY, float(retry_after) if retry_after.isdecimal() else None
            )
        return response

    @staticmethod
    def _is_empty_batch(response: httpx.Response) -> bool:
        """The directory answers 404 for a batch with no hospitals. A gateway's 404 is not JSON."""
        if response.status_code != HTTPStatus.NOT_FOUND:
            return False
        try:
            return "detail" in response.json()
        except ValueError:
            return False

    @staticmethod
    def _require_success(response: httpx.Response) -> None:
        if not response.is_success:
            raise DirectoryError(Code.DIRECTORY_UNAVAILABLE)

    def _read[T](self, response: httpx.Response, validate: Callable[[bytes], T]) -> T:
        self._require_success(response)
        try:
            return validate(response.content)
        except ValidationError as error:
            log.warning("directory_reply_not_understood", error=str(error))
            raise DirectoryError(Code.DIRECTORY_UNAVAILABLE) from error


@lru_cache
def directory() -> Directory:
    settings = get_settings()
    # One client for the whole process, so that connections are reused.
    return Directory(str(settings.hospital_api_url), settings.request_timeout_seconds)

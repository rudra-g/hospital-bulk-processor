"""The endpoints. They read the request, call the rules in batches.py, and return a report."""

import asyncio
import hashlib
import time
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, File, Header, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool

from app import batches, duplicates
from app.config import Mode, get_settings
from app.csv_file import HospitalRow, ParsedFile, parse, write_error_csv
from app.db import DATABASE_DOWN, UNFINISHED, BatchStatus, RowStatus
from app.errors import ApiError, Code, Problem
from app.limits import client_address, file_too_large, limit_uploads
from app.report import BatchReport, History, describe

router = APIRouter(prefix="/hospitals/bulk", tags=["bulk"])

POLL_SECONDS = 0.25
POLL_SLOWDOWN = 1.05  # so that thousands of people can wait without keeping Postgres busy
LONGEST_POLL_SECONDS = 3
DATABASE_PATIENCE_SECONDS = 10
HISTORY_LENGTH = 20
LONGEST_HISTORY = 100
LONGEST_IDEMPOTENCY_KEY = 255
# Checks can wait seconds for the directory, so they must not use up the threads that all share.
CHECK_THREADS = CapacityLimiter(20)
# A sync request normally ends by the batch deadline. This covers the sweep that enforces it.
SYNC_MARGIN_SECONDS = 60

ModeQuery = Annotated[
    Mode,
    Query(
        description="**auto** (default) waits up to a minute, then returns the current state. "
        "**sync** waits until the batch finishes, for up to an hour. **async** returns immediately."
    ),
]
CsvFile = Annotated[UploadFile, File(description="A CSV with the columns name,address,phone")]
ACCEPTED, REJECTED = HTTPStatus.ACCEPTED, HTTPStatus.UNPROCESSABLE_CONTENT
STATES = {
    ACCEPTED: {"model": BatchReport, "description": "Still in progress"},
    REJECTED: {
        "model": BatchReport,
        "description": "The file was rejected, and nothing was created",
    },
}


@router.post(
    "",
    summary="Create hospitals from a CSV",
    responses=STATES,
    dependencies=[Depends(limit_uploads)],
)
async def upload(
    request: Request,
    response: Response,
    file: CsvFile,
    mode: ModeQuery = Mode.AUTO,
    idempotency_key: Annotated[
        str | None,
        Header(
            min_length=1,
            max_length=LONGEST_IDEMPOTENCY_KEY,
            description="Send the same key again to get the same batch, not a second one.",
        ),
    ] = None,
) -> BatchReport:
    """Check `status` and `failed_hospitals` for the result, not only the HTTP code.

    **200** means that the batch was processed and the report is final, even if some or all
    hospitals failed. **202** means that it is still running. **422** means that the file was
    rejected and nothing was created.
    """
    data = await _read(file)
    address = client_address(request)

    def start() -> UUID:
        file_hash = hashlib.sha256(data).hexdigest()
        return batches.start(_parse(data), file.filename, file_hash, idempotency_key, address)

    return await _answer(request, response, mode, await run_in_threadpool(start))


@router.post(
    "/validate",
    summary="Check a CSV without creating anything",
    responses={REJECTED: STATES[REJECTED]},
    dependencies=[Depends(limit_uploads)],
)
async def validate(response: Response, file: CsvFile) -> BatchReport:
    """Finds the same problems as an upload would, but saves nothing.

    `warning` is set if any hospital may be a duplicate. Each of those also has its own.
    """
    data = await _read(file)

    def check() -> BatchReport:
        parsed = _parse(data)
        batch = batches.build(parsed, file.filename)
        if not parsed.valid:
            return describe(batch)
        batch.status = BatchStatus.VALID
        report = describe(batch)
        warnings = duplicates.find(parsed.rows)
        report.warning = duplicates.summarize(warnings, parsed.total)
        for hospital in report.hospitals:
            hospital.warning = warnings.get(hospital.row)
        return report

    return _with_status(await to_thread.run_sync(check, limiter=CHECK_THREADS), response)


@router.get("", summary="List recent uploads, newest first")
def history(limit: Annotated[int, Query(ge=1, le=LONGEST_HISTORY)] = HISTORY_LENGTH) -> History:
    """Each entry is a batch report without its hospitals. Follow `links.self` to see those."""
    return History(batches=[describe(batch) for batch in batches.recent(limit)])


@router.get("/{batch_id}", summary="See progress and results")
def progress(batch_id: UUID) -> BatchReport:
    """Returns 200 for any batch that exists. Its `status` says how far it is."""
    return describe(batches.get(batch_id))


@router.get(
    "/{batch_id}/errors.csv",
    summary="Download the failed rows, with reasons",
    response_class=Response,
    responses={HTTPStatus.OK: {"content": {"text/csv": {}}}},
)
def errors_csv(batch_id: UUID) -> Response:
    failed = [
        HospitalRow(r.number, r.line, r.name, r.address, r.phone, Problem(**r.error))
        for r in batches.get(batch_id).rows
        if r.status == RowStatus.FAILED
    ]
    if not failed:
        raise ApiError(Code.NO_FAILED_ROWS)
    # The marker (BOM) tells Excel that the file is UTF-8.
    return Response(
        write_error_csv(failed).encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="errors-{batch_id}.csv"'},
    )


@router.post(
    "/{batch_id}/resume",
    summary="Retry the failed rows, with an optional corrected CSV",
    responses={ACCEPTED: STATES[ACCEPTED]},
    dependencies=[Depends(limit_uploads)],
)
async def resume(
    request: Request,
    response: Response,
    batch_id: UUID,
    file: Annotated[
        UploadFile | None, File(description="The error CSV of this batch, corrected")
    ] = None,
    mode: ModeQuery = Mode.AUTO,
) -> BatchReport:
    """Corrected rows replace the failed ones with the same `row` number.

    Corrections either all work, or change nothing. Hospitals already created are left alone.
    """
    data = await _read(file) if file else None

    def restart() -> None:
        corrections = _parse(data, corrections=True) if data is not None else None
        batches.resume(batch_id, corrections)

    await run_in_threadpool(restart)
    return await _answer(request, response, mode, batch_id)


@router.delete(
    "/{batch_id}",
    summary="Cancel a batch and remove its hospitals",
    responses={ACCEPTED: STATES[ACCEPTED]},
    dependencies=[Depends(limit_uploads)],
)
async def cancel(
    request: Request, response: Response, batch_id: UUID, mode: ModeQuery = Mode.AUTO
) -> BatchReport:
    """Works for any batch that is not active or cancelled yet, unless its file was rejected."""
    await run_in_threadpool(batches.cancel, batch_id)
    return await _answer(request, response, mode, batch_id)


async def _answer(request: Request, response: Response, mode: Mode, batch_id: UUID) -> BatchReport:
    """Waits as long as the mode asks, then reports. No thread or connection is held meanwhile."""
    settings = get_settings()
    patience = {
        Mode.ASYNC: 0,
        Mode.AUTO: settings.auto_wait_seconds,
        Mode.SYNC: settings.batch_deadline_seconds + SYNC_MARGIN_SECONDS,
    }[mode]
    give_up = time.monotonic() + patience
    pause = POLL_SECONDS
    while True:
        done_waiting = time.monotonic() >= give_up or await request.is_disconnected()
        try:
            if (
                done_waiting
                or await run_in_threadpool(batches.status_of, batch_id) not in UNFINISHED
            ):
                batch = await run_in_threadpool(batches.get, batch_id)
                return _with_status(describe(batch), response)
        except DATABASE_DOWN:
            # The batch is saved, so an error now would make people upload it again. Hold on a bit.
            if time.monotonic() >= give_up + DATABASE_PATIENCE_SECONDS:
                raise
        await asyncio.sleep(min(pause, max(give_up - time.monotonic(), POLL_SECONDS)))
        pause = min(pause * POLL_SLOWDOWN, LONGEST_POLL_SECONDS)


def _with_status(report: BatchReport, response: Response) -> BatchReport:
    """The one rule that turns a batch's state into an HTTP status."""
    if report.status in UNFINISHED:
        response.status_code = ACCEPTED
        response.headers["Location"] = report.links.self
    elif report.status == BatchStatus.REJECTED:
        response.status_code = REJECTED
    return report


async def _read(file: UploadFile) -> bytes:
    limit = get_settings().max_file_bytes
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise file_too_large()
    return data


def _parse(data: bytes, *, corrections: bool = False) -> ParsedFile:
    settings = get_settings()
    return parse(data, settings.max_rows, settings.max_field_length, corrections=corrections)

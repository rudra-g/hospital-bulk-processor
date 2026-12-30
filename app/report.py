"""The one shape in which every batch is described, in every mode and at every stage."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.config import SECONDS_DECIMALS
from app.db import CREATED, Batch, BatchStatus, RowStatus, now
from app.errors import CANCEL_AGAIN, Problem


class HospitalReport(BaseModel):
    row: int
    hospital_id: int | None
    name: str
    status: RowStatus
    error: Problem | None
    warning: str | None = None


class Links(BaseModel):
    self: str
    errors_csv: str | None


class BatchSummary(BaseModel):
    batch_id: UUID | None  # null when a file was only checked
    file_name: str | None
    created_at: datetime
    status: BatchStatus
    summary: str
    next_step: str | None
    error: Problem | None
    # Only set when checking a file. It never stops an upload.
    warning: str | None = None
    total_hospitals: int
    processed_hospitals: int = Field(description="Created so far, not counting failed ones")
    failed_hospitals: int
    processing_time_seconds: float
    batch_activated: bool
    links: Links | None


class BatchReport(BatchSummary):
    hospitals: list[HospitalReport]


class History(BaseModel):
    batches: list[BatchSummary]


def describe(batch: Batch) -> BatchReport:
    created = sum(row.status in CREATED for row in batch.rows)
    failed = sum(row.status == RowStatus.FAILED for row in batch.rows)
    url = f"/hospitals/bulk/{batch.id}"
    summary, next_step = _explain(batch, created, failed)
    return BatchReport(
        batch_id=batch.id,
        file_name=batch.file_name,
        created_at=batch.created_at,
        status=batch.status,
        summary=summary,
        next_step=next_step,
        error=batch.error,
        total_hospitals=batch.total,
        processed_hospitals=created,
        failed_hospitals=failed,
        processing_time_seconds=round(
            ((batch.finished_at or now()) - batch.started_at).total_seconds(),
            SECONDS_DECIMALS,
        ),
        batch_activated=batch.status == BatchStatus.COMPLETED,
        hospitals=[
            HospitalReport(
                row=row.number,
                hospital_id=row.hospital_id,
                name=row.name,
                status=row.status,
                error=_locate(row.error, row.number, row.line),
            )
            for row in batch.rows
        ],
        links=Links(self=url, errors_csv=f"{url}/errors.csv" if failed else None)
        if batch.id
        else None,
    )


def _explain(batch: Batch, created: int, failed: int) -> tuple[str, str | None]:
    total = _hospitals(batch.total)
    progress = f"{created} of {total} created so far"
    rows = "row" if failed == 1 else "rows"
    match batch.status:
        case BatchStatus.VALID:
            return f"The file is valid and has {total}.", "Upload it to create the hospitals."
        case BatchStatus.REJECTED if batch.error:
            return f"The file was rejected. {batch.error['message']}", batch.error["how_to_fix"]
        case BatchStatus.REJECTED:
            return (
                f"The file was rejected because {failed} of {total} {_need(failed)} fixing. "
                "Nothing was created.",
                f"Fix the {rows} in the error CSV, then send it with a resume request."
                if batch.id
                else f"Fix the {rows} in your file.",  # it was only checked, so nothing was saved
            )
        case BatchStatus.QUEUED:
            return f"Waiting to start on {total}.", "Check again in a few seconds."
        case BatchStatus.PROCESSING:
            failures = f" and {failed} failed" if failed else ""
            return f"{progress}{failures}.", "Check again in a few seconds."
        case BatchStatus.ACTIVATING:
            return "Every hospital was created. Activating the batch.", "Check again in a moment."
        case BatchStatus.COMPLETED:
            return f"Done. {_were(batch.total)} created and activated.", None
        case BatchStatus.PARTIALLY_FAILED:
            return (
                f"{created} of {total} {'was' if created == 1 else 'were'} created. "
                f"{failed} failed, so the batch is not active yet.",
                f"Resume the batch to retry the failed {rows}. {_correction_hint(batch)}".strip(),
            )
        case BatchStatus.FAILED:
            return (
                "No hospitals were confirmed as created."
                if batch.late_checks_left
                else "No hospitals were created.",
                f"Resume the batch to try again. {_correction_hint(batch)}".strip(),
            )
        case BatchStatus.ACTIVATION_FAILED:
            return (
                f"The batch could not be confirmed as active. {batch.error['message']}",
                batch.error["how_to_fix"],
            )
        case BatchStatus.CANCELLING:
            return "Cancelling the batch.", "Check again in a few seconds."
        case BatchStatus.CANCELLED:
            return "The batch was cancelled, and its hospitals were removed.", None
        case BatchStatus.CANCEL_FAILED:
            return (
                "The batch could not be removed from the hospital directory, "
                "so some of its hospitals may still be there.",
                CANCEL_AGAIN,
            )
    raise AssertionError(batch.status)


def _correction_hint(batch: Batch) -> str:
    if any(row.error and not row.error["can_retry"] for row in batch.rows):
        return "Some rows need correcting first. See the error CSV."
    return ""


def _locate(error: dict | None, number: int, line: int) -> Problem | None:
    if not error:
        return None
    where = f"Row {number} (line {line} in your spreadsheet): "
    return Problem(**{**error, "message": where + error["message"]})


def _hospitals(count: int) -> str:
    return "1 hospital" if count == 1 else f"{count} hospitals"


def _were(count: int) -> str:
    return "1 hospital was" if count == 1 else f"All {count} hospitals were"


def _need(count: int) -> str:
    return "needs" if count == 1 else "need"

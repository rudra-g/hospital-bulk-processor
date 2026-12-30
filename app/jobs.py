"""Does one job: call the directory for a row or a batch, then save the result."""

from collections import defaultdict
from collections.abc import Callable
from functools import partial
from uuid import UUID

import structlog

from app import batches, pace
from app.batches import Claim
from app.csv_file import HospitalRow
from app.db import BatchStatus
from app.directory import DirectoryError, Hospital, directory
from app.errors import Code

log = structlog.get_logger(__name__)


def next_jobs(most: int) -> list[Callable[[], None]]:
    """Claims the most useful things to do now, and returns them ready to run."""
    # Finishing a batch goes before starting more rows, because someone is waiting for it.
    if claim := batches.claim_next_batch():
        return [partial(_run, _remove if claim.cancelling else _activate, claim)]
    if batch_id := batches.next_late_check():
        return [partial(_delete_late_hospitals, batch_id)]
    return [partial(_run, _create, claim) for claim in batches.claim_next_rows(most)]


def _run(step: Callable[[Claim], None], claim: Claim) -> None:
    with structlog.contextvars.bound_contextvars(
        batch_id=str(claim.batch_id), row=claim.row_number
    ):
        step(claim)


def _create(claim: Claim) -> None:
    (row,) = claim.rows
    try:
        hospital = _find(claim.batch_id, row) if claim.may_exist else None
        if hospital:
            log.info("hospital_already_created", hospital_id=hospital.id)
        else:
            hospital = directory().create(claim.batch_id, row)
    except DirectoryError as error:
        if error.problem.code == Code.DIRECTORY_BUSY:
            batches.row_refused(claim)
            pace.refused(error.retry_after)
        else:
            batches.row_failed(claim, error.problem)
        if error.problem.code == Code.DIRECTORY_BATCH_FULL:
            _delete_what_no_row_needs(claim.batch_id)
    else:
        batches.row_created(claim, hospital.id)


def _find(batch_id: UUID, row: HospitalRow) -> Hospital | None:
    found = directory().list_batch(batch_id)
    return next((hospital for hospital in found if hospital.key == row.key), None)


def _delete(hospital: Hospital) -> None:
    directory().delete_hospital(hospital.id)
    batch_id = str(hospital.creation_batch_id)
    log.warning("extra_hospital_deleted", batch_id=batch_id, hospital_id=hospital.id)


def _delete_what_no_row_needs(batch_id: UUID) -> None:
    """Makes room in a full batch. The rows that are left look for their hospital before a retry."""
    try:
        found = directory().list_batch(batch_id)
        # Read after the list, or a hospital recorded meanwhile would look like an extra one.
        rows = batches.get(batch_id).rows
        ids = {hospital.id for hospital in found}
        recorded = {row.hospital_id for row in rows}
        # These rows may still turn out to own a hospital that has their details.
        looking = {(row.name, row.address, row.phone) for row in rows if row.hospital_id not in ids}
        for hospital in found:
            if hospital.id not in recorded and hospital.key not in looking:
                _delete(hospital)
    except DirectoryError as error:
        log.warning("room_not_made", code=error.problem.code)


def _activate(claim: Claim) -> None:
    try:
        found = directory().list_batch(claim.batch_id)
        matched, extra = _pair(claim, found)
        for hospital in extra:
            _delete(hospital)
        if missing := [row.number for row in claim.rows if row.number not in matched]:
            batches.rows_missing(claim, missing)
            return
        if not all(hospital.active for hospital in matched.values()):
            directory().activate(claim.batch_id)
    except DirectoryError as error:
        batches.batch_step_failed(claim, error.problem)
    else:
        batches.batch_activated(claim, {number: h.id for number, h in matched.items()})


def _remove(claim: Claim) -> None:
    try:
        directory().delete_batch(claim.batch_id)
        if directory().list_batch(claim.batch_id):
            # A slow create landed after the delete.
            raise DirectoryError(Code.DIRECTORY_UNAVAILABLE)
    except DirectoryError as error:
        batches.batch_step_failed(claim, error.problem)
    else:
        batches.batch_removed(claim)


def _delete_late_hospitals(batch_id: UUID) -> None:
    """Deletes hospitals of ours that arrived after the batch had ended."""
    batch = batches.get(batch_id)
    if batch.status not in (BatchStatus.COMPLETED, BatchStatus.CANCELLED):
        return
    known = {row.hospital_id for row in batch.rows}
    try:
        for hospital in directory().list_batch(batch_id):
            if hospital.id not in known:
                _delete(hospital)
    except DirectoryError as error:
        log.warning("late_check_failed", batch_id=str(batch_id), code=error.problem.code)
    else:
        batches.late_check_done(batch_id)


def _pair(claim: Claim, found: list[Hospital]) -> tuple[dict[int, Hospital], list[Hospital]]:
    """Pairs our rows with the directory's hospitals, and returns whatever is left over.

    Details come first, because the directory may reuse IDs after a restart. The ID is the fallback,
    in case the directory stores a value slightly differently from how we sent it.
    """
    by_key = defaultdict(list)
    for hospital in found:
        by_key[hospital.key].append(hospital)

    matched = {}
    for row in claim.rows:
        candidates = by_key[row.key]
        if candidates:
            known = claim.hospital_ids.get(row.number)
            # Among copies, prefer the one we recorded.
            matched[row.number] = next((h for h in candidates if h.id == known), candidates[0])

    kept = {hospital.id for hospital in matched.values()}
    by_id = {hospital.id: hospital for hospital in found if hospital.id not in kept}
    for row in claim.rows:
        known = claim.hospital_ids.get(row.number)
        if row.number not in matched and known in by_id:
            matched[row.number] = by_id.pop(known)
            kept.add(known)
    return matched, [hospital for hospital in found if hospital.id not in kept]

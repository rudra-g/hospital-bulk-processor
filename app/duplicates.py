"""Finds hospitals in a file that look like duplicates, so that people can be warned first.

Our database says which hospitals we created before. The directory says whether they still exist.
Asking only about batches with a match keeps this quick, however large the directory grows.
"""

from concurrent.futures import ThreadPoolExecutor
from itertools import chain
from uuid import UUID

import structlog

from app import batches
from app.csv_file import HospitalRow, match_key
from app.db import UNFINISHED, BatchStatus
from app.directory import DirectoryError, Hospital, directory

log = structlog.get_logger(__name__)

# Someone is waiting for the answer, and it is only a warning. So give up early.
TIMEOUT_SECONDS = 5
MAX_BATCHES = 20  # enough for a full file whose hospitals all came from different ones


def find(rows: list[HospitalRow]) -> dict[int, str]:
    """Returns a warning for each row that looks like a duplicate, by row number."""
    earlier = batches.created_before([row.match_key for row in rows])
    # While a batch is being cancelled, only the directory knows which of its hospitals are left.
    creating = set(UNFINISHED) - {BatchStatus.CANCELLING}
    being_created = {row.match_key for row in earlier if row.batch_status in creating}
    # Newest first, without repeats.
    batch_ids = list(
        dict.fromkeys(row.batch_id for row in earlier if row.match_key not in being_created)
    )[:MAX_BATCHES]
    with ThreadPoolExecutor(MAX_BATCHES) as pool:
        found = dict(zip(batch_ids, pool.map(_look_up, batch_ids), strict=True))

    existing: dict[str, Hospital] = {}
    for hospital in chain.from_iterable(filter(None, found.values())):
        existing.setdefault(match_key(hospital.name, hospital.address), hospital)
    unsure = {row.match_key for row in earlier if found.get(row.batch_id) is None}

    warnings = {}
    first: dict[str, int] = {}
    for row in rows:
        other = first.setdefault(row.match_key, row.number)
        if row.match_key in being_created:
            warnings[row.number] = "Another upload is creating this hospital right now."
        elif hospital := existing.get(row.match_key):
            state = "active" if hospital.active else "not active yet"
            warnings[row.number] = f"Already in the directory as number {hospital.id}, {state}."
        elif row.match_key in unsure:
            warnings[row.number] = "We created this before, but could not check if it still exists."
        elif other != row.number:
            warnings[row.number] = f"Has the same name and address as row {other}."
    return warnings


def _look_up(batch_id: UUID) -> list[Hospital] | None:
    """Returns None if the directory did not answer."""
    try:
        return directory().list_batch(batch_id, timeout=TIMEOUT_SECONDS)
    except DirectoryError as error:
        log.warning("duplicates_not_confirmed", code=error.problem.code)
        return None


def summarize(warnings: dict[int, str], total: int) -> str | None:
    if not warnings:
        return None
    count = len(warnings)
    looks, them = (
        ("looks like a duplicate", "it") if count == 1 else ("look like duplicates", "them")
    )
    return f"{count} of {total} hospitals {looks}. Check {them} before you create this file."

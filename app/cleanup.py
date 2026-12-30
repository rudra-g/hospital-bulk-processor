"""Deletes old batches from our database. The sweeper removes surplus rejected files by itself.

Everything else is deleted only when you run this:

    python -m app.cleanup --days 30            shows how many would be deleted
    python -m app.cleanup --days 30 --delete   deletes them

Hospitals in the directory are not touched. A deleted batch can no longer be viewed, resumed or
cancelled, and its Idempotency-Key can be used again.
"""

import argparse
from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db import UNFINISHED, Batch, BatchRow, BatchStatus, now, session

DEFAULT_DAYS = 30
MOST_REJECTED = 1000


def clean_up(days: int, *, really_delete: bool) -> int:
    """Returns how many batches are old enough. Unfinished batches are never included."""
    old = (Batch.finished_at < now() - timedelta(days=days), Batch.status.not_in(UNFINISHED))
    with session() as db, db.begin():
        if not really_delete:
            return db.scalar(select(func.count()).select_from(Batch).where(*old))
        # Locking them first means that none can be resumed while we delete it.
        ids = db.scalars(select(Batch.id).where(*old).with_for_update()).all()
        _delete(db, ids)
        return len(ids)


def limit_rejected() -> None:
    """Keeps only the newest rejected files, so that they cannot fill the disk.

    The sweeper runs this. Unlike other files, rejected ones do not count towards the queue limits.
    """
    with session() as db, db.begin():
        rejected = select(Batch.id).where(Batch.status == BatchStatus.REJECTED)
        too_many = rejected.order_by(Batch.created_at.desc()).offset(MOST_REJECTED)
        # Locked and checked again, in case one of them is being resumed.
        ids = rejected.where(Batch.id.in_(too_many)).with_for_update()
        _delete(db, db.scalars(ids).all())


def _delete(db: Session, ids: Sequence[UUID]) -> None:
    # Otherwise the session fetches every deleted row, to update objects that we do not have.
    options = {"synchronize_session": False}
    # One array, because `in_` sends each ID by itself and Postgres takes no more than 65,535.
    db.execute(
        delete(BatchRow).where(BatchRow.batch_id == func.any(ids)), execution_options=options
    )
    db.execute(delete(Batch).where(Batch.id == func.any(ids)), execution_options=options)


def main() -> None:
    parser = argparse.ArgumentParser(description="Delete old batches from our database.")
    parser.add_argument(
        "--days", type=int, default=DEFAULT_DAYS, help="keep batches newer than this"
    )
    parser.add_argument("--delete", action="store_true", help="delete them, not only count them")
    options = parser.parse_args()
    if options.days < 1:
        parser.error("--days must be at least 1")

    count = clean_up(options.days, really_delete=options.delete)
    result = "Deleted" if options.delete else "Add --delete to remove"
    print(f"{result}: {count} batches that finished more than {options.days} days ago.")


if __name__ == "__main__":
    main()

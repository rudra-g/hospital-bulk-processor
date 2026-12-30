"""Finds out how many hospitals per minute the directory accepts, and keeps to it.

It says 30, but usually accepts two or three times that. So we feel our way: a refusal means slow
down, and a full minute at our pace without one means that we can try a little more. The pace is
kept in Postgres, so every worker shares it and a restart does not forget it.
"""

from datetime import timedelta

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import BatchRow, Pace, now, session

log = structlog.get_logger(__name__)

WINDOW = timedelta(minutes=1)
ONLY_ROW = 1  # the table has one row, which everyone shares
MIN_PER_MINUTE = 5  # never 0, so that we notice when the directory recovers
SPEED_UP_FACTOR = 1.3
SHARE_OF_ACCEPTED = 0.9  # stay a little below what was accepted
LEAST_KEPT = 0.5  # of the pace, however many refusals come at once
PAUSE_SECONDS = 15  # after a refusal, unless the directory says how long to wait
LONGEST_PAUSE_SECONDS = 120


def lock(db: Session) -> Pace:
    """Only one worker at a time may choose what to send next."""
    first = {"id": ONLY_ROW, "per_minute": get_settings().first_creates_per_minute, "lowest": 0}
    db.execute(insert(Pace).values(**first).on_conflict_do_nothing())
    pace = db.get_one(Pace, ONLY_ROW, with_for_update=True)
    pace.per_minute = min(pace.per_minute, get_settings().max_creates_per_minute)
    return pace


def room(db: Session, pace: Pace) -> int:
    """How many creates may be sent now. Ask only when some are waiting."""
    if pace.paused_until and pace.paused_until > now():
        return 0
    sent = _sent_in_last_minute(db)
    if sent < pace.per_minute:
        return pace.per_minute - sent

    most = get_settings().max_creates_per_minute
    if pace.full_since is None:
        pace.full_since = now()
    elif pace.full_since <= now() - WINDOW and pace.per_minute < most:
        # We reached this pace more than a minute ago, and nothing has been refused since.
        faster = max(int(pace.per_minute * SPEED_UP_FACTOR), pace.per_minute + 1)
        pace.per_minute = min(faster, most)
        pace.full_since = now()
        log.info("pace_raised", per_minute=pace.per_minute)
    return max(pace.per_minute - sent, 0)


def refused(retry_after: float | None) -> None:
    """Slows down after the directory refused a create, whose row must already be put back."""
    with session() as db, db.begin():
        pace = lock(db)
        if pace.paused_until is None or pace.paused_until <= now():
            # The first refusal of a burst decides how long we pause, and how far we can drop.
            pause = min(retry_after or PAUSE_SECONDS, LONGEST_PAUSE_SECONDS)
            pace.paused_until = now() + timedelta(seconds=pause)
            pace.lowest = max(int(pace.per_minute * LEAST_KEPT), MIN_PER_MINUTE)
        accepted = int(_sent_in_last_minute(db) * SHARE_OF_ACCEPTED)
        pace.per_minute = max(min(accepted, pace.per_minute), pace.lowest)
        pace.full_since = None
        log.warning("pace_lowered", per_minute=pace.per_minute)


def per_minute() -> int:
    with session() as db:
        return db.scalar(select(Pace.per_minute)) or get_settings().first_creates_per_minute


def _sent_in_last_minute(db: Session) -> int:
    # A row sent twice within the minute counts once. The next refusal corrects that.
    return db.scalar(select(func.count()).where(BatchRow.sent_at > now() - WINDOW))

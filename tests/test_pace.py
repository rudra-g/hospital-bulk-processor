"""We follow the directory's limit, whatever it is and however often it changes."""

from datetime import timedelta

import pytest

from app import batches, pace
from app.db import BatchRow, Pace, now, session
from tests.conftest import claim_row, make_csv


@pytest.fixture
def start(upload, workers, settings, monkeypatch):
    """Leaves 20 rows waiting, with this many already sent in the last minute."""

    def begin(per_minute: int, sent: int = 0) -> None:
        settings(first_creates_per_minute=per_minute)
        monkeypatch.setattr(pace, "PAUSE_SECONDS", 15)
        workers.hold = True
        upload(make_csv(20), mode="async")
        for _ in range(sent):
            claim_row()

    return begin


def change(**values) -> None:
    with session() as db, db.begin():
        saved = db.get(Pace, 1)
        for name, value in values.items():
            setattr(saved, name, value)


def forget_sent_rows() -> None:
    """As if a minute had passed."""
    with session() as db, db.begin():
        db.query(BatchRow).update({BatchRow.sent_at: None})


def test_burst_of_refusals_slows_down_to_what_was_accepted(start):
    start(per_minute=12)
    claims = [claim_row() for _ in range(12)]

    for claim in claims[-2:]:
        batches.row_refused(claim)
        pace.refused(None)

    assert pace.per_minute() == 9  # 10 were accepted


def test_burst_never_more_than_halves_the_pace(start):
    start(per_minute=16)
    claims = [claim_row() for _ in range(16)]

    for claim in claims:
        batches.row_refused(claim)
        pace.refused(None)

    assert pace.per_minute() == 8


def test_nothing_is_sent_during_the_pause(start):
    start(per_minute=15, sent=3)
    pace.refused(retry_after=40)

    with session() as db:
        assert db.get(Pace, 1).paused_until > now() + timedelta(seconds=30)
    assert claim_row() is None
    change(paused_until=now() - timedelta(seconds=1))
    assert claim_row()


def test_pace_never_stops_completely(start):
    start(per_minute=6)

    for _ in range(5):
        pace.refused(None)
        change(paused_until=None)

    assert pace.per_minute() == pace.MIN_PER_MINUTE


def test_full_minute_without_a_refusal_speeds_up(start):
    start(per_minute=10, sent=10)
    assert claim_row() is None
    assert pace.per_minute() == 10

    change(full_since=now() - timedelta(seconds=61))

    assert claim_row()
    assert pace.per_minute() == 13


def test_refusal_restarts_the_full_minute(start):
    start(per_minute=10, sent=10)
    assert claim_row() is None
    change(full_since=now() - timedelta(seconds=61))
    pace.refused(None)
    slower = pace.per_minute()
    change(paused_until=None)

    claim_row()

    assert pace.per_minute() == slower


def test_quiet_time_proves_nothing(start):
    start(per_minute=10, sent=10)
    assert claim_row() is None
    forget_sent_rows()
    change(full_since=now() - timedelta(seconds=61))

    claim_row()

    assert pace.per_minute() == 10


def test_pace_stops_rising_at_the_maximum(start, settings):
    settings(max_creates_per_minute=10)
    start(per_minute=10, sent=10)
    assert claim_row() is None
    change(full_since=now() - timedelta(seconds=61))

    assert claim_row() is None
    assert pace.per_minute() == 10


def test_refusals_do_not_use_up_tries(upload, fake, workers):
    fake.fail_next(*["rate_limited"] * 4, "error")  # the error would be the fifth and last try

    report = upload(make_csv(1)).json()

    assert report["status"] == "completed"


def test_rows_taken_together_stay_within_the_pace(start):
    start(per_minute=10, sent=4)

    assert len(batches.claim_next_rows(20)) == 6


def test_lower_maximum_applies_to_a_pace_that_was_saved_before(start, settings):
    start(per_minute=20, sent=1)

    settings(max_creates_per_minute=5)

    assert len(batches.claim_next_rows(20)) == 4

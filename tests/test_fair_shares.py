"""Files are finished one after another, people take turns, and small files go first."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID

import pytest

from app import batches
from app.batches import Claim
from app.db import Batch, BatchRow, now, session
from app.errors import Code, problem
from tests.conftest import change_batch, claim_row, make_csv


@pytest.fixture
def upload_as(upload, workers):
    workers.hold = True

    def send(person: str, rows: int) -> str:
        batch_id = upload(make_csv(rows), mode="async").json()["batch_id"]
        with session() as db, db.begin():
            db.get(Batch, UUID(batch_id)).client = person
        return batch_id

    return send


def take(count: int) -> list[Claim]:
    return [claim_row() for _ in range(count)]


def files(claims: list[Claim]) -> Counter:
    return Counter(str(claim.batch_id) for claim in claims)


def order(claims: list[Claim]) -> list[str]:
    """The files in the order in which they were begun."""
    return list(files(claims))


def test_file_that_has_begun_is_finished_before_the_next_one_begins(upload_as):
    first, second = upload_as("one", 20), upload_as("another", 20)

    assert files(take(25)) == {first: 20, second: 5}


def test_people_take_turns_so_nobody_waits_for_all_of_someone_elses_files(upload_as):
    busy = [upload_as("busy", 5) for _ in range(3)]
    second, third = upload_as("second", 5), upload_as("third", 5)

    assert order(take(25)) == [busy[0], second, third, busy[1], busy[2]]


def test_turns_are_the_same_when_rows_are_taken_together(upload_as):
    busy = [upload_as("busy", 20) for _ in range(3)]
    other = upload_as("other", 20)

    assert files(batches.claim_next_rows(40)) == {busy[0]: 20, other: 20}


def test_person_whose_file_is_done_goes_behind_those_still_waiting(upload_as, workers):
    done, _ = upload_as("busy", 1), upload_as("busy", 1)
    other = upload_as("other", 1)
    (claim,) = take(1)
    assert str(claim.batch_id) == done
    batches.row_created(claim, hospital_id=1)  # so this file is no longer under way

    assert order(take(1)) == [other]


def test_person_with_a_file_under_way_waits_for_those_with_none(upload_as):
    for person in ("busy", "busy", "other"):
        upload_as(person, 1)
    _, claim = take(2)
    batches.row_created(claim, hospital_id=1)  # served last, but has nothing under way
    second = upload_as("other", 1)

    assert order(take(1)) == [second]


def test_turns_are_remembered_for_longer_than_a_minute(upload_as):
    busy = [upload_as("busy", 1) for _ in range(3)]
    other = upload_as("other", 1)
    for batch_id in (*busy, other):
        change_batch(batch_id, started_at=now() - timedelta(minutes=3))
    (claim,) = take(1)
    batches.row_created(claim, hospital_id=1)
    with session() as db, db.begin():
        db.query(BatchRow).filter(BatchRow.sent_at.is_not(None)).update(
            {BatchRow.sent_at: now() - timedelta(minutes=2)}
        )

    assert order(take(1)) == [other]


def test_files_of_one_person_finish_oldest_first(upload_as):
    oldest, *_ = [upload_as("one", 20) for _ in range(4)]

    assert files(take(20)) == {oldest: 20}


def test_small_files_go_before_big_ones(upload_as):
    big, small, middle = upload_as("a", 20), upload_as("b", 2), upload_as("c", 5)

    assert order(take(27)) == [small, middle, big]


def test_small_files_of_one_person_go_before_their_big_ones(upload_as):
    big, small = upload_as("one", 20), upload_as("one", 2)

    assert order(take(22)) == [small, big]


def test_resumed_file_counts_only_what_is_left(upload_as):
    resumed = upload_as("a", 3)
    for claim in take(2):
        batches.row_created(claim, hospital_id=claim.row_number)
    batches.row_failed(claim_row(), problem(Code.DIRECTORY_REFUSED))
    batches.resume(UUID(resumed), None)
    other = upload_as("b", 2)

    assert order(take(3)) == [resumed, other]


def test_many_small_files_do_not_give_one_person_more_turns(upload_as):
    small, second_small = upload_as("many", 1), upload_as("many", 1)
    big = upload_as("other", 20)

    assert order(take(22)) == [small, big, second_small]


def test_big_file_that_waited_long_is_no_longer_overtaken(upload_as):
    big = upload_as("a", 20)
    change_batch(big, started_at=now() - 20 * batches.DELAY_PER_HOSPITAL)
    small = upload_as("b", 1)

    assert order(take(21)) == [big, small]


def test_workers_never_take_the_same_row(upload_as):
    upload_as("a", 20)
    upload_as("b", 20)

    with ThreadPoolExecutor(10) as pool:
        claims = list(pool.map(lambda _: claim_row(), range(45)))

    rows = [(claim.batch_id, claim.row_number) for claim in claims if claim]
    assert len(rows) == len(set(rows)) == 40


def test_row_waiting_for_a_retry_is_left_alone(upload, workers, settings):
    settings(retry_delays_seconds=(60,))
    workers.hold = True
    upload(make_csv(1), mode="async")

    batches.row_failed(claim_row(), problem(Code.DIRECTORY_UNAVAILABLE))

    assert claim_row() is None


def test_one_person_cannot_fill_the_queue(upload, workers, settings):
    settings(max_queued_batches_per_user=1)
    workers.hold = True
    upload(make_csv(1), mode="async")

    response = upload(make_csv(1), mode="async")

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "TOO_MANY_UNFINISHED"


def test_one_person_cannot_send_files_without_end(upload, settings):
    settings(uploads_per_minute=2)

    codes = [upload("name\nA").status_code for _ in range(5)]  # the minute may change once

    assert 429 in codes

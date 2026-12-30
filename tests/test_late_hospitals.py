"""The directory may finish a create long after we stopped waiting for it."""

import threading
import time
from uuid import UUID

import pytest
from sqlalchemy.exc import OperationalError

from app import batches, jobs
from app.csv_file import parse
from app.db import Batch, now, session
from app.directory import Directory
from app.errors import Code, problem
from tests.conftest import claim_row, make_csv


def details(number: int) -> tuple[str, str, str]:
    row = parse(make_csv(20).encode(), max_rows=20, max_length=255).rows[number - 1]
    return row.key


@pytest.fixture
def finished(client, workers):
    def wait(batch_id: str) -> dict:
        workers.wait()
        return client.get(f"/hospitals/bulk/{batch_id}").json()

    return wait


@pytest.fixture
def look_again(workers):
    """As if the time for the next late check had come."""

    def run() -> None:
        with session() as db, db.begin():
            for batch in db.query(Batch).filter(Batch.check_again_at.is_not(None)):
                batch.check_again_at = now()
        workers.wait()

    return run


def test_late_hospital_that_fills_the_batch_is_found_not_reported_as_refused(
    upload, fake, workers, finished
):
    """The directory allows 20 per batch, so the retry of a create that landed late gets a 400."""
    workers.hold = True
    batch_id = upload(make_csv(20), mode="async").json()["batch_id"]
    for number in range(1, 20):
        batches.row_created(claim_row(), fake.add(batch_id, *details(number))["id"])
    last = claim_row()
    fake.add(batch_id, *details(20))  # our first try, which we had given up on
    jobs._create(last)

    report = finished(batch_id)

    assert report["status"] == "completed"
    assert len(fake.hospitals()) == 20
    assert max(h["id"] for h in fake.hospitals()) == 20, "it was deleted and created again"


def test_second_copy_that_fills_the_batch_makes_room_for_the_last_row(
    upload, fake, workers, finished
):
    workers.hold = True
    batch_id = upload(make_csv(20), mode="async").json()["batch_id"]
    for number in range(1, 20):
        batches.row_created(claim_row(), fake.add(batch_id, *details(number))["id"])
    fake.add(batch_id, *details(1))

    report = finished(batch_id)

    assert report["status"] == "completed"
    names = [hospital["name"] for hospital in fake.hospitals()]
    assert len(names) == len(set(names)) == 20


def test_old_version_of_a_corrected_row_makes_room(upload, fake, workers, finished):
    """Its create landed after we gave up, and then the user changed the name."""
    workers.hold = True
    batch_id = upload(make_csv(20), mode="async").json()["batch_id"]
    for number in range(1, 20):
        batches.row_created(claim_row(), fake.add(batch_id, *details(number))["id"])
    fake.add(batch_id, "Old name", "20 Main St", None)

    report = finished(batch_id)

    assert report["status"] == "completed"
    assert "Old name" not in [hospital["name"] for hospital in fake.hospitals()]


def test_hospital_recorded_while_making_room_is_kept(upload, fake, workers, monkeypatch):
    """The user corrects a row while the list is still on its way."""
    workers.hold = True
    batch_id = UUID(upload(make_csv(1), mode="async").json()["batch_id"])
    batches.row_failed(claim_row(), problem(Code.DIRECTORY_REFUSED))
    list_batch = Directory.list_batch

    def list_after_a_correction(self, batch_id):
        corrected = parse(b"row,name,address\n1,New,1 Main St", 20, 255, corrections=True)
        batches.resume(batch_id, corrected)
        batches.row_created(claim_row(), fake.add(batch_id, "New", "1 Main St")["id"])
        return list_batch(self, batch_id)

    monkeypatch.setattr(Directory, "list_batch", list_after_a_correction)
    jobs._delete_what_no_row_needs(batch_id)

    assert [hospital["name"] for hospital in fake.hospitals()] == ["New"]


def test_hospital_that_arrives_after_completion_is_deleted(upload, fake, client, look_again):
    fake.configure(faults=["created_late"], hang_seconds=1.5)
    report = upload(make_csv(3)).json()
    time.sleep(1.5)
    assert report["status"] == "completed"
    assert len(fake.hospitals()) == 4

    look_again()

    recorded = {hospital["hospital_id"] for hospital in report["hospitals"]}
    assert {hospital["id"] for hospital in fake.hospitals()} == recorded


def test_failed_late_check_is_repeated(upload, fake, settings, look_again):
    settings(late_check_delays_seconds=(60,))
    fake.configure(faults=["created_late"], hang_seconds=1.5)
    upload(make_csv(1))
    time.sleep(1.5)
    fake.configure(down=True)
    look_again()
    fake.configure(down=False)
    assert len(fake.hospitals()) == 2

    look_again()

    assert len(fake.hospitals()) == 1


def test_late_checks_can_be_switched_off_while_some_are_left(upload, fake, settings, look_again):
    fake.fail_next("error")
    upload(make_csv(1))
    settings(late_check_delays_seconds=())

    look_again()

    with session() as db:
        assert db.query(Batch).one().check_again_at is None


def test_hospital_that_arrives_after_a_cancel_is_deleted(upload, fake, client, look_again):
    fake.configure(faults=["created_late"], hang_seconds=1.5)
    batch_id = upload(make_csv(1), mode="async").json()["batch_id"]
    time.sleep(0.1)
    assert client.delete(f"/hospitals/bulk/{batch_id}?mode=sync").json()["status"] == "cancelled"
    time.sleep(1.5)
    assert len(fake.hospitals()) == 1

    look_again()

    assert fake.hospitals() == []


def test_active_duplicate_is_deleted(upload, fake, monkeypatch, look_again):
    """It arrives between the final check and the activation."""
    activate = Directory.activate

    def activate_with_a_late_one(self, batch_id):
        fake.add(batch_id, "Hospital 1", "1 Main St", "555-0101")
        return activate(self, batch_id)

    monkeypatch.setattr(Directory, "activate", activate_with_a_late_one)
    fake.fail_next("created_no_reply")
    assert upload(make_csv(2)).json()["status"] == "completed"
    assert len(fake.hospitals()) == 3

    look_again()

    assert len(fake.hospitals()) == 2


def test_nothing_is_checked_again_when_no_create_was_in_doubt(upload):
    upload(make_csv(2))

    with session() as db:
        assert db.query(Batch).one().check_again_at is None


def test_database_problem_while_waiting_does_not_hide_the_batch(upload, fake, monkeypatch):
    read = batches.status_of
    failures = iter([True])

    def fail_once(batch_id):
        if next(failures, False):
            raise OperationalError("select", {}, Exception("connection lost"))
        return read(batch_id)

    monkeypatch.setattr(batches, "status_of", fail_once)

    response = upload(make_csv(2))

    assert response.status_code == 200
    assert response.json()["status"] == "completed"


def test_many_resumes_at_once_do_not_block_each_other(upload, fake):
    fake.fail_next(*["rejected"] * 12)
    batch_ids = [UUID(upload(make_csv(1)).json()["batch_id"]) for _ in range(12)]
    together = threading.Barrier(12)
    failures = []

    def resume(batch_id):
        together.wait()
        try:
            batches.resume(batch_id, None)
        except Exception as error:
            failures.append(error)

    threads = [threading.Thread(target=resume, args=(batch_id,)) for batch_id in batch_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []

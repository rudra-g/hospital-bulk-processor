"""What happens when things go wrong. These tests cover the promises made in the design."""

from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app import batches, jobs
from app.db import Batch, BatchRow, now, session
from app.directory import DirectoryError, directory
from app.sweeper import sweep
from fake_directory.main import Directory
from tests.conftest import change_batch, claim_row, find_jobs, make_csv


def names(fake) -> list[str]:
    return sorted(hospital["name"] for hospital in fake.hospitals())


def change_row(batch_id: str, number: int, **values) -> None:
    with session() as db, db.begin():
        row = db.get(BatchRow, (UUID(batch_id), number))
        for name, value in values.items():
            setattr(row, name, value)


@pytest.fixture
def created(upload, workers, fake) -> str:
    """A batch whose only hospital was created, with nothing working on it yet."""
    workers.hold = True
    batch_id = upload(make_csv(1), mode="async").json()["batch_id"]
    claim = claim_row()
    batches.row_created(claim, fake.add(batch_id, "Hospital 1", "1 Main St", "555-0101")["id"])
    return batch_id


# Calls to the directory


@pytest.mark.parametrize("fault", ["error", "rate_limited"])
def test_temporary_failures_are_retried(upload, fake, fault):
    fake.fail_next(fault, fault)

    report = upload(make_csv(3)).json()

    assert report["status"] == "completed"
    assert len(fake.hospitals()) == 3


def test_create_that_never_replied_is_not_repeated(upload, fake):
    fake.fail_next("created_no_reply", "created_no_reply")

    report = upload(make_csv(3)).json()

    assert report["status"] == "completed"
    assert names(fake) == ["Hospital 1", "Hospital 2", "Hospital 3"]
    assert max(h["id"] for h in fake.hospitals()) == 3, "an extra create was sent"


def test_late_create_is_removed_by_the_final_check(upload, fake, workers, client):
    """A create that we gave up on left a copy, and the batch holds a hospital that is not ours."""
    workers.hold = True
    batch_id = upload(make_csv(2), mode="async").json()["batch_id"]
    fake.add(batch_id, "Hospital 1", "1 Main St", "555-0101")
    fake.add(batch_id, "Not Ours", "Elsewhere")

    workers.wait()

    assert client.get(f"/hospitals/bulk/{batch_id}").json()["status"] == "completed"
    assert names(fake) == ["Hospital 1", "Hospital 2"]
    assert all(hospital["active"] for hospital in fake.hospitals())


def test_refused_hospital_fails_at_once_and_batch_stays_inactive(upload, fake, client):
    fake.fail_next("rejected")

    response = upload(make_csv(3))

    report = response.json()
    assert response.status_code == 200
    assert report["status"] == "partially_failed"
    assert (report["processed_hospitals"], report["failed_hospitals"]) == (2, 1)
    assert report["batch_activated"] is False
    assert not any(hospital["active"] for hospital in fake.hospitals())
    (failed,) = [row for row in report["hospitals"] if row["error"]]
    assert failed["error"]["code"] == "DIRECTORY_REFUSED"
    assert failed["error"]["can_retry"] is False
    assert client.get(report["links"]["errors_csv"]).text.count("\n") == 2


def test_hospital_blocked_by_the_firewall_is_not_retried(upload, fake):
    fake.fail_next("blocked")

    (hospital,) = upload(make_csv(1)).json()["hospitals"]

    assert hospital["error"]["code"] == "DIRECTORY_BLOCKED"
    assert hospital["error"]["can_retry"] is False
    assert "tried" not in hospital["error"]["message"]


def test_firewall_that_blocks_everything_is_not_blamed_on_the_hospital(upload, fake):
    fake.configure(forbidden=True)

    report = upload(make_csv(2)).json()

    codes = {hospital["error"]["code"] for hospital in report["hospitals"]}
    assert codes == {"DIRECTORY_UNAVAILABLE"}


def test_long_outage_fails_every_row_as_retryable(upload, fake):
    fake.configure(down=True)

    report = upload(make_csv(2)).json()

    assert report["status"] == "failed"
    for row in report["hospitals"]:
        assert row["error"]["can_retry"] is True
        assert "We tried 5 times" in row["error"]["message"]


def test_directory_that_forgot_hospitals_gets_them_again(upload, fake, workers, client):
    workers.hold = True
    batch_id = upload(make_csv(2), mode="async").json()["batch_id"]
    find_jobs(1)[0]()
    assert names(fake) == ["Hospital 1"]
    fake.restart()

    workers.wait()

    report = client.get(f"/hospitals/bulk/{batch_id}").json()
    assert report["status"] == "completed"
    assert names(fake) == ["Hospital 1", "Hospital 2"]
    ids = {h["name"]: h["id"] for h in fake.hospitals()}
    assert all(row["hospital_id"] == ids[row["name"]] for row in report["hospitals"])


def test_hospitals_that_keep_vanishing_are_recreated_only_once(
    created, workers, client, monkeypatch
):
    monkeypatch.setattr(directory(), "list_batch", lambda *_, **__: [])

    workers.wait()

    report = client.get(f"/hospitals/bulk/{created}").json()
    assert report["status"] == "activation_failed"
    assert report["error"]["code"] == "BATCH_MISMATCH"


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(404, text="<html>Not Found</html>"),
        httpx.Response(
            200,
            json=[
                {
                    "id": 1,
                    "name": "A",
                    "address": "B",
                    "active": False,
                    "creation_batch_id": str(uuid4()),
                }
            ],
        ),
    ],
    ids=["a gateway's 404", "another batch"],
)
def test_list_that_cannot_be_trusted_is_an_error(fake, monkeypatch, reply):
    """Taken as an empty batch, the first would make us create every hospital again."""
    monkeypatch.setattr(directory()._http, "request", lambda *_, **__: reply)

    with pytest.raises(DirectoryError):
        directory().list_batch(uuid4())


def test_activation_that_worked_without_a_reply_counts_as_success(created, fake, workers, client):
    fake.http.patch(f"/hospitals/batch/{created}/activate").raise_for_status()

    workers.wait()

    assert client.get(f"/hospitals/bulk/{created}").json()["status"] == "completed"


def test_values_that_the_directory_reformats_still_match(upload, monkeypatch):
    add = Directory.add

    def tidy_and_add(self, new):
        return add(self, new.model_copy(update={"address": new.address.replace("\n", " ")}))

    monkeypatch.setattr(Directory, "add", tidy_and_add)

    assert upload('name,address\nA,"1 Main St\nFloor 2"').json()["status"] == "completed"


def test_activation_is_retried(created, fake, workers, client):
    fake.configure(down=True)
    find_jobs(1)[0]()
    assert client.get(f"/hospitals/bulk/{created}").json()["status"] == "activating"

    fake.configure()
    workers.wait()

    assert client.get(f"/hospitals/bulk/{created}").json()["status"] == "completed"


# Crashes


def die(batch_id: str, *row: int) -> None:
    """As if the worker that holds this row, or the whole batch, had died."""
    expired = {"claim_expires_at": now() - timedelta(seconds=1)}
    change_row(batch_id, *row, **expired) if row else change_batch(batch_id, **expired)


def test_dead_worker_is_replaced_without_duplicates(upload, fake, workers, client):
    """The worker created the hospital, then died before saving that."""
    workers.hold = True
    batch_id = upload(make_csv(1), mode="async").json()["batch_id"]
    claim_row()
    fake.add(batch_id, "Hospital 1", "1 Main St", "555-0101")

    sweep()
    assert claim_row() is None, "a live claim must be left alone"

    die(batch_id, 1)
    sweep()
    workers.wait()

    assert client.get(f"/hospitals/bulk/{batch_id}").json()["status"] == "completed"
    assert len(fake.hospitals()) == 1
    with session() as db:
        assert db.get(Batch, UUID(batch_id)).check_again_at, "its create may still arrive late"


def test_slow_worker_cannot_overwrite_its_replacement(upload, workers, client):
    workers.hold = True
    batch_id = upload(make_csv(1), mode="async").json()["batch_id"]
    slow = claim_row()
    die(batch_id, 1)
    sweep()
    replacement = claim_row()
    assert replacement.may_exist

    batches.row_created(replacement, 222)
    batches.row_created(slow, 111)

    report = client.get(f"/hospitals/bulk/{batch_id}").json()
    assert report["hospitals"][0]["hospital_id"] == 222


def test_worker_that_died_while_activating_is_replaced(created, workers, client):
    assert batches.claim_next_batch()
    assert batches.claim_next_batch() is None, "only one worker may activate a batch"
    die(created)

    sweep()
    workers.wait()

    assert client.get(f"/hospitals/bulk/{created}").json()["status"] == "completed"


def test_worker_that_died_does_not_block_a_cancel(upload, fake, workers, client):
    workers.hold = True
    batch_id = upload(make_csv(2), mode="async").json()["batch_id"]
    claim_row()
    client.delete(f"/hospitals/bulk/{batch_id}?mode=async")
    assert batches.claim_next_batch() is None, "the create may still be running"
    die(batch_id, 1)

    sweep()
    workers.wait()

    assert client.get(f"/hospitals/bulk/{batch_id}").json()["status"] == "cancelled"


def test_one_broken_batch_does_not_stop_the_sweeper(upload, workers, client, monkeypatch):
    workers.hold = True
    broken, expired = (upload(make_csv(1), mode="async").json()["batch_id"] for _ in range(2))
    for batch_id in (broken, expired):
        change_batch(batch_id, status="processing", deadline_at=now())
    recover = batches.recover

    def recover_or_fail(batch_id):
        if str(batch_id) == broken:
            raise RuntimeError("a bug")
        recover(batch_id)

    monkeypatch.setattr(batches, "recover", recover_or_fail)
    sweep()

    assert client.get(f"/hospitals/bulk/{expired}").json()["status"] == "failed"


def test_worker_survives_a_database_problem(upload, workers, monkeypatch):
    find = jobs.next_jobs
    failures = iter([OperationalError("select", {}, Exception("connection lost"))])

    def fail_once(most):
        for failure in failures:
            raise failure
        return find(most)

    monkeypatch.setattr(jobs, "next_jobs", fail_once)

    assert upload(make_csv(2)).json()["status"] == "completed"


@pytest.mark.parametrize("attempt", range(5))
def test_last_rows_finishing_together_finish_the_batch_once(upload, fake, attempt):
    fake.configure(create_delay=0.05)

    assert upload(make_csv(10)).json()["status"] == "completed"
    assert len(fake.hospitals()) == 10


def test_batch_ends_at_its_deadline(upload, workers, client):
    workers.hold = True
    batch_id = upload(make_csv(2), mode="async").json()["batch_id"]
    change_batch(batch_id, status="processing", deadline_at=now())

    sweep()

    report = client.get(f"/hospitals/bulk/{batch_id}").json()
    assert report["status"] == "failed"
    assert report["hospitals"][0]["error"]["code"] == "OUT_OF_TIME"


def test_waiting_for_a_turn_does_not_count_towards_the_deadline(upload, workers, client):
    workers.hold = True
    batch_id = upload(make_csv(2), mode="async").json()["batch_id"]
    change_batch(batch_id, deadline_at=now())

    sweep()
    claim_row()
    sweep()

    rows = client.get(f"/hospitals/bulk/{batch_id}").json()["hospitals"]
    assert [row["status"] for row in rows] == ["creating", "pending"]


# Resuming


def test_resume_retries_only_failed_rows(upload, fake, client):
    fake.fail_next("rejected")
    failed = upload(make_csv(3)).json()
    kept = {row["hospital_id"] for row in failed["hospitals"]} - {None}

    response = client.post(f"/hospitals/bulk/{failed['batch_id']}/resume?mode=sync")

    report = response.json()
    assert response.status_code == 200
    assert report["status"] == "completed"
    assert kept < {row["hospital_id"] for row in report["hospitals"]}
    assert len(fake.hospitals()) == 3


def test_rejected_file_is_corrected_without_losing_good_rows(upload, fake, client):
    rejected = upload("name,address,phone\nGood,1 Main St,\n+Plus,2 Main St,abc").json()
    url = f"/hospitals/bulk/{rejected['batch_id']}/resume?mode=sync"
    errors = client.get(rejected["links"]["errors_csv"]).content.decode("utf-8-sig")

    assert client.post(url).json()["error"]["code"] == "NEEDS_CORRECTIONS"
    unchanged = client.post(url, files={"file": ("errors.csv", errors)})
    fixed = client.post(url, files={"file": ("errors.csv", errors.replace("abc", "555-1234"))})

    assert unchanged.status_code == 422
    assert "phone number is not valid" in unchanged.json()["error"]["message"]
    assert fixed.json()["status"] == "completed"
    assert names(fake) == ["+Plus", "Good"]


@pytest.mark.parametrize(
    ("corrections", "reason"),
    [
        ("name,address\nA,B", "no 'row' column"),
        ("row,name,address\n1,Good,Changed\n2,A,B", "Row 1 did not fail"),
        ("row,name,address\n9,A,B", "Row 9 did not fail"),
        ("row,name,address\n2,A,B\n2,C,D", "appears twice"),
        ("row,name,address\n2,Good,1 Main St", "same as row 1"),
        ("row,name,address\n2,Ba\x00d,2 Main St", "hidden characters"),
        ("row,name,address\n2,,2 Main St", "name is missing"),
    ],
)
def test_unusable_corrections_change_nothing(upload, client, corrections, reason):
    rejected = upload("name,address\nGood,1 Main St\n,2 Main St").json()

    response = client.post(
        f"/hospitals/bulk/{rejected['batch_id']}/resume",
        files={"file": ("a.csv", corrections)},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "BAD_CORRECTIONS"
    assert reason in response.json()["error"]["message"]
    assert client.get(f"/hospitals/bulk/{rejected['batch_id']}").json() == rejected


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("name,address\nApollo,12 Main St,Pune", "more values than columns"),
        ("name,address\nApollo\u200bCare,1 Main St", "hidden characters"),
        (f"name,address\n{'N' * 300},1 Main St", "256 characters"),
        (f"name,address\n{'N' * 255} and more,1 Main St", "256 characters"),
    ],
)
def test_error_csv_sent_back_unchanged_is_refused(upload, client, fake, content, reason):
    rejected = upload(content).json()
    errors = client.get(rejected["links"]["errors_csv"]).content

    url = f"/hospitals/bulk/{rejected['batch_id']}/resume?mode=sync"
    response = client.post(url, files={"file": ("errors.csv", errors)})

    assert response.status_code == 422
    assert reason in response.json()["error"]["message"]
    assert fake.hospitals() == []


def test_corrections_need_only_the_row_column(upload, client, fake):
    """The error CSV puts a quote before +91, and people may delete the columns they do not need."""
    rejected = upload("name,address,phone\nApollo,,+91 98300 12345").json()
    url = f"/hospitals/bulk/{rejected['batch_id']}/resume?mode=sync"
    corrected = "row,name,address,phone\n1,Apollo,1 Main St,'+91 98300 12345"

    report = client.post(url, files={"file": ("a.csv", corrected)}).json()

    assert report["status"] == "completed"
    assert fake.hospitals()[0]["phone"] == "+91 98300 12345"


def test_every_bad_row_must_be_corrected(upload, client):
    rejected = upload("name,address\nA,\nB,").json()

    response = client.post(
        f"/hospitals/bulk/{rejected['batch_id']}/resume",
        files={"file": ("a.csv", "row,name,address\n1,A,1 Main St")},
    )

    assert "Row 2 is missing" in response.json()["error"]["message"]


def test_only_stopped_batches_can_be_resumed(upload, client):
    done = upload(make_csv(1)).json()["batch_id"]
    too_long = upload(make_csv(21)).json()["batch_id"]

    assert client.post(f"/hospitals/bulk/{done}/resume").json()["error"]["code"] == "CANNOT_RESUME"
    assert (
        client.post(f"/hospitals/bulk/{too_long}/resume").json()["error"]["code"]
        == "NEEDS_NEW_UPLOAD"
    )


# Cancelling


def test_cancel_removes_created_hospitals(upload, fake, client):
    fake.fail_next("rejected")
    batch_id = upload(make_csv(3)).json()["batch_id"]
    assert len(fake.hospitals()) == 2

    response = client.delete(f"/hospitals/bulk/{batch_id}?mode=sync")

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert all(row["error"] is None for row in response.json()["hospitals"])
    assert fake.hospitals() == []


def test_cancel_waits_for_running_creates(upload, fake, workers, client):
    fake.configure(create_delay=0.3)
    batch_id = upload(make_csv(5), mode="async").json()["batch_id"]

    response = client.delete(f"/hospitals/bulk/{batch_id}?mode=sync")
    workers.wait()

    assert response.json()["status"] == "cancelled"
    assert fake.hospitals() == []


def test_failed_cancel_can_be_sent_again(upload, fake, client):
    fake.fail_next("rejected")
    batch_id = upload(make_csv(2)).json()["batch_id"]
    fake.configure(down=True)
    failed = client.delete(f"/hospitals/bulk/{batch_id}?mode=sync").json()
    assert failed["status"] == "cancel_failed"
    assert failed["error"]["how_to_fix"] == "Send the cancel request again."

    fake.configure()
    assert client.delete(f"/hospitals/bulk/{batch_id}?mode=sync").json()["status"] == "cancelled"


def test_live_batch_cannot_be_cancelled(upload, fake, client):
    batch_id = upload(make_csv(1)).json()["batch_id"]

    response = client.delete(f"/hospitals/bulk/{batch_id}")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CANNOT_CANCEL"
    assert len(fake.hospitals()) == 1

"""Whole uploads, from the request to the report."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from prometheus_client import generate_latest
from sqlalchemy.exc import OperationalError

from app import batches
from tests.conftest import make_csv


def test_full_file_is_created_and_activated(upload, fake):
    response = upload(make_csv(20))

    report = response.json()
    assert response.status_code == 200
    assert report["status"] == "completed"
    assert report["total_hospitals"] == report["processed_hospitals"] == 20
    assert report["failed_hospitals"] == 0
    assert report["batch_activated"] is True
    assert report["error"] is None
    assert {row["status"] for row in report["hospitals"]} == {"created_and_activated"}

    hospitals = {h["id"]: h for h in fake.hospitals()}
    assert len(hospitals) == 20
    assert all(h["active"] for h in hospitals.values())
    # Each ID belongs to its own row, although creates finish in any order.
    for row in report["hospitals"]:
        assert hospitals[row["hospital_id"]]["name"] == row["name"] == f"Hospital {row['row']}"


def test_report_has_every_field_from_the_brief(upload):
    report = upload(make_csv(1)).json()

    assert {
        "batch_id",
        "total_hospitals",
        "processed_hospitals",
        "failed_hospitals",
        "processing_time_seconds",
        "batch_activated",
        "hospitals",
    } <= report.keys()
    assert {"row", "hospital_id", "name", "status"} <= report["hospitals"][0].keys()


def test_async_returns_at_once_and_progress_follows(upload, client, workers):
    workers.hold = True
    response = upload(make_csv(2), mode="async")

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    url = response.headers["Location"]

    workers.wait()
    progress = client.get(url)
    assert progress.status_code == 200
    assert progress.json()["status"] == "completed"
    # Every mode returns the same fields.
    assert progress.json().keys() == response.json().keys()


def test_auto_stops_waiting_and_reports_progress(upload, workers, settings):
    settings(auto_wait_seconds=0.1)
    workers.hold = True

    response = upload(make_csv(2), mode="auto")

    assert response.status_code == 202
    assert response.json()["batch_activated"] is False


def test_invalid_file_creates_nothing_and_lists_every_problem(upload, client, fake):
    response = upload("name,address,phone\nGood,1 Main St,\n,2 Main St,\nBad Phone,3 Main St,abc")

    report = response.json()
    assert response.status_code == 422
    assert report["status"] == "rejected"
    assert report["failed_hospitals"] == 2
    assert [bool(row["error"]) for row in report["hospitals"]] == [False, True, True]
    assert report["hospitals"][1]["error"]["message"].startswith(
        "Row 2 (line 3 in your spreadsheet): The name is missing."
    )
    assert fake.hospitals() == []

    errors = client.get(report["links"]["errors_csv"])
    assert errors.status_code == 200
    assert errors.headers["content-type"].startswith("text/csv")
    assert "Good" not in errors.text
    assert "Bad Phone" in errors.text


def test_21_rows_are_refused(upload, fake):
    response = upload(make_csv(21))

    report = response.json()
    assert response.status_code == 422
    assert report["error"]["code"] == "TOO_MANY_ROWS"
    assert report["total_hospitals"] == 21
    assert report["links"]["errors_csv"] is None
    assert fake.hospitals() == []


def test_values_that_postgres_cannot_store_do_not_break_the_report(upload):
    response = upload("name,address,phone\nCi\x00ty,1 Main St,")

    assert response.status_code == 422
    assert response.json()["hospitals"][0]["error"]["code"] == "HIDDEN_CHARACTERS"


@pytest.mark.parametrize("content", [make_csv(2), "name,address\nA,", "", make_csv(21)])
def test_checking_a_file_finds_the_same_problems_as_uploading_it(client, upload, fake, content):
    checked = client.post("/hospitals/bulk/validate", files={"file": ("a.csv", content)})
    assert fake.hospitals() == []
    uploaded = upload(content)

    assert checked.status_code == uploaded.status_code
    assert checked.json().keys() == uploaded.json().keys()
    assert checked.json()["batch_id"] is None
    if checked.status_code == 200:
        assert checked.json()["status"] == "valid"
    else:
        same = ("status", "summary", "error", "failed_hospitals", "hospitals")
        assert [checked.json()[key] for key in same] == [uploaded.json()[key] for key in same]


def test_checking_a_file_does_not_mention_an_error_csv(client):
    """Nothing is saved, so there is none."""
    file = {"file": ("a.csv", "name,address\nA,")}
    report = client.post("/hospitals/bulk/validate", files=file).json()

    assert report["next_step"] == "Fix the row in your file."


def test_same_key_returns_the_same_batch(upload, fake):
    first = upload(make_csv(2), Idempotency_Key="abc").json()
    again = upload(make_csv(2), Idempotency_Key="abc").json()
    other_file = upload(make_csv(3), Idempotency_Key="abc")

    assert again == first
    assert len(fake.hospitals()) == 2
    assert other_file.status_code == 409
    assert other_file.json()["error"]["code"] == "KEY_REUSED"


def test_same_key_sent_many_times_at_once_creates_one_batch(upload, fake):
    with ThreadPoolExecutor(8) as pool:
        send = [pool.submit(upload, make_csv(3), Idempotency_Key="abc") for _ in range(8)]
        ids = {future.result().json()["batch_id"] for future in send}

    assert len(ids) == 1
    assert len(fake.hospitals()) == 3


@pytest.mark.parametrize(("file_kb", "extra_kb"), [(257, 0), (1, 300)])
def test_large_upload_is_refused(client, file_kb, extra_kb):
    """The first is only just too big for a file, and the second only as a whole request."""
    response = client.post(
        "/hospitals/bulk",
        files={"file": ("a.csv", b"x" * file_kb * 1024)},
        data={"extra": "x" * extra_kb * 1024},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"


def test_full_queue_refuses_new_work(upload, workers, settings):
    settings(max_queued_batches=1)
    workers.hold = True
    assert upload(make_csv(1), mode="async").status_code == 202

    response = upload(make_csv(1), mode="async")

    assert response.status_code == 503
    assert response.headers["Retry-After"]
    assert response.json()["error"]["code"] == "QUEUE_FULL"


def test_other_errors_share_one_shape(client):
    replies = [
        (404, client.get(f"/hospitals/bulk/{uuid4()}")),
        (404, client.get("/nothing-here")),
        (405, client.put("/hospitals/bulk")),
        (422, client.get("/hospitals/bulk/not-a-uuid")),
        (422, client.post("/hospitals/bulk")),
        (422, client.post("/hospitals/bulk?mode=later", files={"file": ("a", b"")})),
    ]

    for status, response in replies:
        assert response.status_code == status
        assert response.json().keys() == {"error"}


def test_every_error_looks_the_same(upload, client):
    fields = {"code", "message", "how_to_fix", "can_retry"}
    refused_request = client.get(f"/hospitals/bulk/{uuid4()}").json()
    refused_file = upload(make_csv(21)).json()
    refused_row = upload("name,address\nA,").json()["hospitals"][0]

    for reply in (refused_request, refused_file, refused_row):
        assert reply["error"].keys() == fields


def test_errors_csv_is_missing_when_nothing_failed(upload, client):
    batch_id = upload(make_csv(1)).json()["batch_id"]

    assert client.get(f"/hospitals/bulk/{batch_id}/errors.csv").status_code == 404


def test_summaries_are_grammatical(upload):
    one, many = upload(make_csv(1)).json(), upload(make_csv(2)).json()

    assert one["summary"] == "Done. 1 hospital was created and activated."
    assert many["summary"] == "Done. All 2 hospitals were created and activated."


def test_long_values_are_not_stored_whole(upload):
    report = upload(f"name,address\n{'x' * 5000},Road 1").json()

    assert report["status"] == "rejected"
    assert len(report["hospitals"][0]["name"]) == 256


def test_invented_methods_do_not_create_new_metrics(client):
    client.request("INVENTED", "/")

    assert 'method="INVENTED"' not in generate_latest().decode()


def test_upload_without_postgres_gets_a_503(upload, monkeypatch):
    def fail(*_):
        raise OperationalError("insert", {}, Exception("connection lost"))

    monkeypatch.setattr(batches, "start", fail)

    response = upload(make_csv(1))

    assert response.status_code == 503
    assert response.headers["Retry-After"]
    assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"

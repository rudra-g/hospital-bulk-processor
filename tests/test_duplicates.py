import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest

from app import duplicates
from app.csv_file import match_key
from app.directory import Directory
from tests.conftest import make_csv

FASTAPI_THREADS = 40  # shared by everything that does not have its own


@pytest.fixture
def check(client):
    def send(content: str) -> dict:
        files = {"file": ("again.csv", content)}
        return client.post("/hospitals/bulk/validate", files=files).json()

    return send


def warned_rows(report: dict) -> list[int]:
    return [row["row"] for row in report["hospitals"] if row["warning"]]


def test_same_hospital_is_found_in_a_different_file(check, upload):
    created = upload(make_csv(3)).json()["hospitals"][1]

    # Another order, other capitals and spacing, another phone, and one new hospital.
    report = check("address,name,phone\n9 New Rd,New,\n2  MAIN st,hospital 2,555-9999")

    assert report["status"] == "valid"
    assert warned_rows(report) == [2]
    assert f"number {created['hospital_id']}, active" in report["hospitals"][1]["warning"]
    assert report["warning"].startswith("1 of 2 hospitals looks like a duplicate")


def test_new_hospitals_give_no_warning(check, upload):
    upload(make_csv(2))

    report = check("name,address\nHospital 1,Another Address\nHospital 9,1 Main St")

    assert report["warning"] is None
    assert warned_rows(report) == []


def test_hospitals_deleted_from_the_directory_give_no_warning(check, upload, fake):
    batch_id = upload(make_csv(2)).json()["batch_id"]
    fake.http.delete(f"/hospitals/batch/{batch_id}").raise_for_status()

    assert check(make_csv(2))["warning"] is None


def test_only_the_deleted_hospital_gives_no_warning(check, upload, fake):
    first = upload(make_csv(3)).json()["hospitals"][0]
    fake.http.delete(f"/hospitals/{first['hospital_id']}").raise_for_status()

    assert warned_rows(check(make_csv(3))) == [2, 3]


def test_older_copy_is_found_when_the_newer_one_is_gone(check, upload, fake):
    upload(make_csv(1))
    newer = upload(make_csv(1)).json()["batch_id"]
    fake.http.delete(f"/hospitals/batch/{newer}").raise_for_status()

    assert warned_rows(check(make_csv(1))) == [1]


def test_reused_ids_are_not_mistaken_for_our_hospitals(check, upload, fake):
    upload(make_csv(1))
    fake.restart()
    fake.http.post("/hospitals/", json={"name": "Someone Else", "address": "Elsewhere"})

    assert check(make_csv(1))["warning"] is None


def test_hospitals_being_created_by_another_upload_are_found(check, upload, workers):
    workers.hold = True
    upload(make_csv(2), mode="async")

    report = check(make_csv(2))

    assert warned_rows(report) == [1, 2]
    assert "right now" in report["hospitals"][0]["warning"]
    assert report["warning"].startswith("2 of 2 hospitals look like duplicates")


def test_says_so_when_the_directory_cannot_be_asked(check, upload, fake):
    upload(make_csv(1))
    fake.configure(down=True)

    report = check(make_csv(1))

    assert report["status"] == "valid"
    assert "could not check" in report["hospitals"][0]["warning"]


def test_directory_is_not_called_without_a_match(check, upload, monkeypatch):
    upload(make_csv(1))
    list_batch = Mock(return_value=[])
    monkeypatch.setattr(Directory, "list_batch", list_batch)

    check("name,address\nNew,9 New Rd")

    list_batch.assert_not_called()


def test_hospitals_being_removed_are_not_called_being_created(check, client, upload, fake, workers):
    fake.fail_next("rejected")
    batch_id = upload(make_csv(2)).json()["batch_id"]
    workers.hold = True
    client.delete(f"/hospitals/bulk/{batch_id}?mode=async")

    (warning,) = [row["warning"] for row in check(make_csv(2))["hospitals"] if row["warning"]]

    assert warning.startswith("Already in the directory")


def test_slow_checks_do_not_hold_up_other_requests(client, monkeypatch):
    done = Event()
    monkeypatch.setattr(duplicates, "find", lambda rows: done.wait(5) and {})
    file = {"file": ("a.csv", make_csv(1))}
    with client, ThreadPoolExecutor(FASTAPI_THREADS) as pool:
        checks = [
            pool.submit(client.post, "/hospitals/bulk/validate", files=file)
            for _ in range(FASTAPI_THREADS)
        ]
        time.sleep(0.5)
        started = time.monotonic()
        client.get("/health")
        took = time.monotonic() - started
        done.set()

    assert took < 1
    assert all(check.result().status_code == 200 for check in checks)


def test_cancelled_hospitals_give_no_warning(check, client, upload, fake):
    fake.fail_next("rejected")
    failed = upload(make_csv(3)).json()
    assert len(warned_rows(check(make_csv(3)))) == 2
    client.delete(f"/hospitals/bulk/{failed['batch_id']}?mode=sync")

    assert check(make_csv(3))["warning"] is None


def test_corrected_hospital_is_found_by_its_new_name(check, client, upload):
    rejected = upload("name,address\n,1 Main St").json()
    client.post(
        f"/hospitals/bulk/{rejected['batch_id']}/resume?mode=sync",
        files={"file": ("a.csv", "row,name,address\n1,Corrected,1 Main St")},
    )

    assert warned_rows(check("name,address\nCorrected,1 Main St")) == [1]


def test_hospitals_from_many_earlier_files_are_all_found(check, upload):
    rows = make_csv(8).splitlines()
    for row in rows[1:]:
        upload(f"{rows[0]}\n{row}")

    warnings = [hospital["warning"] for hospital in check(make_csv(8))["hospitals"]]

    assert all(warning.startswith("Already in the directory") for warning in warnings)


def test_warning_does_not_stop_an_upload(check, upload):
    upload(make_csv(2))

    assert check(make_csv(2))["warning"]
    assert upload(make_csv(2)).json()["status"] == "completed"


def test_near_duplicates_inside_one_file_are_found(check):
    report = check("name,address,phone\nCity,1 Main St,555-0101\nCITY,1  main st,555-0102")

    assert report["status"] == "valid"
    assert warned_rows(report) == [2]
    assert "as row 1" in report["hospitals"][1]["warning"]


def test_match_key_keeps_name_and_address_apart():
    assert match_key("A B", "C") != match_key("A", "B C")
    assert match_key("Caf\u00e9", "X") == match_key("CAFE\u0301", " x ")

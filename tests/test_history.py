import pytest

from tests.conftest import make_csv


def test_history_lists_every_kind_of_upload_newest_first(client, upload, fake):
    assert client.get("/hospitals/bulk").json() == {"batches": []}
    done = upload(make_csv(2)).json()
    rejected = upload("name,address\nA,").json()
    fake.fail_next("rejected")
    failed = upload(make_csv(3)).json()

    listed = client.get("/hospitals/bulk").json()["batches"]

    # An entry is the full report without its hospitals, and nothing else differs.
    for report in (failed, rejected, done):
        del report["hospitals"]
    assert listed == [failed, rejected, done]
    assert listed[0]["file_name"] == "hospitals.csv"


def test_history_keeps_its_order_after_a_resume(client, upload, fake):
    fake.fail_next("rejected")
    older = upload(make_csv(2)).json()
    newer = upload(make_csv(1)).json()
    client.post(f"/hospitals/bulk/{older['batch_id']}/resume?mode=sync")

    listed = client.get("/hospitals/bulk").json()["batches"]

    assert [batch["batch_id"] for batch in listed] == [newer["batch_id"], older["batch_id"]]
    assert listed[1]["created_at"] == older["created_at"]


def test_history_limit(client, upload):
    for _ in range(3):
        upload(make_csv(1))

    assert len(client.get("/hospitals/bulk?limit=2").json()["batches"]) == 2


@pytest.mark.parametrize("limit", ["0", "101", "all"])
def test_bad_limits_are_refused(client, limit):
    response = client.get(f"/hospitals/bulk?limit={limit}")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


def test_odd_file_names_are_safe(client):
    name = "../../e\u202etc" + "x" * 300 + ".csv"
    client.post("/hospitals/bulk?mode=sync", files={"file": (name, make_csv(1))})

    (batch,) = client.get("/hospitals/bulk").json()["batches"]

    assert len(batch["file_name"]) == 255
    assert "\u202e" not in batch["file_name"]

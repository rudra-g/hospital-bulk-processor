"""The fake must behave like the live API, or tests that use it prove nothing."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from fake_directory.main import FakeSettings, create_app


@pytest.fixture
def client():
    return TestClient(create_app(FakeSettings(create_delay=0, hang_seconds=0)))


def create(client, batch_id, name="City Hospital"):
    return client.post(
        "/hospitals/",
        json={"name": name, "address": "1 Main St", "creation_batch_id": str(batch_id)},
    )


def set_faults(client, *faults):
    settings = {"create_delay": 0, "hang_seconds": 0, "faults": faults}
    assert client.put("/_fake/settings", json=settings).status_code == 200


def test_batch_hospitals_start_inactive(client):
    response = create(client, uuid4())

    assert response.status_code == 200
    assert response.json()["active"] is False
    assert response.json()["phone"] is None
    assert not response.json()["created_at"].endswith("Z")


def test_second_activation_is_refused(client):
    batch_id = uuid4()
    create(client, batch_id)

    first = client.patch(f"/hospitals/batch/{batch_id}/activate")
    second = client.patch(f"/hospitals/batch/{batch_id}/activate")

    assert (first.status_code, first.json()["activated_count"]) == (200, 1)
    assert second.status_code == 400
    assert "already active" in second.json()["detail"]


def test_empty_batch_is_not_found(client):
    assert client.get(f"/hospitals/batch/{uuid4()}").status_code == 404


def test_deleting_a_batch_leaves_other_batches(client):
    ours, theirs = uuid4(), uuid4()
    create(client, ours)
    create(client, theirs)

    assert client.delete(f"/hospitals/batch/{ours}").json()["deleted_count"] == 1
    assert client.get(f"/hospitals/batch/{ours}").status_code == 404
    assert len(client.get(f"/hospitals/batch/{theirs}").json()) == 1


def test_restart_forgets_hospitals_and_reuses_ids(client):
    batch_id = uuid4()
    first_id = create(client, batch_id).json()["id"]

    client.post("/_fake/restart")

    assert client.get(f"/hospitals/batch/{batch_id}").status_code == 404
    assert create(client, batch_id).json()["id"] == first_id


@pytest.mark.parametrize(
    ("fault", "code"), [("error", 500), ("rejected", 422), ("rate_limited", 429)]
)
def test_failed_create_creates_nothing_then_recovers(client, fault, code):
    batch_id = uuid4()
    set_faults(client, fault)

    assert create(client, batch_id).status_code == code
    assert client.get(f"/hospitals/batch/{batch_id}").status_code == 404
    assert create(client, batch_id).status_code == 200


def test_everything_fails_while_down(client):
    client.put("/_fake/settings", json={"down": True})
    assert client.get("/").status_code == 503

    client.put("/_fake/settings", json={"down": False})
    assert client.get("/").status_code == 200

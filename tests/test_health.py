import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app import main

NOTHING_LISTENS_HERE = "postgresql+psycopg://hospital@127.0.0.1:1/hospital"
client = TestClient(main.app)


@pytest.fixture
def no_postgres(monkeypatch):
    unreachable = create_engine(NOTHING_LISTENS_HERE)
    monkeypatch.setattr(main, "engine", lambda: unreachable)


def check_health(code: int, status: str) -> None:
    response = client.get("/health")

    assert response.status_code == code
    assert response.json() == {"status": status}
    assert client.head("/health").status_code == code


def test_healthy(postgres):
    check_health(200, "ok")


def test_unhealthy_without_postgres(no_postgres):
    check_health(503, "unavailable")

"""Tests run against a real Postgres and a fake directory that answers over real HTTP."""

import os
import threading
import time
from functools import partial
from uuid import UUID

# Set before the app is imported. Short times keep the tests fast.
FAST = {
    "RETRY_DELAYS_SECONDS": "0.05,0.05,0.05,0.05",
    "REQUEST_TIMEOUT_SECONDS": "0.5",
    "AUTO_WAIT_SECONDS": "20",
    "FIRST_CREATES_PER_MINUTE": "600",
}
os.environ.update(FAST)

import httpx
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from testcontainers.community.postgres import PostgresContainer

from app import batches, jobs, pace, worker
from app.batches import Claim
from app.config import get_settings
from app.db import UNFINISHED, Batch, engine, now, session
from app.directory import directory
from app.main import app
from fake_directory.main import FakeSettings, create_app

QUICK = {"create_delay": 0, "hang_seconds": 1}


class FakeDirectory:
    """Controls the fake directory from a test."""

    def __init__(self, url: str) -> None:
        self.http = httpx.Client(base_url=url, timeout=5)

    def reset(self) -> None:
        self.configure()
        self.http.post("/_fake/restart")

    def configure(self, **settings) -> None:
        self.http.put("/_fake/settings", json=QUICK | settings).raise_for_status()

    def fail_next(self, *faults: str) -> None:
        self.configure(faults=faults)

    def restart(self) -> None:
        self.http.post("/_fake/restart")

    def hospitals(self) -> list[dict]:
        return self.http.get("/hospitals/").json()

    def add(self, batch_id, name: str, address: str, phone: str | None = None) -> dict:
        body = {"name": name, "address": address, "phone": phone}
        return self.http.post(
            "/hospitals/", json=body | {"creation_batch_id": str(batch_id)}
        ).json()


# The real one, because the tests replace it.
find_jobs = jobs.next_jobs


class Workers:
    """Runs the real worker loop in this process. While `hold` is set, it finds nothing to do."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.hold = False
        self.running = 0
        self.errors: list[Exception] = []
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=worker.work_until, args=(self.stopping, 10))

    @property
    def hold(self) -> bool:
        return self._hold

    @hold.setter
    def hold(self, value: bool) -> None:
        with self.lock:  # so that a search for work that has already begun ends first
            self._hold = value

    def next_jobs(self, most):
        with self.lock:
            found = [] if self.hold else find_jobs(most)
            self.running += len(found)
        return [partial(self.do, job) for job in found]

    def do(self, job) -> None:
        try:
            job()
        except Exception as error:
            self.errors.append(error)
        finally:
            with self.lock:
                self.running -= 1

    def wait(self) -> None:
        """Starts the work if it was held back, and waits until there is nothing left to do."""
        self.hold = False
        give_up = time.monotonic() + 20
        while time.monotonic() < give_up:
            with self.lock:
                if not self.running and not work_left():
                    return
            time.sleep(0.01)
        raise AssertionError("the workers did not finish")


def claim_row() -> Claim | None:
    return next(iter(batches.claim_next_rows(1)), None)


def work_left() -> bool:
    with session() as db:
        due = Batch.status.in_(UNFINISHED) | (Batch.check_again_at <= now())
        return db.scalar(select(func.count()).where(due)) > 0


@pytest.fixture(scope="session")
def postgres():
    with PostgresContainer("postgres:17-alpine", driver="psycopg") as container:
        get_settings().database_url = container.get_connection_url()
        command.upgrade(Config("alembic.ini"), "head")
        yield


@pytest.fixture(scope="session")
def fake_directory_url():
    config = uvicorn.Config(create_app(FakeSettings(**QUICK)), port=0, log_config=None)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    thread.join()


@pytest.fixture
def fake(fake_directory_url):
    get_settings().hospital_api_url = fake_directory_url
    directory.cache_clear()
    fake = FakeDirectory(fake_directory_url)
    fake.reset()
    return fake


@pytest.fixture
def workers(postgres, fake, monkeypatch):
    with engine().begin() as connection:
        connection.execute(text("TRUNCATE batches, pace, upload_counts CASCADE"))
    workers = Workers()
    monkeypatch.setattr(jobs, "next_jobs", workers.next_jobs)
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(pace, "PAUSE_SECONDS", 0.05)
    workers.thread.start()
    yield workers
    workers.stopping.set()
    workers.thread.join()
    assert workers.errors == []


@pytest.fixture
def settings(monkeypatch):
    """Changes a setting for one test."""

    def change(**values) -> None:
        for name, value in values.items():
            monkeypatch.setattr(get_settings(), name, value)

    return change


@pytest.fixture
def client(workers):
    return TestClient(app)


def make_csv(count: int = 3, header: str = "name,address,phone") -> str:
    lines = [f"Hospital {n},{n} Main St,555-01{n:02}" for n in range(1, count + 1)]
    return "\n".join([header, *lines])


@pytest.fixture
def upload(client):
    def send(content: str | bytes, mode: str = "auto", **headers: str):
        return client.post(
            f"/hospitals/bulk?mode={mode}",
            files={"file": ("hospitals.csv", content, "text/csv")},
            headers={name.replace("_", "-"): value for name, value in headers.items()},
        )

    return send


def change_batch(batch_id: str, **values) -> None:
    with session() as db, db.begin():
        batch = db.get(Batch, UUID(batch_id))
        for name, value in values.items():
            setattr(batch, name, value)

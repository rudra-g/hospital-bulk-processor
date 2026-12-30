"""Checks speed and recovery on the real containers, by breaking things.

    uv run pytest tests_stack -s

This starts the whole stack with the fake directory, which copies the live API's 5 s creates.
"""

import os
import subprocess
import time
from collections import Counter

import httpx
import pytest

os.environ.setdefault("COMPOSE_FILE", os.pathsep.join(["docker-compose.yml", "compose.fake.yml"]))
api = httpx.Client(base_url="http://localhost:8000", timeout=700)
fake = httpx.Client(base_url="http://localhost:9000", timeout=10)
grafana = httpx.Client(
    base_url="http://localhost:3000",
    auth=("admin", os.environ.get("GRAFANA_PASSWORD", "admin")),
    timeout=10,
)


def compose(*args: str) -> None:
    subprocess.run(["docker", "compose", *args], check=True, capture_output=True)


def upload(count: int = 20, mode: str = "sync") -> dict:
    lines = [f"Hospital {n},{n} Main St,555-01{n:02}" for n in range(1, count + 1)]
    content = "\n".join(["name,address,phone", *lines])
    response = api.post(f"/hospitals/bulk?mode={mode}", files={"file": ("a.csv", content)})
    assert response.status_code in (200, 202), response.text
    return response.json()


def finish(batch_id: str, within: float) -> dict:
    give_up = time.monotonic() + within
    while time.monotonic() < give_up:
        try:
            report = api.get(f"/hospitals/bulk/{batch_id}").json()
            if report.get("status") not in ("queued", "processing", "activating", None):
                return report
        except httpx.HTTPError:
            pass  # the web app is restarting
        time.sleep(0.5)
    raise AssertionError(f"not finished within {within} s: {report['summary']}")


def check_complete(report: dict) -> None:
    """The directory must hold exactly our hospitals, once each, and all active."""
    assert report["status"] == "completed", report["summary"]
    found = fake.get(f"/hospitals/batch/{report['batch_id']}").json()
    assert Counter(h["name"] for h in found) == Counter(h["name"] for h in report["hospitals"])
    assert all(hospital["active"] for hospital in found)
    assert {h["id"] for h in found} == {h["hospital_id"] for h in report["hospitals"]}


@pytest.fixture(scope="module", autouse=True)
def stack():
    compose("up", "--build", "--detach", "--wait", "api", "worker", "sweeper", "grafana")
    compose("up", "--detach")
    yield


@pytest.fixture(autouse=True)
def healthy_directory():
    fake.put("/_fake/settings", json={}).raise_for_status()


def timed(label: str, started: float) -> float:
    seconds = time.monotonic() - started
    print(f"\n  {label}: {seconds:.1f} s")
    return seconds


def test_full_file_takes_under_15_seconds():
    started = time.monotonic()
    check_complete(upload())
    assert timed("20 hospitals", started) < 15


def test_ten_full_files_do_not_wait_for_each_other():
    started = time.monotonic()
    ids = [upload(mode="async")["batch_id"] for _ in range(10)]
    time.sleep(3)
    for batch_id in ids:
        rows = api.get(f"/hospitals/bulk/{batch_id}").json()["hospitals"]
        assert any(row["status"] != "pending" for row in rows), "a file is still waiting"
    for batch_id in ids:
        check_complete(finish(batch_id, within=30))
    assert timed("10 files of 20", started) < 20


def test_killed_worker():
    batch_id = upload(mode="async")["batch_id"]
    time.sleep(3)  # creates are running
    compose("kill", "worker")
    started = time.monotonic()
    compose("start", "worker")
    check_complete(finish(batch_id, within=120))
    timed("recovery after killing the worker", started)


def test_one_worker_dies_and_the_others_carry_on():
    # Enough rows to keep every worker busy, so that the one that dies is holding some.
    batch_ids = [upload(mode="async")["batch_id"] for _ in range(10)]
    time.sleep(3)
    listed = subprocess.run(["docker", "compose", "ps", "-q", "worker"], capture_output=True)
    victim = listed.stdout.decode().split()[0]
    subprocess.run(["docker", "kill", victim], check=True, capture_output=True)
    started = time.monotonic()
    try:
        for batch_id in batch_ids:
            check_complete(finish(batch_id, within=120))
        timed("recovery after one of the workers died", started)
    finally:
        compose("start", "worker")


def test_restarted_web_app_and_sweeper():
    batch_id = upload(mode="async")["batch_id"]
    time.sleep(2)
    started = time.monotonic()
    compose("restart", "api", "sweeper")
    check_complete(finish(batch_id, within=120))
    timed("completion after restarting the web app and sweeper", started)


def test_restarted_postgres():
    batch_id = upload(mode="async")["batch_id"]
    time.sleep(4)
    started = time.monotonic()
    compose("restart", "postgres")
    check_complete(finish(batch_id, within=150))
    timed("completion after restarting Postgres", started)


def test_directory_down_for_a_minute():
    fake.put("/_fake/settings", json={"down": True})
    batch_id = upload(mode="async")["batch_id"]
    started = time.monotonic()
    time.sleep(60)
    fake.put("/_fake/settings", json={})
    check_complete(finish(batch_id, within=120))
    timed("completion despite a 60 s outage", started)


def test_deployment_lets_creates_finish():
    batch_id = upload(count=5, mode="async")["batch_id"]
    time.sleep(2)
    compose("restart", "worker")
    report = finish(batch_id, within=30)
    check_complete(report)


def test_uploads_are_limited():
    replies = [
        api.post("/hospitals/bulk/validate", files={"file": ("a.csv", "name,address\nA,B")})
        for _ in range(401)  # more than two minutes' worth, in case the minute changes
    ]
    assert replies[-1].status_code == 429
    assert replies[-1].json()["error"]["code"] == "TOO_MANY_UPLOADS"


def test_alert_fires_when_the_web_app_stops():
    compose("stop", "api")
    started = time.monotonic()
    try:
        while time.monotonic() - started < 150:
            alerts = grafana.get("/api/prometheus/grafana/api/v1/alerts").json()["data"]["alerts"]
            firing = [a["labels"]["alertname"] for a in alerts if a["state"] == "Alerting"]
            if "App down" in firing:
                break
            time.sleep(3)
        else:
            raise AssertionError(f"no alert, only: {alerts}")
        assert timed("alert after stopping the web app", started) < 125
    finally:
        compose("start", "api")

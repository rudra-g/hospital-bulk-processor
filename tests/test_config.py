from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def load() -> Settings:
    return Settings(_env_file=None)


def test_defaults_are_valid():
    settings = load()

    assert settings.max_rows == 20
    assert settings.max_tries == 7
    assert settings.claim_expiry_seconds == 75  # two calls of 35 seconds each, and 5 to spare


def test_environment_overrides_defaults(monkeypatch):
    monkeypatch.setenv("MAX_ROWS", "25")
    monkeypatch.setenv("RETRY_DELAYS_SECONDS", "1, 2, 3")

    settings = load()

    assert settings.max_rows == 25
    assert settings.retry_delays_seconds == (1, 2, 3)
    assert settings.max_tries == 4


def test_deadline_must_outlast_every_try(monkeypatch):
    # 7 tries of up to 70 s each, plus waits of 530 s.
    monkeypatch.setenv("BATCH_DEADLINE_SECONDS", "310")

    with pytest.raises(ValidationError, match="more than 1020"):
        load()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_ROWS", "0"),
        ("RETRY_DELAYS_SECONDS", "5,soon"),
        ("HOSPITAL_API_URL", "not a url"),
        ("LOG_LEVEL", "LOUD"),
    ],
)
def test_bad_values_are_refused(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        load()


def test_example_file_matches_the_defaults():
    """Keeps .env.example complete and correct as settings change."""
    path = Path(__file__).parent.parent / ".env.example"
    lines = path.read_text().splitlines()
    listed = {
        line.split("=", 1)[0].lower() for line in lines if "=" in line and not line.startswith("#")
    }

    set_by_compose = {"database_url"}
    used_by_compose = {
        "postgres_password",
        "grafana_password",
        "alert_webhook_url",
        "site_address",
        "grafana_address",
    }
    assert listed - used_by_compose == set(Settings.model_fields) - set_by_compose
    assert Settings(_env_file=path) == load()


def test_calls_are_divided_between_workers(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_CALLS", "50")
    monkeypatch.setenv("WORKER_PROCESSES", "4")
    assert load().calls_per_process == 12

    monkeypatch.setenv("WORKER_PROCESSES", "51")
    with pytest.raises(ValidationError, match="at least WORKER_PROCESSES"):
        load()

import json
import logging

import pytest
import structlog

from app.logs import configure_logs


@pytest.fixture(autouse=True)
def restore_logging():
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    yield
    root.handlers, root.level = handlers, level
    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()


def test_every_line_is_json_and_carries_the_batch_id(capsys):
    configure_logs("INFO")
    structlog.contextvars.bind_contextvars(batch_id="abc")

    structlog.get_logger("ours").info("row_created", row=3)
    logging.getLogger("some.library").warning("from a library")

    ours, library = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert ours["event"] == "row_created"
    assert ours["row"] == 3
    assert library["event"] == "from a library"
    assert ours["batch_id"] == library["batch_id"] == "abc"


def test_exceptions_stay_on_one_line(capsys):
    configure_logs("INFO")

    try:
        raise ValueError("broken")
    except ValueError:
        structlog.get_logger("ours").exception("it_failed")

    (line,) = capsys.readouterr().out.splitlines()
    assert "ValueError: broken" in json.loads(line)["exception"]

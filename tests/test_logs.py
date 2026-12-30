import json
import logging

import pytest
import structlog
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.db import engine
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


def test_visitors_can_be_counted(client, capsys):
    """The dashboard searches the logs for exactly these texts."""
    configure_logs("INFO")

    our_page = str(client.base_url.join("/"))
    client.get("/hospitals/bulk", headers={"Referer": our_page})
    client.get("/hospitals/bulk", headers={"Referer": f"{our_page}?utm_source=mail"})
    client.get("/hospitals/bulk")
    client.get("/hospitals/bulk", headers={"Referer": "https://example.com/"})
    client.get("/health")

    lines = capsys.readouterr().out.splitlines()
    requests = [line for line in lines if '"event": "request"' in line]
    assert ['"via": "page"' in line for line in requests] == [True, True, False, False]
    assert all('"path": "/hospitals/bulk"' in line for line in requests)
    assert all('"status": 200' in line and '"visitor": "' in line for line in requests)
    assert "testclient" not in "".join(requests)  # the address


def test_database_errors_do_not_contain_uploaded_data(client):
    with engine().connect() as connection, pytest.raises(ProgrammingError) as error:
        connection.execute(text("SELECT :name FROM missing_table"), {"name": "Secret Hospital"})

    assert "missing_table" in str(error.value)
    assert "Secret Hospital" not in str(error.value)

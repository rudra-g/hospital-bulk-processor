"""JSON logs. Values bound with `structlog.contextvars`, such as batch_id, appear on every line."""

import logging
import sys

import structlog


def _drop_uvicorn_copy(_logger: object, _method: str, event: dict) -> dict:
    """Uvicorn adds a second copy of each message, with terminal colours."""
    event.pop("color_message", None)
    return event


def configure_logs(level: str) -> None:
    shared = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            # Gives lines from libraries the same fields as ours.
            foreign_pre_chain=[*shared, structlog.stdlib.ExtraAdder(), _drop_uvicorn_copy],
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.format_exc_info,
                structlog.processors.JSONRenderer(),
            ],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # directory.py already logs every call, with its outcome and time.
    logging.getLogger("httpx").setLevel(logging.WARNING)

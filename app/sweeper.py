"""Frees work that a dead worker was holding, and ends batches that are out of time.

It runs in its own container, so it still works when every worker is dead or busy.
"""

import time

import structlog

from app import batches, cleanup, limits, metrics, pace
from app.config import get_settings
from app.db import DATABASE_DOWN
from app.logs import configure_logs

log = structlog.get_logger(__name__)


def sweep() -> None:
    healthy = True
    for batch_id in batches.unfinished_ids():
        try:
            batches.recover(batch_id)
        except Exception:
            # One batch that we cannot handle must not stop the others from being rescued.
            healthy = False
            log.exception("batch_not_swept", batch_id=str(batch_id))

    limits.forget_old_counts()
    cleanup.limit_rejected()
    unfinished, waiting = batches.count_unfinished()
    metrics.UNFINISHED_BATCHES.set(unfinished)
    metrics.WAITING_ROWS.set(waiting)
    metrics.PACE.set(pace.per_minute())
    if healthy:
        metrics.LAST_SWEEP.set_to_current_time()


def main() -> None:
    settings = get_settings()
    metrics.EXPECTED_WORKERS.set(settings.worker_processes)
    configure_logs(settings.log_level)
    metrics.serve()
    log.info("sweeper_started", interval=settings.sweep_interval_seconds)
    while True:
        try:
            sweep()
        except DATABASE_DOWN as error:
            # Postgres will be back. Keep trying.
            log.warning("sweep_failed", error=type(error).__name__)
        time.sleep(settings.sweep_interval_seconds)


if __name__ == "__main__":
    main()

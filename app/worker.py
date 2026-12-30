"""Does the work. Compose runs several copies, each with several threads: python -m app.worker

Postgres is the queue. A worker with a free thread asks it for the next job, so nothing has to be
sent to a worker, and nothing can get lost on the way.
"""

import signal
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Semaphore

import structlog

from app import jobs, metrics
from app.config import get_settings
from app.db import DATABASE_DOWN, engine
from app.directory import directory
from app.logs import configure_logs

log = structlog.get_logger(__name__)

POLL_SECONDS = 0.5  # how soon new work is noticed


def work_until(stopping: Event, threads: int) -> None:
    """Runs jobs until told to stop, then waits for those that are still running."""
    # Threads are enough, because they spend their time waiting on the network.
    free = Semaphore(threads)
    with ThreadPoolExecutor(threads) as pool:
        while not stopping.is_set():
            # Take only as many jobs as there are free threads, or an idle worker could not have
            # them. Taking them together saves asking, and waiting for our turn, once for each.
            count = _wait_for_threads(free)
            found = [] if stopping.is_set() else _next_jobs(count)
            for job in found:
                pool.submit(_do, job).add_done_callback(lambda _: free.release())
            if unused := count - len(found):
                free.release(unused)
            if not found:
                stopping.wait(POLL_SECONDS)


def _wait_for_threads(free: Semaphore) -> int:
    """Waits until a thread is free, then takes every free one. Returns how many."""
    free.acquire()
    count = 1
    while free.acquire(blocking=False):
        count += 1
    return count


def _next_jobs(most: int) -> list[Callable[[], None]]:
    try:
        return jobs.next_jobs(most)
    except DATABASE_DOWN as error:
        log.warning("no_database", error=type(error).__name__)
        return []


def _do(job: Callable[[], None]) -> None:
    try:
        job()
    except Exception:
        # Its claim runs out, and the sweeper frees the work for another try.
        log.exception("job_failed")


def main() -> None:
    settings = get_settings()
    configure_logs(settings.log_level)
    # Make these before any thread needs them, or threads that start together make one each.
    engine()
    directory()
    stopping = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    metrics.serve()
    log.info("worker_started", threads=settings.calls_per_process)
    work_until(stopping, settings.calls_per_process)
    log.info("worker_stopped")


if __name__ == "__main__":
    main()

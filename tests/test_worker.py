"""The loop that runs jobs. Every other test uses it too."""

import threading
import time
from functools import partial
from unittest.mock import Mock

from app import jobs, worker


def test_stopping_waits_for_running_jobs_and_takes_no_new_ones(monkeypatch):
    stopping, started, done = threading.Event(), [], []

    def job(seconds: float) -> None:
        started.append(seconds)
        time.sleep(seconds)
        stopping.set()
        done.append(seconds)

    # The short job frees its thread after the stop, while the long one is still running.
    short_and_long = [partial(job, 0.1), partial(job, 0.3)]
    monkeypatch.setattr(jobs, "next_jobs", lambda most: short_and_long[:most])

    worker.work_until(stopping, threads=2)

    assert len(started) == len(done) == 2


def test_worker_takes_only_what_it_can_start_now(monkeypatch):
    stopping, release, taken = threading.Event(), threading.Event(), []

    def next_jobs(most):
        taken.extend(range(most))
        return [release.wait] * most

    monkeypatch.setattr(jobs, "next_jobs", next_jobs)
    loop = threading.Thread(target=worker.work_until, args=(stopping, 3))
    loop.start()
    time.sleep(0.1)

    assert len(taken) == 3
    stopping.set()
    release.set()
    loop.join()


def test_failed_job_is_logged(monkeypatch):
    stopping = threading.Event()

    def broken() -> None:
        raise RuntimeError("a bug")

    todo = iter([broken, stopping.set])
    monkeypatch.setattr(jobs, "next_jobs", lambda most: [job for job in [next(todo, None)] if job])
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(worker, "log", Mock())

    worker.work_until(stopping, threads=1)

    assert stopping.is_set()
    worker.log.exception.assert_called_once_with("job_failed")

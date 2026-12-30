"""Numbers for Prometheus. Each service has its own port for them, which is never public.

Prometheus is for speeds and alerts. It estimates, and misses the first event of each kind. So the
dashboard counts what must be exact, such as visitors and failures, in the logs instead.

Never use batch_id as a label. Prometheus keeps one series per value, so it would grow forever.
"""

import os
from functools import partial

from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    start_http_server,
)
from prometheus_client.multiprocess import MultiProcessCollector

from app.db import UNFINISHED, BatchStatus

PORT = 9100  # docker-compose.yml and monitoring/prometheus.yml have it too

_gauge = partial(Gauge, multiprocess_mode="max")

HTTP_SECONDS = Histogram(
    "http_request_seconds",
    "Time to answer a request",
    ["method", "route", "status"],
    buckets=(0.01, 0.05, 0.1, 0.5, 1, 5, 15, 30, 60, 120),
)
DIRECTORY_SECONDS = Histogram(
    "directory_request_seconds",
    "Time taken by a call to the hospital directory",
    ["operation", "outcome"],
    buckets=(0.1, 0.25, 0.5, 1, 2.5, 5, 7.5, 10, 15, 20, 30),
)
BATCHES = Counter("batches_finished_total", "Batches that ended, by result", ["status"])
BATCH_SECONDS = Histogram(
    "batch_seconds",
    "Time from the start of the latest run to its result",
    buckets=(5, 6, 7, 8, 9, 10, 12, 15, 20, 30, 45, 60, 90, 120, 300, 600, 1800, 3600),
)
WAITING_ROWS = _gauge("rows_waiting", "Rows not created yet")
UNFINISHED_BATCHES = _gauge("batches_unfinished", "Batches still in progress")

PACE = _gauge("creates_allowed_per_minute", "Our current pace")
EXPECTED_WORKERS = _gauge("workers_expected", "Copies of the worker")

LAST_SWEEP = _gauge("last_good_sweep_timestamp_seconds", "When the sweeper last worked fully")


def serve() -> None:
    """Call this once per service, in the process that starts the others."""
    # Start every count at 0. Otherwise Prometheus misses the first batch of each kind.
    for status in BatchStatus:
        if status not in (*UNFINISHED, BatchStatus.VALID):
            BATCHES.labels(status)
    registry = REGISTRY
    # Each process counts for itself, in files in this folder. This adds them up.
    if "PROMETHEUS_MULTIPROC_DIR" in os.environ:
        registry = CollectorRegistry()
        MultiProcessCollector(registry)
    start_http_server(PORT, registry=registry)

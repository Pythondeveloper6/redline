"""The Celery app that ``test_celery_live.py`` starts a real pre-fork worker for.

The test process and the worker both import this module. The broker and the SQLite store are
given by environment variables, so the worker writes its job traces to the same file the test
reads.
"""

from __future__ import annotations

import os
import time

from celery import Celery

from redline_core import Settings, record_span
from redline_core.contrib.celery import instrument_celery
from redline_core.jobs import tag
from redline_core.recorder import Recorder
from redline_core.storage import SQLiteStore

_BROKER = os.environ.get("REDLINE_TEST_LIVE_BROKER", "memory://")
app = Celery("redline-live", broker=_BROKER, backend=_BROKER)
app.conf.update(
    worker_prefetch_multiplier=1,
    task_acks_late=False,
    task_default_queue="redline-live",
    broker_connection_retry_on_startup=True,
)

store = SQLiteStore(os.environ.get("REDLINE_TEST_LIVE_STORE", ":memory:"), background=True)
recorder = Recorder(Settings(capture_logs=False, capture_locals=False, sample_rate=1.0), store)
instrument_celery(app, recorder)


@app.task(name="live.add")
def add(x, y, pause_s=0.0):
    """Adds two numbers after an optional pause; records one span and the worker's pid."""
    tag("worker_pid", str(os.getpid()))
    started = time.perf_counter()
    time.sleep(pause_s)
    record_span("custom", "compute", started, time.perf_counter() - started, capture_callsite=False)
    return x + y


@app.task(
    bind=True,
    name="live.flaky",
    autoretry_for=(ValueError,),
    default_retry_delay=0,
    max_retries=2,
)
def flaky(self, marker):
    """Fails on its first attempt and succeeds on the retry."""
    if self.request.retries == 0:
        raise ValueError(f"first attempt of {marker} fails")
    return marker

"""The Celery app that ``test_celery_live.py`` starts a real pre-fork worker for.

The test process and the worker both import this module. The broker and the SQLite store are
given by environment variables, so the worker writes its job traces to the same file the test
reads.
"""

from __future__ import annotations

import os
import time
from contextlib import closing
from pathlib import Path
from sqlite3 import dbapi2 as sqlite

from celery import Celery

from redline_core import Settings, record_span
from redline_core.contrib.celery import instrument_celery
from redline_core.contrib.dbapi import instrument_dbapi
from redline_core.jobs import tag
from redline_core.recorder import Recorder
from redline_core.storage import SQLiteStore

_BROKER = os.environ.get("REDLINE_TEST_LIVE_BROKER", "memory://")
app = Celery("redline-live", broker=_BROKER, backend=_BROKER)
app.conf.update(
    worker_prefetch_multiplier=1,
    task_acks_late=False,
    task_default_queue=os.environ.get("REDLINE_TEST_LIVE_QUEUE", "redline-live"),
    broker_connection_retry_on_startup=True,
)

store = SQLiteStore(os.environ.get("REDLINE_TEST_LIVE_STORE", ":memory:"), background=True)
recorder = Recorder(Settings(capture_logs=False, capture_locals=False, sample_rate=1.0), store)
integration = instrument_celery(app, recorder)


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
    instrument_dbapi(sqlite)
    with closing(sqlite.connect(":memory:")) as connection:
        assert connection.execute("SELECT ?", (1,)).fetchone()[0] == 1
    if self.request.retries == 0:
        raise ValueError(f"first attempt of {marker} fails")
    return marker


@app.task(bind=True, name="live.redeliver", acks_late=True, reject_on_worker_lost=True)
def redeliver(self, marker):
    """Wait in the first child until it is killed; finish on the broker's redelivery."""
    pid = os.getpid()
    if self.request.delivery_info.get("redelivered"):
        return pid
    Path(marker).write_text(str(pid))
    time.sleep(60)
    raise AssertionError("The parent test did not kill the first delivery")

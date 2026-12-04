"""Task queue qualification against a real broker and a real pre-fork worker.

Eager mode (``test_celery.py``) runs tasks in the calling process, so it never serialises the
correlation headers, never forks and never retries on a schedule. These tests start a Celery
worker with two pre-fork processes, publish from a recorded request, and check what lands in
the store: linked job traces, one job per retry attempt, spans from inside a child process, a
store that every child can write to, a warm restart that neither loses nor duplicates jobs, and
a scheduled task with no request as its root job.

The broker comes from ``REDLINE_TEST_LIVE_BROKER`` (CI runs a Redis service and sets it). Without it
a ``redis-server`` on the PATH is started on a free port. With neither, the tests are skipped.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

for dependency in ("celery", "redis"):
    if os.environ.get("REDLINE_TEST_LIVE_BROKER"):
        import_module(dependency)
    else:
        pytest.importorskip(dependency)

TESTS_DIR = Path(__file__).resolve().parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def broker():
    url = os.environ.get("REDLINE_TEST_LIVE_BROKER")
    if url:
        yield url
        return
    server = shutil.which("redis-server")
    if server is None:
        pytest.skip("no REDLINE_TEST_LIVE_BROKER and no redis-server on PATH")
    port = _free_port()
    proc = subprocess.Popen(
        [server, "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"redis://127.0.0.1:{port}/0"
    try:
        import redis

        deadline = time.monotonic() + 10
        while True:
            try:
                redis.Redis.from_url(url).ping()
                break
            except redis.RedisError:
                if time.monotonic() > deadline:
                    pytest.skip("redis-server did not start")
                time.sleep(0.1)
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


class _Live:
    """The app module, its store, and helpers to start workers and read the job traces."""

    def __init__(self, module, store_path: str, start_worker, stop_worker) -> None:
        self.module = module
        self.app = module.app
        self.recorder = module.recorder
        self.store_path = store_path
        self.start_worker = start_worker
        self.stop_worker = stop_worker

    def all_jobs(self) -> list[Any]:
        """Every stored job trace, read in a fresh connection (the workers write to the file)."""
        from redline_core.storage import SQLiteStore

        reader = SQLiteStore(self.store_path, background=False)
        try:
            items = reader.list(limit=500).items
            return [reader.get(i["id"]) for i in items if "job.id" in i["tags"]]
        finally:
            reader.close()

    def jobs_for(self, task_id: str, count: int = 1) -> list[Any]:
        """The job traces of one task id, once ``count`` of them are stored."""

        def found():
            jobs = [j for j in self.all_jobs() if j.tags.get("job.id") == task_id]
            return jobs if len(jobs) >= count else None

        return _wait_for(found)


@pytest.fixture
def live(broker, tmp_path, monkeypatch):
    store_path = str(tmp_path / "live.db")
    queue = "redline-live-" + uuid.uuid4().hex
    monkeypatch.setenv("REDLINE_TEST_LIVE_BROKER", broker)
    monkeypatch.setenv("REDLINE_TEST_LIVE_STORE", store_path)
    monkeypatch.setenv("REDLINE_TEST_LIVE_QUEUE", queue)
    monkeypatch.syspath_prepend(str(TESTS_DIR))
    monkeypatch.delitem(sys.modules, "celery_live_app", raising=False)
    import celery_live_app as app_module

    log = open(tmp_path / "worker.log", "ab")  # the workers' output, kept for a failing run
    workers: list[subprocess.Popen[bytes]] = []

    def start_worker() -> subprocess.Popen[bytes]:
        pythonpath = os.pathsep.join(filter(None, (str(TESTS_DIR), os.environ.get("PYTHONPATH"))))
        env = {**os.environ, "PYTHONPATH": pythonpath}
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "celery",
                "-A",
                "celery_live_app",
                "worker",
                "--pool=prefork",
                "--concurrency=2",
                f"--queues={queue}",
                "--loglevel=INFO",
                "--without-gossip",
                "--without-mingle",
                "--without-heartbeat",
            ],
            cwd=str(TESTS_DIR),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        workers.append(proc)
        return proc

    def stop_worker(proc: subprocess.Popen[bytes]) -> None:
        proc.send_signal(signal.SIGTERM)  # warm shutdown: running tasks finish first
        proc.wait(timeout=60)

    handle = _Live(app_module, store_path, start_worker, stop_worker)
    try:
        yield handle
    finally:
        try:
            for proc in workers:
                if proc.poll() is None:
                    stop_worker(proc)
        finally:
            log.close()
            app_module.integration.uninstall()
            app_module.app.close()
            app_module.store.close()


def _wait_for(fn: Callable[[], Any], timeout: float = 60.0) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the worker's job traces")
        time.sleep(0.2)


def test_request_and_task_are_linked_across_processes(live):
    worker = live.start_worker()
    with live.recorder.recording(method="POST", path="/orders"):
        result = live.module.add.delay(2, 3)
    request = live.recorder.last_trace
    assert result.get(timeout=60) == 5
    (job,) = live.jobs_for(result.id)
    assert job.tags["parent_trace_id"] == request.id
    assert job.method == "TASK" and job.tags["job.name"] == "live.add"
    assert int(job.tags["worker_pid"]) != os.getpid()  # it ran in a child process
    live.stop_worker(worker)


def test_retry_produces_one_job_per_attempt_with_the_attempt_number(live):
    worker = live.start_worker()
    with live.recorder.recording(method="POST", path="/retry"):
        result = live.module.flaky.delay("order-7")
    request = live.recorder.last_trace
    assert result.get(timeout=60) == "order-7"
    jobs = live.jobs_for(result.id, count=2)
    attempts = {j.tags["job.attempt"]: j.tags["job.outcome"] for j in jobs}
    assert attempts == {"0": "retry", "1": "succeeded"}
    first, second = sorted(jobs, key=lambda j: j.tags["job.attempt"])
    assert first.tags["parent_trace_id"] == request.id
    assert second.tags["parent_trace_id"] == first.id
    assert all(len(j.sql_spans()) == 1 for j in jobs)
    live.stop_worker(worker)


def test_spans_inside_a_prefork_child_are_recorded(live):
    worker = live.start_worker()
    result = live.module.add.delay(1, 1, 0.05)
    assert result.get(timeout=60) == 2
    (job,) = live.jobs_for(result.id)
    assert [s.name for s in job.spans] == ["compute"]
    live.stop_worker(worker)


def test_store_is_usable_in_every_child_after_fork(live):
    worker = live.start_worker()
    results = [live.module.add.delay(i, i, 0.4) for i in range(6)]
    for r in results:
        r.get(timeout=60)
    jobs = _wait_for(lambda: _adds(live) if len(_adds(live)) >= 6 else None)
    assert len(jobs) == 6
    pids = {int(j.tags["worker_pid"]) for j in jobs}
    assert os.getpid() not in pids
    assert len(pids) >= 2  # both pre-fork children wrote job traces
    live.stop_worker(worker)


def _adds(live: _Live) -> list[Any]:
    return [j for j in live.all_jobs() if j.tags.get("job.name") == "live.add"]


def test_worker_restart_does_not_lose_or_duplicate_jobs(live):
    first = live.start_worker()
    batch_one = [live.module.add.delay(i, 0) for i in range(3)]
    for r in batch_one:
        r.get(timeout=60)
    live.stop_worker(first)
    second = live.start_worker()
    batch_two = [live.module.add.delay(i, 0) for i in range(3)]
    for r in batch_two:
        r.get(timeout=60)
    ids = [r.id for r in batch_one + batch_two]
    stored = _wait_for(lambda: _stored_ids(live, ids) if len(_stored_ids(live, ids)) >= 6 else None)
    assert sorted(stored) == sorted(ids)  # every job exactly once: none lost, none doubled
    live.stop_worker(second)


def _stored_ids(live: _Live, ids: list[str]) -> list[str]:
    return [j.tags["job.id"] for j in live.all_jobs() if j.tags.get("job.id") in ids]


def test_scheduled_task_without_a_parent_request_is_a_root_job(live):
    worker = live.start_worker()
    result = live.app.send_task("live.add", args=(4, 4))
    assert result.get(timeout=60) == 8
    (job,) = live.jobs_for(result.id)
    assert "parent_trace_id" not in job.tags
    live.stop_worker(worker)


def test_late_acknowledged_task_is_redelivered_after_child_is_killed(live, tmp_path):
    worker = live.start_worker()
    marker = tmp_path / "first-child"
    with live.recorder.recording(method="POST", path="/redelivery"):
        result = live.module.redeliver.delay(str(marker))
    request = live.recorder.last_trace
    child = int(_wait_for(lambda: marker.exists() and marker.read_text()))
    assert child not in (os.getpid(), worker.pid)
    os.kill(child, signal.SIGKILL)
    assert result.get(timeout=60) != child
    live.stop_worker(worker)
    (job,) = live.jobs_for(result.id)
    assert job.tags["parent_trace_id"] == request.id
    assert job.tags["job.outcome"] == "succeeded"

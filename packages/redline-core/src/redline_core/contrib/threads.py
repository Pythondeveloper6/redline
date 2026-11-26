"""Attribute work on threads and pools to the request that started it.

A plain ``threading.Thread`` does not inherit :mod:`contextvars`, and neither does a
``ThreadPoolExecutor`` worker, so SQL, cache and HTTP calls made there are not recorded
against any request. Call :func:`instrument_threads` once at startup. It patches
``concurrent.futures.ThreadPoolExecutor.submit`` (and therefore ``map`` and
``loop.run_in_executor``) and ``threading.Thread.start`` so that, when a request is being
recorded, the work runs in a copy of the current context, exactly as
``contextvars.copy_context().run`` would. Spans recorded there

* belong to the request and keep the span that was open at the call as their parent;
* carry the worker's name in ``span.data["thread"]``.

Work that outlives the request (a fire-and-forget thread that records a query after the
response went out) is not dropped by default. The first span it records becomes a **job
trace** of its own: route ``thread:<name>``, method ``TASK``, tag ``parent_trace_id`` set to
the request's id. The request itself is tagged ``late_thread_work`` with the number of thread
tasks it started that were still running when it ended. Late jobs are kept when their request
was kept, stop ``late_thread_job_max_s`` seconds after the request ended, and are off with
``late_thread_jobs = False``. A job whose thread never returns is never stored.

Threads are only given the context when started *inside* a recorded request; threads started
at import time or by Redline itself (names starting with ``redline``) are left alone. A worker
thread that a pool creates while ``submit`` runs does not keep the submitting request's
context for its lifetime; each submitted task gets its own copy.

Opt-in and process-wide; :func:`uninstrument_threads` restores both methods.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import threading
import time
from typing import Any

from redline_core.recorder import (
    TraceBuilder,
    _thread_label,
    _trace,
    current,
    set_late_span_hook,
)

__all__ = ["instrument_threads", "uninstrument_threads"]

_originals: dict[str, Any] = {}
#: True while a pool's ``submit`` runs, so the worker threads it starts keep a clean context.
_spawning: contextvars.ContextVar[bool] = contextvars.ContextVar("redline_spawning", default=False)
#: Inside a thread task: the late job traces it started, as ``(request builder, job builder)``.
_late_jobs: contextvars.ContextVar[list[tuple[TraceBuilder, TraceBuilder]] | None] = (
    contextvars.ContextVar("redline_late_jobs", default=None)
)


def _recording() -> TraceBuilder | None:
    """The request being recorded in this context (not finished), or ``None``."""
    try:
        return current()
    except Exception:
        return None


def _count_work(builder: TraceBuilder, delta: int) -> None:
    with builder._lock:
        builder.thread_work += delta


def _labelled(fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    _thread_label.set(threading.current_thread().name)
    request = _trace.get()  # the request this work was started by (may be finished)
    jobs: list[tuple[TraceBuilder, TraceBuilder]] = []
    _late_jobs.set(jobs)
    try:
        return fn(*args, **kwargs)
    finally:
        for _, job in jobs:
            try:
                job.recorder.finish_trace(job, status=200)
            except Exception:  # late work must never break the thread that runs it
                pass
        if request is not None:
            _count_work(request, -1)


def _run_in_context(
    ctx: contextvars.Context, fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    return ctx.run(_labelled, fn, args, kwargs)


def _late_job(request: TraceBuilder) -> TraceBuilder | None:
    """The late-span hook: a job trace for work that records after its request has finished.

    Called only for a finished request. Returns the job to record into (started once per thread
    task and switched into the context, so later spans of the task land there) or ``None``.
    """
    jobs = _late_jobs.get()
    if jobs is None:  # not thread work started by a request: nothing to attach to
        return None
    for owner, job in jobs:
        if owner is request:
            return job
    settings = request.recorder.settings
    if not settings.late_thread_jobs or not request.kept:
        return None
    if time.monotonic() - request.finished_at >= settings.late_thread_job_max_s:
        return None
    name = threading.current_thread().name
    job = request.recorder.start_trace(
        method="TASK",
        path=f"thread:{name}",
        route=f"thread:{name}",
        tags={"parent_trace_id": request.id},
    )
    job.rolled = True  # kept because its request was kept, not by its own sample-rate dice
    jobs.append((request, job))
    return job


def instrument_threads() -> bool:
    """Patch ``ThreadPoolExecutor.submit`` and ``Thread.start``. Idempotent; always ``True``."""
    if _originals:
        return True
    submit = concurrent.futures.ThreadPoolExecutor.submit
    start = threading.Thread.start
    _originals.update(submit=submit, start=start)
    set_late_span_hook(_late_job)

    def patched_submit(self: Any, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        request = _recording()
        if request is None:
            return submit(self, fn, *args, **kwargs)
        ctx = contextvars.copy_context()
        token = _spawning.set(True)
        _count_work(request, 1)
        try:
            return submit(self, _run_in_context, ctx, fn, args, kwargs)
        except BaseException:
            _count_work(request, -1)
            raise
        finally:
            _spawning.reset(token)

    def patched_start(self: Any) -> None:
        request = None
        if not _spawning.get() and not self.name.startswith("redline"):
            request = _recording()
        if request is None:
            start(self)
            return
        ctx = contextvars.copy_context()
        run = self.run

        def run_in_context() -> None:
            ctx.run(_labelled, run, (), {})

        self.run = run_in_context  # type: ignore[method-assign]
        _count_work(request, 1)
        try:
            start(self)
        except BaseException:
            _count_work(request, -1)
            raise

    concurrent.futures.ThreadPoolExecutor.submit = patched_submit  # type: ignore[method-assign,assignment]
    threading.Thread.start = patched_start  # type: ignore[method-assign]
    return True


def uninstrument_threads() -> None:
    """Undo :func:`instrument_threads`."""
    if not _originals:
        return
    concurrent.futures.ThreadPoolExecutor.submit = _originals.pop("submit")  # type: ignore[method-assign]
    threading.Thread.start = _originals.pop("start")  # type: ignore[method-assign]
    set_late_span_hook(None)

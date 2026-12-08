"""Django 6.0+ ``django.tasks`` instrumentation.

Connects to ``django.tasks.signals`` (``task_enqueued``, ``task_started``,
``task_finished``) when available (no-op on Django < 6.0):

* Enqueuing a task inside a recorded HTTP request records a ``custom`` span on that
  request and remembers the parent trace id so same-process backends link back to it.
* Running a task records a ``TASK`` trace in the Jobs UI with ``task_id``, ``task_name``,
  ``task_backend`` and (when known) ``parent_trace_id``.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from redline_core.recorder import current, record_span

from .runtime import get_runtime

__all__ = ["install_tasks"]

_installed = False
_lock = threading.Lock()
_parents: dict[str, str] = {}
_active_builders: dict[str, Any] = {}
_MAX_PARENTS = 500


def _task_name(task_result: Any) -> str:
    task = getattr(task_result, "task", None)
    if task is not None:
        mod_path = getattr(task, "module_path", None)
        if isinstance(mod_path, str) and mod_path:
            return mod_path
        func = getattr(task, "func", None)
        if func is not None:
            mod = getattr(func, "__module__", "")
            qual = getattr(func, "__qualname__", None) or getattr(func, "__name__", "")
            if qual:
                return f"{mod}.{qual}" if mod else qual
    return str(getattr(task_result, "name", None) or "django.task")


def _task_id(task_result: Any) -> str:
    return str(getattr(task_result, "id", None) or "")


def _task_backend(task_result: Any) -> str:
    return str(getattr(task_result, "backend", None) or "default")


def _on_task_enqueued(sender: Any, task_result: Any = None, **kwargs: Any) -> None:
    if task_result is None:
        return
    builder = current()
    if builder is None or not builder.active:
        return
    tid = _task_id(task_result)
    name = _task_name(task_result)
    backend = _task_backend(task_result)
    if tid:
        with _lock:
            if len(_parents) >= _MAX_PARENTS:
                _parents.pop(next(iter(_parents)))
            _parents[tid] = builder.id
    record_span(
        name=f"task.enqueue {name}",
        kind="custom",
        start=time.perf_counter(),
        duration=0.0,
        data={"task_id": tid, "task_name": name, "task_backend": backend},
    )


def _on_task_started(sender: Any, task_result: Any = None, **kwargs: Any) -> None:
    if task_result is None:
        return
    tid = _task_id(task_result)
    name = _task_name(task_result)
    backend = _task_backend(task_result)
    parent_id: str | None = None
    if tid:
        with _lock:
            parent_id = _parents.pop(tid, None)
    if current() is not None:
        # Already executing inside an active request (e.g. ImmediateBackend): record as a
        # span rather than clobbering the HTTP request trace.
        record_span(
            name=f"task.run {name}",
            kind="custom",
            start=time.perf_counter(),
            duration=0.0,
            data={"task_id": tid, "task_name": name, "task_backend": backend},
        )
        return
    rt = get_runtime()
    tags: dict[str, str] = {"task_name": name, "task_backend": backend}
    if tid:
        tags["task_id"] = tid
    if parent_id:
        tags["parent_trace_id"] = parent_id
    builder = rt.recorder.start_trace(
        framework="django",
        method="TASK",
        path=f"task:{name}",
        route=name,
        view=name,
        tags=tags,
    )
    if tid:
        with _lock:
            _active_builders[tid] = builder


def _on_task_finished(sender: Any, task_result: Any = None, **kwargs: Any) -> None:
    if task_result is None:
        return
    tid = _task_id(task_result)
    if not tid:
        return
    with _lock:
        builder = _active_builders.pop(tid, None)
    if builder is None:
        return
    status_val = str(getattr(task_result, "status", "") or "").upper()
    errors = getattr(task_result, "errors", None) or []
    failed = "FAIL" in status_val or bool(errors)
    rt = get_runtime()
    rt.recorder.finish_trace(builder, status=500 if failed else 200)


def install_tasks() -> bool:
    """Connect Django 6.0+ ``django.tasks`` signals if present. Returns True if installed."""
    global _installed
    if _installed:
        return True
    try:
        from django.tasks import signals as task_signals
    except Exception:
        return False
    enqueued = getattr(task_signals, "task_enqueued", None)
    started = getattr(task_signals, "task_started", None)
    finished = getattr(task_signals, "task_finished", None)
    if enqueued is None and started is None and finished is None:
        return False
    if enqueued is not None:
        enqueued.connect(_on_task_enqueued, dispatch_uid="redline_django_task_enqueued")
    if started is not None:
        started.connect(_on_task_started, dispatch_uid="redline_django_task_started")
    if finished is not None:
        finished.connect(_on_task_finished, dispatch_uid="redline_django_task_finished")
    _installed = True
    return True

"""Opt-in per-request memory allocation tracking via stdlib :mod:`tracemalloc`.

Off by default (``Settings.capture_memory = False``) so idle or production apps pay zero
overhead. When enabled, a reference-counted :class:`MemoryTracker` starts ``tracemalloc``
while at least one tracked request is in flight, records net and peak traced bytes plus
the top allocation callsite for the request, and stops ``tracemalloc`` again when the last
tracked request finishes (unless the host application already started ``tracemalloc``
itself).

Because ``tracemalloc`` is process-wide, concurrent requests share the traced heap; the
reported numbers reflect allocations made during the request's lifetime and are labelled
accordingly.
"""

from __future__ import annotations

import threading
import tracemalloc
from typing import Any

__all__ = ["MemoryTracker"]

_lock = threading.Lock()
_active_trackers = 0
_owned_by_redline = False


class MemoryTracker:
    """Tracks traced Python heap allocations for one request."""

    __slots__ = ("_before_snap", "_running", "_start_current")

    def __init__(self) -> None:
        self._running = False
        self._start_current = 0
        self._before_snap: tracemalloc.Snapshot | None = None

    def start(self) -> None:
        global _active_trackers, _owned_by_redline
        if self._running:
            return
        with _lock:
            if not tracemalloc.is_tracing():
                tracemalloc.start(1)
                _owned_by_redline = True
            _active_trackers += 1
        self._running = True
        current, _ = tracemalloc.get_traced_memory()
        self._start_current = current
        try:
            self._before_snap = tracemalloc.take_snapshot()
        except Exception:
            self._before_snap = None

    def stop(self) -> dict[str, Any] | None:
        global _active_trackers, _owned_by_redline
        if not self._running:
            return None
        self._running = False
        try:
            current, peak = tracemalloc.get_traced_memory()
            delta_bytes = max(0, current - self._start_current)
            peak_delta_bytes = max(delta_bytes, peak - self._start_current)
            top_alloc: dict[str, Any] | None = None
            if self._before_snap is not None:
                try:
                    after = tracemalloc.take_snapshot()
                    stats = after.compare_to(self._before_snap, "lineno")
                    for stat in stats:
                        if stat.size_diff <= 0 or not stat.traceback:
                            continue
                        frame = stat.traceback[0]
                        if "tracemalloc.py" in frame.filename or "redline_core" in frame.filename:
                            continue
                        top_alloc = {
                            "file": frame.filename,
                            "line": frame.lineno,
                            "size_diff": int(stat.size_diff),
                            "count_diff": int(stat.count_diff),
                        }
                        break
                except Exception:
                    top_alloc = None
            return {
                "delta_bytes": int(delta_bytes),
                "peak_bytes": int(peak_delta_bytes),
                "top_alloc": top_alloc,
            }
        finally:
            self._before_snap = None
            with _lock:
                _active_trackers = max(0, _active_trackers - 1)
                if _active_trackers == 0 and _owned_by_redline:
                    _owned_by_redline = False
                    if tracemalloc.is_tracing():
                        tracemalloc.stop()

    def abort(self) -> None:
        if self._running:
            try:
                self.stop()
            except Exception:
                pass

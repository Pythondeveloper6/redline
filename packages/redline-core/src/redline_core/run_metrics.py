"""Resource metrics beside a load run's latency: which resource ran out?

The knee says when the system stopped keeping up and the bottleneck table says which query
slowed; neither says whether the application CPU, the connection pool, memory or garbage
collection was the limit. While a load run that is registered in the store is in progress, the
application samples itself once a second (:class:`RunMetricsSampler`): process CPU, resident
memory, garbage-collection pauses, threads and the SQLAlchemy pool (size, checked out, time
spent waiting for a connection). Samples go to the store tagged with the run and its current
step (``Store.save_run_metrics``); each worker process samples itself, so a multi-worker
deployment is covered.

Nothing is sampled outside a registered, running run, and nothing here reads user data.
:func:`aggregate` summarises samples per step and :func:`limiting_resource` names the likely
limit ("saturated at step 8: connection pool exhausted, wait time 40x").
"""

from __future__ import annotations

import gc
import importlib
import math
import os
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from typing import Any

__all__ = [
    "RunMetricsSampler",
    "aggregate",
    "limiting_resource",
    "note_pool_wait",
    "request_finished",
    "request_started",
    "sampler_for",
]

INTERVAL_S = 1.0
#: Sampling stops this long after the last request tagged with the run.
IDLE_S = 8.0

# time spent waiting for a pooled connection since the last sample (milliseconds)
_pool_wait_ms = 0.0
_gc_pause_ms = 0.0
_gc_started = 0.0
# requests in progress in this process, and the highest count since the last sample
_inflight = 0
_inflight_peak = 0
_lock = threading.Lock()


def note_pool_wait(ms: float) -> None:
    """Called by the SQLAlchemy integration for every checkout it times."""
    global _pool_wait_ms
    with _lock:
        _pool_wait_ms += ms


def request_started() -> None:
    """A web request began in this process (it holds one server worker until it ends)."""
    global _inflight, _inflight_peak
    with _lock:
        _inflight += 1
        if _inflight > _inflight_peak:
            _inflight_peak = _inflight


def request_finished() -> None:
    global _inflight
    with _lock:
        if _inflight > 0:
            _inflight -= 1


def _take_inflight() -> tuple[int, int]:
    """``(requests in progress now, highest count since the last call)``; resets the peak."""
    global _inflight_peak
    with _lock:
        current, peak = _inflight, _inflight_peak
        _inflight_peak = current
        return current, peak


def _gc_callback(phase: str, info: dict[str, Any]) -> None:
    global _gc_started, _gc_pause_ms
    if phase == "start":
        _gc_started = time.perf_counter()
    elif _gc_started:
        _gc_pause_ms += (time.perf_counter() - _gc_started) * 1000.0
        _gc_started = 0.0


def _rss_mb() -> float | None:
    try:
        import psutil

        return float(psutil.Process().memory_info().rss) / 1_048_576
    except Exception:
        pass
    try:  # Linux
        with open("/proc/self/statm", encoding="ascii") as fh:
            pages = int(fh.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / 1_048_576
    except Exception:
        return None


def _pools() -> list[Any]:
    mod = sys.modules.get("redline_core.contrib.sqlalchemy")
    engines = getattr(mod, "_instrumented", None) if mod is not None else None
    if engines is None:
        return []
    return [e.pool for e in list(engines) if getattr(e, "pool", None) is not None]


def _pool_numbers() -> dict[str, float]:
    size = checked = capacity = 0.0
    found = False
    for pool in _pools():
        try:
            s = float(pool.size())
            c = float(pool.checkedout())
        except Exception:
            continue
        found = True
        size += s
        checked += c
        capacity += s + max(0.0, float(getattr(pool, "_max_overflow", 0) or 0))
    return (
        {"pool_size": size, "pool_checked_out": checked, "pool_capacity": capacity} if found else {}
    )


class RunMetricsSampler:
    """Samples this process while a registered load run is sending it traffic."""

    def __init__(self, store: Any, *, interval: float = INTERVAL_S) -> None:
        self.store = store
        self.interval = interval
        # run_id -> (step, last tagged request, declared server capacity or None)
        self._runs: dict[str, tuple[int, float, int | None]] = {}
        self._known: dict[str, tuple[bool, float]] = {}
        self._clock_offsets: dict[str, tuple[float, float | None]] = {}
        self._recording: dict[tuple[str, int], dict[str, float]] = {}
        self._queue: dict[tuple[str, int], tuple[int, float, float]] = {}
        self._thread: threading.Thread | None = None
        self._pid = os.getpid()
        self._guard = threading.Lock()
        self._last_dropped = self._store_dropped() or 0
        if _gc_callback not in gc.callbacks:
            gc.callbacks.append(_gc_callback)

    # called for every finished request that carried X-Redline-Run
    def note(
        self, run_id: str, step: Any, *, capacity: int | None = None, queue_ms: float | None = None
    ) -> None:
        if not self._valid(run_id):
            return
        try:
            step_no = int(step)
        except (TypeError, ValueError):
            return  # the recording probe (step=probe) and other non-numeric steps
        with self._guard:
            self._runs[run_id] = (step_no, time.monotonic(), capacity)
            if queue_ms is not None:
                key = (run_id, step_no)
                count, total, peak = self._queue.get(key, (0, 0.0, 0.0))
                self._queue[key] = (count + 1, total + queue_ms, max(peak, queue_ms))
            self._ensure_thread()

    def clock_offset(self, run_id: str) -> float | None:
        now = time.monotonic()
        hit = self._clock_offsets.get(run_id)
        if hit is not None and now - hit[0] < 30.0:
            return hit[1]
        run = self.store.get_run(run_id)
        offset = _number(run.config.get("clock_offset_ms")) if run is not None else None
        if offset is not None and not math.isfinite(offset):
            offset = None
        if len(self._clock_offsets) >= 256:
            self._clock_offsets.clear()
        self._clock_offsets[run_id] = (now, offset)
        return offset

    def _valid(self, run_id: str) -> bool:
        now = time.monotonic()
        hit = self._known.get(run_id)
        if hit is not None and now - hit[1] < (30.0 if hit[0] else 10.0):
            return hit[0]
        ok = False
        try:
            known = getattr(self.store, "is_known_run", None)  # a cached read: no reaping
            ok = bool(known(run_id)) if callable(known) else self.store.get_run(run_id) is not None
        except Exception:
            ok = False
        if len(self._known) > 256:  # bounded: random ids cannot grow it, or the query rate
            self._known.clear()
        self._known[run_id] = (ok, now)
        return ok

    def note_recording(self, run_id: str, step: Any, *, kept: bool, ms: float) -> None:
        """Count requests that went through this run step's recording budget."""
        try:
            step_no = int(step)
        except (TypeError, ValueError):
            return
        with self._guard:
            values = self._recording.setdefault(
                (run_id, step_no), {"rec_seen": 0, "rec_kept": 0, "rec_ms": 0}
            )
            values["rec_seen"] += 1
            values["rec_kept"] += int(kept)
            values["rec_ms"] += ms

    def _store_dropped(self) -> int | None:
        value = getattr(self.store, "dropped", None)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def _ensure_thread(self) -> None:
        if os.getpid() != self._pid:  # forked: the thread did not come along
            self._pid = os.getpid()
            self._thread = None
            self._guard = threading.Lock()
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="redline-run-metrics", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        last_wall = time.perf_counter()
        last_cpu = time.process_time()
        while True:
            time.sleep(self.interval)
            now = time.monotonic()
            with self._guard:
                active = {r: v for r, v in self._runs.items() if now - v[1] < IDLE_S}
                self._runs = active
                queue, self._queue = self._queue, {}
                recording, self._recording = self._recording, {}
                if not active:
                    self._thread = None
                    return
            wall = time.perf_counter()
            cpu = time.process_time()
            global _pool_wait_ms, _gc_pause_ms
            with _lock:
                wait, pause = _pool_wait_ms, _gc_pause_ms
                _pool_wait_ms = _gc_pause_ms = 0.0
            inflight, inflight_peak = _take_inflight()
            elapsed = max(wall - last_wall, 1e-6)
            sample: dict[str, float] = {
                "cpu_pct": round((cpu - last_cpu) / elapsed * 100.0, 2),
                "gc_pause_ms": round(pause / elapsed, 3),  # per second
                "pool_wait_ms": round(wait / elapsed, 3),  # per second
                "threads": float(threading.active_count()),
                "inflight": float(inflight),
                "inflight_max": float(inflight_peak),
            }
            rss = _rss_mb()
            if rss is not None:
                sample["rss_mb"] = round(rss, 2)
            sample.update(_pool_numbers())
            drop_delta = 0
            if (dropped := self._store_dropped()) is not None:
                drop_delta = max(0, dropped - self._last_dropped)
                self._last_dropped = dropped
            # The store exposes only a process-wide drop count.
            if drop_delta and len(active) == 1 and len(recording) == 1:
                next(iter(recording.values()))["rec_dropped"] = float(drop_delta)
            last_wall, last_cpu = wall, cpu
            for run_id, (step, _, capacity) in active.items():
                values = dict(sample)
                if capacity is not None:
                    values["server_concurrency"] = float(capacity)
                if (queued := queue.pop((run_id, step), None)) is not None:
                    count, total, peak = queued
                    values.update(queue_ms_avg=total / count, queue_ms_max=peak)
                values.update(recording.pop((run_id, step), {}))
                self._save(run_id, step, values)
            for (run_id, step), (count, total, peak) in queue.items():
                recording.setdefault((run_id, step), {}).update(
                    queue_ms_avg=total / count, queue_ms_max=peak
                )
            for (run_id, step), values in recording.items():
                self._save(run_id, step, values)

    def _save(self, run_id: str, step: int, values: dict[str, float]) -> None:
        try:
            self.store.save_run_metrics(run_id, step, values, pid=os.getpid())
        except Exception:  # a failing store must never reach the application
            pass


_SAMPLERS: dict[int, RunMetricsSampler] = {}


def sampler_for(store: Any) -> RunMetricsSampler | None:
    """The sampler for ``store`` (``None`` for stores that cannot hold run metrics)."""
    if not callable(getattr(store, "save_run_metrics", None)):
        return None
    key = id(store)
    sampler = _SAMPLERS.get(key)
    if sampler is None or sampler.store is not store:
        sampler = _SAMPLERS[key] = RunMetricsSampler(store)
    return sampler


# ── analysis ───────────────────────────────────────────────────────────────────────────

_NAMES = (
    "cpu_pct",
    "rss_mb",
    "gc_pause_ms",
    "threads",
    "pool_size",
    "pool_checked_out",
    "pool_capacity",
    "pool_wait_ms",
    "inflight",
    "inflight_max",
    "server_concurrency",
)
#: Counted per process; the server's busy workers are the sum over its processes each second.
_PER_SERVER = ("inflight", "inflight_max")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _busy_by_second(rows: Sequence[Mapping[str, Any]], name: str) -> list[float]:
    """``name`` summed over the processes sampled in each wall-clock second, in order."""
    per_second: dict[int, float] = defaultdict(float)
    for r in rows:
        value, ts = _number(r.get(name)), _number(r.get("ts"))
        if value is not None and ts is not None:
            per_second[int(ts)] += value
    return [per_second[second] for second in sorted(per_second)]


def aggregate(samples: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Per step: the samples' count, the worker processes seen, and each metric's avg and max.

    ``inflight`` and ``inflight_max`` are summed across processes per second first (a
    server's busy workers are all its processes together). ``inflight_by_second`` keeps the
    per-second ``inflight_max`` sums, which the workers verdict needs.
    """
    by_step: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for s in samples:
        by_step[int(s["step"])].append(s)
    out = []
    for step in sorted(by_step):
        rows = by_step[step]
        metrics: dict[str, dict[str, float]] = {}
        names = {k for r in rows for k in r if k not in ("step", "ts", "pid")}
        for name in sorted(names, key=lambda n: (n not in _NAMES, n)):
            if name.startswith("rec_"):
                continue  # summed into the recording block below
            if name in _PER_SERVER:
                series = _busy_by_second(rows, name)
            else:
                series = [v for r in rows if (v := _number(r.get(name))) is not None]
            if series:
                metrics[name] = {
                    "avg": round(sum(series) / len(series), 3),
                    "max": round(max(series), 3),
                }
        entry: dict[str, Any] = {
            "step": step,
            "samples": len(rows),
            "workers": len({r.get("pid") for r in rows}),
            "metrics": metrics,
            "inflight_by_second": [round(v, 3) for v in _busy_by_second(rows, "inflight_max")],
        }
        blocked = _busy_by_second(rows, "db_blocked_sessions")
        if blocked:
            entry["db_blocked_fraction"] = sum(value > 0 for value in blocked) / len(blocked)
        if any("rec_seen" in r for r in rows):
            entry["recording"] = _recording(rows)
        out.append(entry)
    return out


def _recording(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """What the recorder did during one step, summed over the samples of every process.

    ``seen`` and ``kept`` count the tagged requests that went through the run budget (see
    :meth:`Recorder._note_recording`). ``ratio`` is ``seen / kept``, the factor counts from
    the stored traces are scaled by; it is ``None`` (no sample) when nothing was kept.
    ``ms_per_request`` is the recorder's own time per seen request.
    """

    def total(name: str) -> float:
        return sum(float(r[name]) for r in rows if isinstance(r.get(name), (int, float)))

    seen, kept = int(total("rec_seen")), int(total("rec_kept"))
    ms = total("rec_ms")
    return {
        "seen": seen,
        "kept": kept,
        "dropped": int(total("rec_dropped")),
        "ms_per_request": round(ms / seen, 4) if seen else None,
        "ratio": round(seen / kept, 6) if kept else None,
    }


def merge_recording(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Combine measured recording counters without averaging averages or sampling ratios."""
    if not records:
        return dict.fromkeys(("seen", "kept", "dropped", "ms_per_request", "ratio"))
    return _recording(
        [
            {
                "rec_seen": row["seen"],
                "rec_kept": row["kept"],
                "rec_dropped": row["dropped"],
                "rec_ms": row["seen"] * (row["ms_per_request"] or 0),
            }
            for row in records
        ]
    )


def _avg(step: Mapping[str, Any], name: str) -> float | None:
    m = step["metrics"].get(name)
    return m["avg"] if m else None


def _max(step: Mapping[str, Any], name: str) -> float | None:
    m = step["metrics"].get(name)
    return m["max"] if m else None


def limiting_resource(
    per_step: Sequence[Mapping[str, Any]], step_no: int | None
) -> dict[str, Any] | None:
    """The likely limiting resource at ``step_no`` (``None`` without any samples).

    In priority order: the connection pool (every connection checked out and requests waiting
    for one), the server's workers (requests in progress across all processes at or above the
    declared ``server_concurrency`` for at least half of the step's seconds), queue time, database
    wait, application CPU (a worker near one full core), garbage collection (pauses of 10%
    of the time or more),
    else ``unknown``, which also lists in ``not_measured`` the limits that had no samples.
    Memory growth over the run is reported as a note, never as the limit.
    """
    if not per_step:
        return None
    steps = {s["step"]: s for s in per_step}
    target = steps.get(step_no) if step_no is not None else None
    if target is None:
        target = per_step[-1]
    first = per_step[0]
    note = None
    rss_first, rss_last = _avg(first, "rss_mb"), _avg(per_step[-1], "rss_mb")
    if rss_first and rss_last and rss_last >= 1.3 * rss_first:
        note = f"memory grew from {rss_first:.0f} to {rss_last:.0f} MB over the run"
    wait = _avg(target, "pool_wait_ms")
    capacity = _max(target, "pool_capacity")
    checked = _max(target, "pool_checked_out")
    if (
        wait is not None
        and capacity
        and checked is not None
        and checked >= capacity
        and wait >= 5.0
    ):
        base = max(_avg(first, "pool_wait_ms") or 0.0, 1.0)
        return _verdict(
            "pool", target, note,
            f"connection pool exhausted ({checked:.0f}/{capacity:.0f} checked out), "
            f"wait time {wait / base:.0f}x the first step",
        )  # fmt: skip
    capacity_now = _max(target, "server_concurrency")
    busy = target.get("inflight_by_second") or []
    if capacity_now and busy:
        at_capacity = sum(1 for v in busy if v >= capacity_now)
        if at_capacity * 2 >= len(busy):
            peak = max(busy)
            return _verdict(
                "workers", target, note,
                f"server workers saturated ({peak:.0f} of {capacity_now:.0f} busy at the peak; "
                f"at capacity for {at_capacity} of {len(busy)} seconds)",
            )  # fmt: skip
    queue, queue_base = _avg(target, "queue_ms_avg"), _avg(first, "queue_ms_avg")
    if queue is not None and queue_base is not None and queue >= max(50.0, 5 * queue_base):
        return _verdict(
            "queue", target, note,
            f"queue time rose from {queue_base:.1f} to {queue:.1f} ms",
        )  # fmt: skip
    blocked = target.get("db_blocked_fraction")
    if blocked is not None and blocked >= 0.5:
        return _verdict(
            "database", target, note,
            f"database sessions blocked in {blocked:.0%} of sampled seconds",
        )  # fmt: skip
    db_wait, db_base = _avg(target, "db_wait_ms"), _avg(first, "db_wait_ms")
    if db_wait is not None and db_base is not None and db_wait > 0 and db_wait >= 5 * db_base:
        return _verdict(
            "database", target, note,
            f"database wait rose from {db_base:.1f} to {db_wait:.1f} ms",
        )  # fmt: skip
    cpu = _avg(target, "cpu_pct")
    if cpu is not None and cpu >= 85.0:
        return _verdict("cpu", target, note, f"application CPU saturated ({cpu:.0f}% of a core)")
    gc_ms = _avg(target, "gc_pause_ms")
    if gc_ms is not None and gc_ms >= 100.0:
        return _verdict(
            "gc", target, note, f"garbage collection pauses ({gc_ms:.0f} ms per second)"
        )
    out = _verdict("unknown", target, note, "no sampled resource was exhausted")
    out["not_measured"] = _not_measured(target, first)
    return out


def _not_measured(step: Mapping[str, Any], first: Mapping[str, Any]) -> list[str]:
    """The limits this step could not judge for lack of samples (workers, queue, database)."""
    missing = []
    if not (_max(step, "server_concurrency") and step.get("inflight_by_second")):
        missing.append("workers")
    if any(_avg(s, "queue_ms_avg") is None for s in (first, step)):
        missing.append("queue")
    if step.get("db_blocked_fraction") is None and any(
        _avg(s, "db_wait_ms") is None for s in (first, step)
    ):
        missing.append("database")
    return missing


def _verdict(
    resource: str, step: Mapping[str, Any], note: str | None, detail: str
) -> dict[str, Any]:
    out = {"resource": resource, "step": step["step"], "detail": detail}
    if note:
        out["note"] = note
    return out


def _call_source(
    fn: Callable[[float, float], Any], start: float, end: float, timeout_s: float
) -> Any:
    result: Future[Any] = Future()

    def invoke() -> None:
        try:
            result.set_result(fn(start, end))
        except BaseException as exc:
            result.set_exception(exc)

    # A timed-out callback may keep running, but cannot hold up controller shutdown.
    threading.Thread(target=invoke, name="redline-metric-source", daemon=True).start()
    return result.result(timeout_s)


def run_sources(
    sources: Sequence[str],
    steps: Sequence[Any],
    save: Callable[[int, dict[str, float], float], None],
    *,
    timeout_s: float = 30.0,
) -> list[str]:
    """Call each ``module:function`` metric source once per step with ``(start, end)`` epochs.

    A source returns ``{name: number}`` (a cloud monitor, a metrics server, a host agent).
    ``save(step, values, ts)`` stores them. Returns the names of sources that failed; a failing
    source never fails the run.
    """
    failed: list[str] = []
    for spec in sources:
        try:
            module, _, attr = spec.partition(":")
            fn = getattr(importlib.import_module(module), attr)
        except Exception:
            failed.append(spec)
            continue
        for step in steps:
            try:
                values = _call_source(fn, step.started_at, step.ended_at, timeout_s)
                if isinstance(values, Mapping):
                    save(step.step, {str(k): v for k, v in values.items()}, step.ended_at)
            except Exception:
                failed.append(spec)
                break
    return failed


def sample_live_source(spec, interval, plans, start_epoch, stop, publish):
    """Collect windows within a single step and publish their results to the controller."""
    module, _, attr = spec.partition(":")
    try:
        fn = getattr(importlib.import_module(module), attr)
    except Exception:
        publish(spec, None)
        return

    failures = 0
    for plan in plans:
        start = start_epoch + plan.start_s
        end = start_epoch + plan.end_s
        while start < end and not stop.is_set():
            # Skip elapsed windows when the previous call took longer than its interval.
            start = max(start, time.time())
            if start >= end:
                break
            sampled_at = min(start + interval, end)
            if stop.wait(max(0.0, sampled_at - time.time())):
                return
            try:
                values = _call_source(fn, start, sampled_at, 30.0)
                if not isinstance(values, Mapping):
                    raise TypeError("metric source must return a mapping")
            except Exception:
                failures += 1
                if failures == 3:
                    publish(spec, None)
                    return
            else:
                failures = 0
                if not stop.is_set():
                    publish(spec, (plan.index, dict(values), sampled_at))
            start = sampled_at

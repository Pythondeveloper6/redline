"""Optional per-request flamegraph profiling with `pyinstrument`_.

Install the extra to enable it::

    pip install "redline-core[profile]"

:class:`RequestProfiler` wraps one ``pyinstrument.Profiler`` per request. In async code
it runs with ``async_mode="enabled"``, so a profiler started inside one request's task only
attributes that task's work – concurrent requests on the same event loop each get their
own clean profile, and time spent awaiting shows up as an ``[await]`` frame instead of
someone else's code. The result is exported as `speedscope`_ JSON, which the UI renders as
a flamegraph and which can also be opened at https://www.speedscope.app.

.. _pyinstrument: https://pyinstrument.readthedocs.io
.. _speedscope: https://github.com/jlfwong/speedscope
"""

from __future__ import annotations

import json
from typing import Any

__all__ = [
    "ProfilerUnavailable",
    "RequestProfiler",
    "diff_profiles",
    "is_available",
    "require",
    "summarize_profile",
]

_INSTALL_HINT = (
    "Redline's flamegraph profiler needs pyinstrument. Install it with "
    "`pip install \"redline-core[profile]\"`, or set profile='off'."
)


class ProfilerUnavailable(ImportError):
    """pyinstrument is not installed."""


def is_available() -> bool:
    """Whether pyinstrument can be imported."""
    try:
        import pyinstrument  # noqa: F401
    except ImportError:
        return False
    return True


def require() -> None:
    """Raise :class:`ProfilerUnavailable` with an install hint if pyinstrument is missing."""
    if not is_available():
        raise ProfilerUnavailable(_INSTALL_HINT)


class RequestProfiler:
    """Profiles one request; ``start()`` then ``stop()`` → speedscope dict."""

    def __init__(self, interval: float = 0.001, async_mode: str = "enabled") -> None:
        try:
            from pyinstrument import Profiler
        except ImportError as exc:
            raise ProfilerUnavailable(_INSTALL_HINT) from exc
        self._profiler = Profiler(interval=interval, async_mode=async_mode)
        self._running = False

    def start(self) -> None:
        self._profiler.start()
        self._running = True

    def stop(
        self,
        name: str | None = None,
        *,
        trim: bool = True,
        extra_markers: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Stop and export; ``None`` if it never started or recorded nothing.

        ``name`` titles the profile (e.g. ``"GET /orders/ — shop.views.order_list"``). With
        ``trim`` the leading run of framework-internal frames is collapsed into one
        synthetic ``[framework] N frames`` root (see :func:`collapse_framework_frames`).
        """
        if not self._running:
            return None
        self._running = False
        session = self._profiler.stop()
        if session is None or not getattr(session, "sample_count", 1):
            return None
        doc = to_speedscope(self._profiler)
        if trim:
            collapse_framework_frames(doc, extra_markers=extra_markers)
        if name:
            doc["name"] = name
            for prof in doc.get("profiles", ()):
                prof["name"] = name
        return doc

    def abort(self) -> None:
        """Stop without exporting (used on error paths)."""
        if self._running:
            self._running = False
            try:
                self._profiler.stop()
            except Exception:  # pragma: no cover - defensive
                pass


def to_speedscope(profiler: Any) -> dict[str, Any]:
    """Render a stopped ``pyinstrument.Profiler`` as a speedscope document."""
    from pyinstrument.renderers import SpeedscopeRenderer

    return json.loads(profiler.output(SpeedscopeRenderer()))


#: Path fragments of frames that are plumbing rather than application code.
_FRAMEWORK_MARKERS: tuple[str, ...] = (
    "/django/core/handlers/",
    "/django/utils/deprecation.py",
    "/django/contrib/",
    "/django/middleware/",
    "/django_redline/",
    "/fastapi_redline/",
    "/flask_redline/",
    "/litestar_redline/",
    "/redline_core/",
    "/starlette/",
    "/fastapi/",
    "/anyio/",
    "/asyncio/",
    "/uvicorn/",
    "/asgiref/",
    "/flask/app.py",
    "/werkzeug/",
    "/litestar/",
)


def _is_framework_frame(frame: dict[str, Any], extra_markers: tuple[str, ...] = ()) -> bool:
    file = (frame.get("file") or "").replace("\\", "/")
    markers = _FRAMEWORK_MARKERS + extra_markers if extra_markers else _FRAMEWORK_MARKERS
    return any(marker in file for marker in markers)


def collapse_framework_frames(doc: dict[str, Any], *, extra_markers: tuple[str, ...] = ()) -> int:
    """Collapse the leading framework-internal run of the root stack into one frame.

    Walks down the chain of frames that span the whole profile (Django middleware
    ``__call__``/``inner``/``_get_response``, the Starlette/FastAPI middleware stack, Redline's
    own frames) until the first application frame, and replaces them with a single
    ``[framework] N frames`` root covering the same time, so totals are unchanged.
    Returns the number of frames collapsed (0 leaves ``doc`` untouched).
    """
    frames = doc.get("shared", {}).get("frames", [])
    for prof in doc.get("profiles", ()):
        events = prof.get("events")
        if prof.get("type") != "evented" or not events:
            continue
        k = 0
        while 2 * (k + 1) <= len(events):
            opened, closed = events[k], events[-1 - k]
            if (
                opened["type"] != "O"
                or closed["type"] != "C"
                or opened["frame"] != closed["frame"]
                or not _is_framework_frame(frames[opened["frame"]], extra_markers)
            ):
                break
            k += 1
        if k == 0:
            continue
        frames.append({"name": f"[framework] {k} frame{'s' if k != 1 else ''}"})
        idx = len(frames) - 1
        first, last = events[0], events[-1]
        prof["events"] = [
            {"type": "O", "at": first["at"], "frame": idx},
            *events[k : len(events) - k],
            {"type": "C", "at": last["at"], "frame": idx},
        ]
        return k
    return 0


_UNIT_TO_MS: dict[str, float] = {
    "seconds": 1_000.0,
    "milliseconds": 1.0,
    "microseconds": 0.001,
    "nanoseconds": 1e-6,
}


def _frame_key(frame: dict[str, Any]) -> tuple[str, str, int | None]:
    name = str(frame.get("name") or "<unknown>")
    file = str(frame.get("file") or "")
    line = frame.get("line")
    return (name, file, int(line) if isinstance(line, int) else None)


def summarize_profile(doc: dict[str, Any]) -> dict[str, Any]:
    """Aggregate a speedscope document into per-frame ``self_ms`` and ``total_ms``."""
    frames_raw = doc.get("shared", {}).get("frames") or []
    profiles = doc.get("profiles") or []
    self_ms: dict[tuple[str, str, int | None], float] = {}
    total_ms: dict[tuple[str, str, int | None], float] = {}
    overall_ms = 0.0

    for prof in profiles:
        scale = _UNIT_TO_MS.get(str(prof.get("unit") or "seconds"), 1_000.0)
        start_val = float(prof.get("startValue") or 0.0)
        end_val = float(prof.get("endValue") or 0.0)
        if end_val > start_val:
            overall_ms += (end_val - start_val) * scale

        ptype = prof.get("type")
        if ptype == "evented":
            events = prof.get("events") or []
            # Stack holds (frame_key, open_at, child_time)
            stack: list[list[Any]] = []
            depth: dict[tuple[str, str, int | None], int] = {}
            for ev in events:
                kind = ev.get("type")
                idx = ev.get("frame")
                at = float(ev.get("at") or 0.0)
                if not isinstance(idx, int) or idx < 0 or idx >= len(frames_raw):
                    continue
                key = _frame_key(frames_raw[idx])
                if kind == "O":
                    stack.append([key, at, 0.0])
                    depth[key] = depth.get(key, 0) + 1
                elif kind == "C" and stack:
                    opened_key, opened_at, child_t = stack.pop()
                    elapsed = max(0.0, (at - opened_at) * scale)
                    own = max(0.0, elapsed - child_t)
                    self_ms[opened_key] = self_ms.get(opened_key, 0.0) + own
                    if stack:
                        stack[-1][2] += elapsed
                    cur_depth = depth.get(opened_key, 1) - 1
                    depth[opened_key] = max(0, cur_depth)
                    if cur_depth <= 0:
                        total_ms[opened_key] = total_ms.get(opened_key, 0.0) + elapsed
        elif ptype == "sampled":
            samples = prof.get("samples") or []
            weights = prof.get("weights") or []
            for sample, weight in zip(samples, weights, strict=False):
                w_ms = max(0.0, float(weight) * scale)
                if not sample:
                    continue
                seen: set[tuple[str, str, int | None]] = set()
                for idx in sample:
                    if isinstance(idx, int) and 0 <= idx < len(frames_raw):
                        key = _frame_key(frames_raw[idx])
                        if key not in seen:
                            seen.add(key)
                            total_ms[key] = total_ms.get(key, 0.0) + w_ms
                leaf = sample[-1]
                if isinstance(leaf, int) and 0 <= leaf < len(frames_raw):
                    lkey = _frame_key(frames_raw[leaf])
                    self_ms[lkey] = self_ms.get(lkey, 0.0) + w_ms

    return {
        "total_ms": round(overall_ms, 3),
        "self_ms": self_ms,
        "frame_total_ms": total_ms,
    }


def diff_profiles(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    limit: int = 30,
    min_delta_ms: float = 0.1,
    ignore_frames: tuple[str, ...] = (),
    min_ms: float = 0.0,
) -> dict[str, Any]:
    """Compare two speedscope profiles and return per-function self/total time deltas."""
    b = summarize_profile(before)
    a = summarize_profile(after)
    b_self: dict[tuple[str, str, int | None], float] = b["self_ms"]
    a_self: dict[tuple[str, str, int | None], float] = a["self_ms"]
    b_tot: dict[tuple[str, str, int | None], float] = b["frame_total_ms"]
    a_tot: dict[tuple[str, str, int | None], float] = a["frame_total_ms"]

    all_keys = set(b_self) | set(a_self) | set(b_tot) | set(a_tot)
    rows: list[dict[str, Any]] = []
    for key in all_keys:
        name, file, line = key
        if ignore_frames and any(m in file.replace("\\", "/") or m in name for m in ignore_frames):
            continue
        bs = b_self.get(key, 0.0)
        as_ = a_self.get(key, 0.0)
        if min_ms > 0 and max(bs, as_) < min_ms:
            continue
        bt = b_tot.get(key, 0.0)
        at = a_tot.get(key, 0.0)
        ds = as_ - bs
        dt = at - bt
        in_before = key in b_self or key in b_tot
        in_after = key in a_self or key in a_tot
        if not in_before and in_after:
            status = "added"
        elif in_before and not in_after:
            status = "removed"
        elif ds >= min_delta_ms:
            status = "regressed"
        elif ds <= -min_delta_ms:
            status = "improved"
        else:
            status = "unchanged"
        rows.append(
            {
                "name": name,
                "file": file or None,
                "line": line,
                "before_self_ms": round(bs, 3),
                "after_self_ms": round(as_, 3),
                "delta_self_ms": round(ds, 3),
                "before_total_ms": round(bt, 3),
                "after_total_ms": round(at, 3),
                "delta_total_ms": round(dt, 3),
                "status": status,
            }
        )

    regressed = sorted(
        (r for r in rows if r["delta_self_ms"] >= min_delta_ms),
        key=lambda r: r["delta_self_ms"],
        reverse=True,
    )[:limit]
    improved = sorted(
        (r for r in rows if r["delta_self_ms"] <= -min_delta_ms),
        key=lambda r: r["delta_self_ms"],
    )[:limit]
    top_changes = sorted(rows, key=lambda r: abs(r["delta_self_ms"]), reverse=True)[:limit]

    return {
        "before_total_ms": b["total_ms"],
        "after_total_ms": a["total_ms"],
        "delta_total_ms": round(a["total_ms"] - b["total_ms"], 3),
        "regressed": regressed,
        "improved": improved,
        "frames": top_changes,
    }

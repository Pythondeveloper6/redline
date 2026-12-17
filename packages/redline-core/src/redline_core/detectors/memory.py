"""``high_memory_allocation``: a request allocated more Python memory than the budget.

Fires when opt-in ``capture_memory`` is enabled and the request's traced peak allocation
(``trace.tags["memory_peak_bytes"]``) or net allocation (``trace.tags["memory_delta_bytes"]``)
meets or exceeds ``Settings.high_memory_bytes`` (default 10 MB; ``0`` disables the detector).

Conservative by design: silent when ``capture_memory`` is off, when ``high_memory_bytes``
is ``0``, or when no memory tags were recorded on the trace.
"""

from __future__ import annotations

from ..conf import Settings
from ..model import Callsite, Frame, Issue, IssueKind, Trace
from ._common import issue_id

__all__ = ["detect"]

_KIND: IssueKind = "high_memory_allocation"


def _parse_int(value: str | None) -> int:
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        return 0


def _top_callsite(trace: Trace, settings: Settings) -> Callsite | None:
    raw = trace.tags.get("memory_top_alloc")
    if not raw or ":" not in raw:
        return None
    file_part, _, line_part = raw.rpartition(":")
    try:
        line = int(line_part)
    except ValueError:
        return None
    from ..callsite import CallsiteCapturer

    rel = CallsiteCapturer(settings.project_root).classify(file_part) or file_part
    return Callsite(file=rel, line=line, function="<alloc>", stack=(Frame(rel, line, "<alloc>"),))


def detect(trace: Trace, settings: Settings) -> list[Issue]:
    threshold = settings.high_memory_bytes
    if not threshold:
        return []
    peak_bytes = _parse_int(trace.tags.get("memory_peak_bytes"))
    delta_bytes = _parse_int(trace.tags.get("memory_delta_bytes"))
    observed = max(peak_bytes, delta_bytes)
    if observed < threshold:
        return []
    mb = observed / 1_000_000.0
    limit_mb = threshold / 1_000_000.0
    callsite = _top_callsite(trace, settings)
    where = f" Top allocation site: {callsite.location}." if callsite else ""
    return [
        Issue(
            id=issue_id(_KIND, callsite, trace.route or f"{trace.method} {trace.path}"),
            kind=_KIND,
            severity="critical" if observed >= 3 * threshold else "warning",
            title=f"Request allocated {mb:.1f} MB (threshold {limit_mb:.1f} MB)",
            detail=(
                f"This request allocated {mb:.1f} MB of traced Python heap memory "
                f"(net delta {delta_bytes / 1_000_000.0:.1f} MB, "
                f"peak {peak_bytes / 1_000_000.0:.1f} MB), "
                f"exceeding the {limit_mb:.1f} MB budget.{where} Note: tracemalloc is "
                "process-wide, so concurrent requests can contribute to the measured heap delta."
            ),
            callsite=callsite,
            count=1,
            total_ms=round(trace.duration_ms, 3),
            extra={
                "peak_bytes": peak_bytes,
                "delta_bytes": delta_bytes,
                "threshold": threshold,
                "top_alloc": trace.tags.get("memory_top_alloc"),
            },
        )
    ]

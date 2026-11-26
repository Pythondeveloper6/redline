"""How much of a request's time is covered by a recorded span.

Wrapper spans (``view``, ``middleware``, ``transaction``) enclose most of a request without
saying what the time was spent on, so they do not count as coverage. Every other span does,
including a user ``custom`` span: a named block is attributed time. Overlapping spans, such
as work on several threads, are merged so time is never counted twice.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

__all__ = ["WRAPPER_KINDS", "gaps", "uncovered_ms"]

#: Span kinds that enclose other work instead of being the work.
WRAPPER_KINDS = frozenset({"view", "middleware", "transaction"})

Interval = tuple[float, float]


def _merged(
    spans: Iterable[tuple[Any, ...]], duration_ms: float, main_only: bool = False
) -> list[Interval]:
    """Sorted, non-overlapping ``(start, end)`` intervals inside ``[0, duration_ms]``.

    ``spans`` yields ``(kind, start_ms, duration_ms)`` or, with the thread that ran the span as
    a fourth element, ``(kind, start_ms, duration_ms, thread)``. ``main_only`` leaves out the
    spans that ran on a thread (a non-empty ``thread``), so parallel pool work does not cover
    the request thread's own gaps.
    """
    intervals = []
    for item in spans:
        kind, start, length = item[0], item[1], item[2]
        if kind in WRAPPER_KINDS:
            continue
        if main_only and len(item) > 3 and item[3]:
            continue
        lo, hi = max(0.0, start), min(duration_ms, start + max(0.0, length))
        if hi > lo:
            intervals.append((lo, hi))
    intervals.sort()
    merged: list[Interval] = []
    for lo, hi in intervals:
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def gaps(
    spans: Iterable[tuple[Any, ...]], duration_ms: float, main_only: bool = False
) -> list[Interval]:
    """The intervals of ``[0, duration_ms]`` that no counted span covers.

    With ``main_only`` only the spans that ran on the request's own thread count (see
    :func:`_merged`).
    """
    if duration_ms <= 0:
        return []
    out: list[Interval] = []
    cursor = 0.0
    for lo, hi in _merged(spans, duration_ms, main_only):
        if lo > cursor:
            out.append((cursor, lo))
        cursor = max(cursor, hi)
    if cursor < duration_ms:
        out.append((cursor, duration_ms))
    return out


def uncovered_ms(
    spans: Iterable[tuple[Any, ...]], duration_ms: float, main_only: bool = False
) -> float:
    """Milliseconds of the request not covered by any counted span."""
    return sum(hi - lo for lo, hi in gaps(spans, duration_ms, main_only))

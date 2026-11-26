"""Work on other threads does not cover the main thread's gaps (see ``gaps(main_only=True)``)."""

from __future__ import annotations

import time

from redline_core.conf import Settings
from redline_core.coverage import gaps, uncovered_ms
from redline_core.detectors.unattributed import detect
from redline_core.model import Span, Trace, new_id


def _span(kind, start, duration, thread=None):
    data = {} if thread is None else {"thread": thread}
    return Span(new_id(), None, kind, kind, start, duration, None, data)


def test_parallel_thread_spans_do_not_cover_main_thread_gaps():
    # the request is 500 ms; the main thread is busy 0-100 and 400-500; three pool
    # threads run 100-400 at the same time
    spans = [
        ("custom", 0, 100, None),
        ("custom", 400, 100, None),
        ("sql", 100, 300, "pool-1"),
        ("sql", 100, 300, "pool-2"),
        ("sql", 100, 300, "pool-3"),
    ]
    # counting every thread together, the 300 ms of pool work hides the main thread's gap
    assert gaps(spans, 500) == []
    # only the main thread's spans count: its gap is the 300 ms the pool was busy
    assert gaps(spans, 500, main_only=True) == [(100, 400)]
    assert uncovered_ms(spans, 500, main_only=True) == 300


def test_thread_time_is_reported_separately_by_the_detector():
    spans = [
        _span("custom", 0, 20),
        _span("sql", 20, 250, thread="pool-1"),
        _span("sql", 300, 250, thread="pool-2"),
    ]
    trace = Trace(
        id=new_id(),
        framework="fastapi",
        method="GET",
        path="/reports",
        route="/reports",
        status=200,
        started_at=time.time(),
        duration_ms=600,
        spans=spans,
    )
    (issue,) = detect(trace, Settings(unattributed_time_ms=50, unattributed_time_ratio=0.2))
    assert issue.extra["uncovered_ms"] == 580  # the main thread covers 0-20 only
    assert issue.extra["thread_ms"] == 500  # time covered only by the pool threads

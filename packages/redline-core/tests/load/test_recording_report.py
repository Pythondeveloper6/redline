"""The recording block of a load run: what the CLI prints, and when it warns."""

from __future__ import annotations

import io
from types import SimpleNamespace

from redline_core import cli
from redline_core.histogram import Histogram
from redline_core.load.analysis import StepResult, recording_notes


def step(number: int, mean_ms: float) -> StepResult:
    hist = Histogram()
    hist.record(mean_ms)
    return StepResult(
        step=number,
        target_rps=10,
        started_at=0.0,
        ended_at=10.0,
        duration_s=10.0,
        sent=100,
        ok=100,
        hist=hist,
    )


def resource(number: int, *, seen: int, kept: int, dropped: int, ms: float) -> dict:
    ratio = round(seen / kept, 6) if kept else None
    recording = {
        "seen": seen,
        "kept": kept,
        "dropped": dropped,
        "ms_per_request": ms,
        "ratio": ratio,
    }
    return {"step": number, "samples": 1, "workers": 1, "metrics": {}, "recording": recording}


def test_a_healthy_step_is_one_line_without_warnings():
    lines = recording_notes(
        [resource(1, seen=1000, kept=50, dropped=0, ms=0.2)], [step(1, mean_ms=10.0)]
    )
    assert lines == [
        "recording step 1: kept 50 of 1,000 tagged requests (ratio 20.0), dropped 0, "
        "recorder 0.2 ms per request"
    ]


def test_queue_drops_above_one_percent_are_a_warning():
    lines = recording_notes(
        [resource(1, seen=1000, kept=50, dropped=20, ms=0.2)], [step(1, mean_ms=10.0)]
    )
    assert len(lines) == 2
    assert "warning" in lines[1] and "dropped 2.0%" in lines[1]
    assert "counts are incomplete" in lines[1]


def test_recorder_cost_above_five_percent_of_the_mean_is_a_warning():
    lines = recording_notes(
        [resource(2, seen=1000, kept=50, dropped=0, ms=1.0)], [step(2, mean_ms=10.0)]
    )
    assert "warning" in lines[1] and "10% of the mean request time" in lines[1]


def test_a_step_with_nothing_kept_says_no_sample_not_zero():
    lines = recording_notes([resource(3, seen=40, kept=0, dropped=0, ms=0.1)], [step(3, 10.0)])
    assert lines == ["recording step 3: no sample (no tagged request was kept)"]


def test_no_recording_block_prints_nothing():
    assert recording_notes([{"step": 1, "metrics": {}}], [step(1, 10.0)]) == []
    assert recording_notes(None, []) == []


def test_the_final_report_prints_the_recording_lines():
    result = SimpleNamespace(
        run_id="r1",
        status="done",
        message="",
        steps=[step(1, mean_ms=10.0)],
        summary={
            "sent": 100,
            "ok": 100,
            "errors": 0,
            "dropped": 0,
            "p50_ms": 10.0,
            "p95_ms": 12.0,
            "p99_ms": 13.0,
            "resources": [resource(1, seen=1000, kept=50, dropped=0, ms=0.2)],
            "knee_step": None,
            "max_ok_rps": None,
            "verdict": "unknown",
            "verdict_detail": None,
        },
    )
    out = io.StringIO()
    cli._print_final(cli._Printer(out, quiet=False), result)
    assert "recording step 1: kept 50 of 1,000 tagged requests" in out.getvalue()

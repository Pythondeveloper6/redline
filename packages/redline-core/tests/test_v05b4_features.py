"""Tests for v0.5.0b4 features: differential flamegraphs, watch mode, memory tracking, HypoPG."""

from __future__ import annotations

import io
import json
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from redline_core import Recorder, Settings, cli
from redline_core.agent.tools import call_tool
from redline_core.api import RedlineAPI
from redline_core.detectors import memory as memory_detector
from redline_core.finding_explain import explain_issue
from redline_core.hypopg import (
    is_hypopg_available,
    validate_create_index_ddl,
    verify_hypothetical_index,
)
from redline_core.memory import MemoryTracker
from redline_core.model import Issue, Trace
from redline_core.profiler import diff_profiles, summarize_profile
from redline_core.storage.sqlite import SQLiteStore
from redline_core.watch import format_trace_line, matches_watch_filter, watch_store


def _make_profile(
    frames: list[dict[str, Any]], events: list[dict[str, Any]], end: float
) -> dict[str, Any]:
    return {
        "$schema": "https://www.speedscope.app/file-format-schema.json",
        "shared": {"frames": frames},
        "profiles": [
            {
                "type": "evented",
                "name": "GET /orders/",
                "unit": "seconds",
                "startValue": 0.0,
                "endValue": end,
                "events": events,
            }
        ],
    }


# ── Differential flamegraphs ─────────────────────────────────────────────────────────────


def test_diff_profiles_identifies_regressed_improved_added_removed() -> None:
    before = _make_profile(
        frames=[
            {"name": "view", "file": "app/views.py", "line": 10},
            {"name": "serialize", "file": "app/ser.py", "line": 20},
            {"name": "old_helper", "file": "app/old.py", "line": 5},
        ],
        events=[
            {"type": "O", "at": 0.0, "frame": 0},
            {"type": "O", "at": 0.01, "frame": 1},
            {"type": "C", "at": 0.06, "frame": 1},  # serialize: 50 ms
            {"type": "O", "at": 0.06, "frame": 2},
            {"type": "C", "at": 0.09, "frame": 2},  # old_helper: 30 ms
            {"type": "C", "at": 0.10, "frame": 0},  # view self: 20 ms
        ],
        end=0.10,
    )
    after = _make_profile(
        frames=[
            {"name": "view", "file": "app/views.py", "line": 10},
            {"name": "serialize", "file": "app/ser.py", "line": 20},
            {"name": "new_cache_miss", "file": "app/cache.py", "line": 12},
        ],
        events=[
            {"type": "O", "at": 0.0, "frame": 0},
            {"type": "O", "at": 0.01, "frame": 1},
            {"type": "C", "at": 0.03, "frame": 1},  # serialize: 20 ms (-30 ms)
            {"type": "O", "at": 0.03, "frame": 2},
            {"type": "C", "at": 0.13, "frame": 2},  # new_cache_miss: 100 ms (+100 ms)
            {"type": "C", "at": 0.15, "frame": 0},  # view self: 30 ms (+10 ms)
        ],
        end=0.15,
    )

    diff = diff_profiles(before, after)
    assert diff["before_total_ms"] == 100.0
    assert diff["after_total_ms"] == 150.0
    assert diff["delta_total_ms"] == 50.0

    by_name = {f["name"]: f for f in diff["frames"]}
    assert by_name["new_cache_miss"]["status"] == "added"
    assert by_name["new_cache_miss"]["delta_self_ms"] == 100.0
    assert by_name["old_helper"]["status"] == "removed"
    assert by_name["old_helper"]["delta_self_ms"] == -30.0
    assert by_name["serialize"]["status"] == "improved"
    assert by_name["serialize"]["delta_self_ms"] == -30.0
    assert by_name["view"]["status"] == "regressed"
    assert by_name["view"]["delta_self_ms"] == 10.0


def test_summarize_profile_handles_sampled_profiles() -> None:
    doc = {
        "shared": {"frames": [{"name": "root"}, {"name": "leaf"}]},
        "profiles": [
            {
                "type": "sampled",
                "unit": "milliseconds",
                "startValue": 0,
                "endValue": 25,
                "samples": [[0, 1], [0, 1]],
                "weights": [10, 15],
            }
        ],
    }
    summary = summarize_profile(doc)
    assert summary["total_ms"] == 25.0
    assert summary["self_ms"][("leaf", "", None)] == 25.0
    assert summary["frame_total_ms"][("root", "", None)] == 25.0


def test_api_profile_diff_and_mcp_tool(tmp_path: Path) -> None:
    store = SQLiteStore(str(tmp_path / "redline.db"), background=False)
    try:
        p1 = _make_profile(
            [{"name": "work", "file": "app.py", "line": 1}],
            [{"type": "O", "at": 0.0, "frame": 0}, {"type": "C", "at": 0.02, "frame": 0}],
            0.02,
        )
        p2 = _make_profile(
            [{"name": "work", "file": "app.py", "line": 1}],
            [{"type": "O", "at": 0.0, "frame": 0}, {"type": "C", "at": 0.08, "frame": 0}],
            0.08,
        )
        t1 = Trace("trace-a", "fastapi", "GET", "/items", status=200, duration_ms=20.0, profile=p1)
        t2 = Trace("trace-b", "fastapi", "GET", "/items", status=200, duration_ms=80.0, profile=p2)
        store.save(t1)
        store.save(t2)

        api = RedlineAPI(store, Settings())
        status, data = api.dispatch("GET", "api/profiles/diff", {"a": "trace-a", "b": "trace-b"})
        assert status == 200
        assert data["delta_total_ms"] == 60.0
        assert data["regressed"][0]["name"] == "work"

        # compare also includes profile_diff automatically when both traces have profiles
        c_status, c_data = api.dispatch("GET", "api/compare", {"a": "trace-a", "b": "trace-b"})
        assert c_status == 200
        assert c_data["profile_diff"]["delta_total_ms"] == 60.0

        # MCP tool works end-to-end
        mcp_res = call_tool("diff_profiles", {"a": "trace-a", "b": "trace-b"}, store=store)
        assert "error" not in mcp_res
        assert mcp_res["delta_total_ms"] == 60.0
    finally:
        store.close()


# ── Terminal watch mode ──────────────────────────────────────────────────────────────────


def test_watch_store_filters_and_cli_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = str(tmp_path / "redline.db")
    store = SQLiteStore(db_path, background=False)
    try:
        fast = Trace(
            "t-fast", "fastapi", "GET", "/health", route="/health", status=200, duration_ms=2.0
        )
        slow = Trace(
            "t-slow",
            "fastapi",
            "GET",
            "/orders",
            route="/orders",
            status=200,
            duration_ms=245.5,
            query_count=18,
            query_ms=190.2,
            issues=[Issue("i1", "n_plus_one", "warning", "N+1 on items", "detail")],
        )
        store.save(fast)
        store.save(slow)

        assert matches_watch_filter(slow.summary(), slow_ms=100, only_issues=True, route="/orders")
        assert not matches_watch_filter(fast.summary(), slow_ms=100)
        assert "[n_plus_one]" in format_trace_line(slow.summary())

        out = io.StringIO()
        emitted = watch_store(store, out, only_issues=True, once=True)
        assert emitted == 1
        assert "/orders" in out.getvalue()
        assert "/health" not in out.getvalue()
    finally:
        store.close()

    code = cli.main(["watch", "--store", db_path, "--only-issues", "--json", "--once"])
    assert code == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["id"] == "t-slow"


# ── Opt-in per-request memory tracking ───────────────────────────────────────────────────


def test_memory_tracker_and_high_memory_detector(tmp_path: Path) -> None:
    assert not tracemalloc.is_tracing()
    store = SQLiteStore(str(tmp_path / "redline.db"), background=False)
    settings = Settings(capture_memory=True, high_memory_bytes=200_000, sample_rate=1.0)
    recorder = Recorder(settings, store)
    try:
        builder = recorder.start_trace(framework="fastapi", method="GET", path="/export")
        big_blob = [bytearray(4096) for _ in range(120)]  # ~490 KB allocated
        trace = recorder.finish_trace(builder, status=200)
        del big_blob
        assert not tracemalloc.is_tracing()  # stopped cleanly after last request
        assert int(trace.tags["memory_peak_bytes"]) >= 200_000
        kinds = [i.kind for i in trace.issues]
        assert "high_memory_allocation" in kinds
        issue = next(i for i in trace.issues if i.kind == "high_memory_allocation")
        explained = explain_issue(issue.kind, issue.extra, issue.count)
        assert explained["rule"]
    finally:
        store.close()


def test_high_memory_detector_false_positive_safety() -> None:
    # Disabled when threshold is 0 or when memory tags are absent / below threshold
    t_small = Trace(
        "t1",
        "fastapi",
        "GET",
        "/ok",
        status=200,
        duration_ms=5.0,
        tags={"memory_peak_bytes": "50000", "memory_delta_bytes": "10000"},
    )
    assert memory_detector.detect(t_small, Settings(high_memory_bytes=10_000_000)) == []

    t_big = Trace(
        "t2",
        "fastapi",
        "GET",
        "/big",
        status=200,
        duration_ms=5.0,
        tags={"memory_peak_bytes": "20000000"},
    )
    assert memory_detector.detect(t_big, Settings(high_memory_bytes=0)) == []
    assert len(memory_detector.detect(t_big, Settings(high_memory_bytes=10_000_000))) == 1


def test_memory_tracker_respects_user_started_tracemalloc() -> None:
    tracemalloc.start(1)
    try:
        tracker = MemoryTracker()
        tracker.start()
        _ = [0] * 1000
        res = tracker.stop()
        assert res is not None
        assert tracemalloc.is_tracing()  # must NOT stop user's tracemalloc
    finally:
        tracemalloc.stop()


# ── HypoPG what-if index verification ────────────────────────────────────────────────────


class _FakePGCursor:
    def __init__(self, conn: _FakePGConn) -> None:
        self.conn = conn
        self._rows: list[Any] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.executed.append((sql, params))
        if "pg_extension" in sql:
            self._rows = [(1,)] if self.conn.has_hypopg else []
        elif "hypopg_create_index" in sql:
            self.conn.hypo_active = True
            self._rows = [(12345, "<12345>btree_orders_user_id")]
        elif "hypopg_reset" in sql:
            self.conn.hypo_active = False
            self.conn.reset_called = True
            self._rows = []
        elif sql.startswith("EXPLAIN (FORMAT JSON)"):
            if self.conn.fail_second_explain and self.conn.hypo_active:
                raise RuntimeError("planner error")
            if self.conn.hypo_active:
                plan = [
                    {
                        "Plan": {
                            "Node Type": "Index Scan",
                            "Index Name": "<12345>btree_orders_user_id",
                            "Total Cost": 12.5,
                        }
                    }
                ]
            else:
                plan = [{"Plan": {"Node Type": "Seq Scan", "Total Cost": 500.0}}]
            self._rows = [(json.dumps(plan),)]

    def fetchall(self) -> list[Any]:
        return self._rows

    def close(self) -> None:
        pass


class _FakePGConn:
    def __init__(self, *, has_hypopg: bool = True, fail_second_explain: bool = False) -> None:
        self.has_hypopg = has_hypopg
        self.fail_second_explain = fail_second_explain
        self.hypo_active = False
        self.reset_called = False
        self.executed: list[tuple[str, Any]] = []

    def cursor(self) -> _FakePGCursor:
        return _FakePGCursor(self)


def test_hypopg_validates_ddl_and_measures_cost_drop() -> None:
    assert (
        validate_create_index_ddl(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_uid ON orders (user_id);"
        )
        == "CREATE INDEX idx_orders_uid ON orders (user_id)"
    )
    with pytest.raises(ValueError):
        validate_create_index_ddl("DROP TABLE orders")
    with pytest.raises(ValueError):
        validate_create_index_ddl("CREATE INDEX a ON t(x); DROP TABLE t")

    conn = _FakePGConn(has_hypopg=True)
    assert is_hypopg_available(conn) is True
    res = verify_hypothetical_index(
        conn,
        "SELECT * FROM orders WHERE user_id = 42",
        "CREATE INDEX idx_orders_user_id ON orders (user_id)",
    )
    assert res.supported is True
    assert res.index_used is True
    assert res.before_cost == 500.0
    assert res.after_cost == 12.5
    assert res.cost_reduction_pct == 97.5
    assert res.before_nodes == ["Seq Scan"]
    assert res.after_nodes == ["Index Scan"]
    assert conn.reset_called is True


def test_hypopg_handles_missing_extension_non_select_and_always_resets() -> None:
    no_ext = _FakePGConn(has_hypopg=False)
    res = verify_hypothetical_index(
        no_ext, "SELECT * FROM orders", "CREATE INDEX idx_x ON orders (id)"
    )
    assert res.supported is False
    assert "hypopg" in (res.reason or "")

    bad_sql = verify_hypothetical_index(
        _FakePGConn(), "DELETE FROM orders", "CREATE INDEX idx_x ON orders (id)"
    )
    assert bad_sql.supported is False

    failing = _FakePGConn(has_hypopg=True, fail_second_explain=True)
    with pytest.raises(RuntimeError):
        verify_hypothetical_index(
            failing, "SELECT * FROM orders", "CREATE INDEX idx_x ON orders (id)"
        )
    assert failing.reset_called is True


# ── Profiler frame filtering, self-overhead & HTMX/Turbo badge ────────────────────────────


def test_profiler_custom_ignore_frames_and_min_ms() -> None:
    from redline_core.profiler import collapse_framework_frames

    doc = _make_profile(
        frames=[
            {"name": "wrap", "file": "/site-packages/my_internal_mw/mw.py", "line": 10},
            {"name": "handler", "file": "app/views.py", "line": 20},
        ],
        events=[
            {"type": "O", "at": 0.0, "frame": 0},
            {"type": "O", "at": 0.01, "frame": 1},
            {"type": "C", "at": 0.05, "frame": 1},
            {"type": "C", "at": 0.06, "frame": 0},
        ],
        end=0.06,
    )
    assert collapse_framework_frames(doc) == 0
    assert collapse_framework_frames(doc, extra_markers=("/my_internal_mw/",)) == 1

    before = _make_profile(
        [
            {"name": "tiny", "file": "app/a.py", "line": 1},
            {"name": "big", "file": "app/b.py", "line": 2},
        ],
        [
            {"type": "O", "at": 0.0, "frame": 0},
            {"type": "C", "at": 0.001, "frame": 0},
            {"type": "O", "at": 0.001, "frame": 1},
            {"type": "C", "at": 0.051, "frame": 1},
        ],
        0.051,
    )
    after = _make_profile(
        [
            {"name": "tiny", "file": "app/a.py", "line": 1},
            {"name": "big", "file": "app/b.py", "line": 2},
        ],
        [
            {"type": "O", "at": 0.0, "frame": 0},
            {"type": "C", "at": 0.002, "frame": 0},
            {"type": "O", "at": 0.002, "frame": 1},
            {"type": "C", "at": 0.092, "frame": 1},
        ],
        0.092,
    )
    filtered = diff_profiles(before, after, ignore_frames=("app/b.py",))
    assert [f["name"] for f in filtered["frames"]] == ["tiny"]

    thresholded = diff_profiles(before, after, min_ms=5.0)
    assert [f["name"] for f in thresholded["frames"]] == ["big"]


def test_trace_records_redline_overhead_ms(tmp_path: Path) -> None:
    store = SQLiteStore(str(tmp_path / "redline.db"), background=False)
    try:
        recorder = Recorder(Settings(sample_rate=1.0), store)
        builder = recorder.start_trace(framework="fastapi", method="GET", path="/ping")
        trace = recorder.finish_trace(builder, status=200)
        assert "redline_overhead_ms" in trace.tags
        assert float(trace.tags["redline_overhead_ms"]) >= 0.0
    finally:
        store.close()


def test_badge_js_supports_htmx_turbo_and_raf() -> None:
    from redline_core import ui

    badge_path = Path(ui.__file__).parent / "static" / "badge.js"
    source = badge_path.read_text(encoding="utf-8")
    assert "htmx:afterOnLoad" in source
    assert "turbo:before-fetch-response" in source
    assert "requestAnimationFrame" in source

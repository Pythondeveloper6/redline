"""Tests for v0.5.0b4 reliability & onboarding: circuit breaker, max_disk_mb, init --mcp, run."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from redline_core import Recorder, Settings, cli
from redline_core.model import Trace
from redline_core.runner import build_env
from redline_core.storage.sqlite import SQLiteStore


def test_circuit_breaker_trips_and_recovers_after_cooldown(tmp_path: Path) -> None:
    store = SQLiteStore(str(tmp_path / "redline.db"), background=False)
    try:
        settings = Settings(
            sample_rate=1.0,
            overhead_budget_ms=0.0001,  # tiny budget so every recording trips it
            circuit_breaker_threshold=2,
            circuit_breaker_cooldown_s=0.05,
        )
        recorder = Recorder(settings, store)
        assert recorder.should_record("/orders") is True

        b1 = recorder.start_trace(framework="fastapi", method="GET", path="/orders")
        recorder.finish_trace(b1, status=200)
        assert recorder.circuit_breaker_state()["open"] is False
        assert recorder.circuit_breaker_state()["consecutive_failures"] == 1

        b2 = recorder.start_trace(framework="fastapi", method="GET", path="/orders")
        recorder.finish_trace(b2, status=200)
        state = recorder.circuit_breaker_state()
        assert state["open"] is True
        assert state["trips"] == 1
        assert recorder.should_record("/orders") is False
        assert recorder.operational_health()["status"] == "degraded"

        time.sleep(0.06)
        assert recorder.should_record("/orders") is True
        assert recorder.circuit_breaker_state()["open"] is False
    finally:
        store.close()


def test_sqlite_store_max_disk_quota_drops_writes_when_over_limit(tmp_path: Path) -> None:
    db = tmp_path / "redline.db"
    store = SQLiteStore(str(db), background=False)
    try:
        store.save(Trace("t1", "fastapi", "GET", "/a", status=200, duration_ms=1.0))
        assert store.disk_usage_bytes() > 0

        # Enforce a 1-byte ceiling so even after prune() the file is still over quota.
        store.max_disk_bytes = 1
        store.save(Trace("t2", "fastapi", "GET", "/b", status=200, duration_ms=1.0))
        assert store.disk_quota_drops == 1
        assert store.dropped == 1
        assert store.get("t2") is None
    finally:
        store.close()


def test_redline_init_mcp_writes_and_merges_mcp_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    existing = tmp_path / ".mcp.json"
    existing.write_text(
        json.dumps({"mcpServers": {"other": {"command": "other-mcp", "args": []}}}),
        encoding="utf-8",
    )

    code = cli.main(["init", "--dir", str(tmp_path), "--mcp"])
    assert code == 0
    _ = capsys.readouterr()

    doc = json.loads(existing.read_text(encoding="utf-8"))
    assert "other" in doc["mcpServers"]
    assert doc["mcpServers"]["redline"]["command"] == "redline"
    assert doc["mcpServers"]["redline"]["args"] == ["mcp", "--store", ".redline/redline.db"]

    # Second run without --force leaves existing redline entry unchanged.
    code2 = cli.main(["init", "--dir", str(tmp_path), "--mcp"])
    assert code2 == 0
    assert "already configures redline" in capsys.readouterr().out


def test_redline_run_env_and_subprocess_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = build_env(tmp_path, base_env={"PYTHONPATH": "/existing/path"}, store="custom.db")
    assert env["PYTHONPATH"].startswith(str(tmp_path))
    assert "/existing/path" in env["PYTHONPATH"]
    assert env["REDLINE_AUTORUN"] == "1"
    assert env["REDLINE_STORAGE_PATH"] == "custom.db"

    monkeypatch.setattr("redline_core.environment.refuse_in_production", lambda *a, **kw: False)
    code = cli.main(
        [
            "run",
            "--store",
            str(tmp_path / "run.db"),
            "--",
            sys.executable,
            "-c",
            "import os; assert os.environ['REDLINE_AUTORUN'] == '1'",
        ]
    )
    assert code == 0
    assert "auto-attaching" in capsys.readouterr().out

    # Refuses to run when environment looks like production.
    monkeypatch.setattr("redline_core.environment.refuse_in_production", lambda *a, **kw: True)
    code_prod = cli.main(["run", "--", sys.executable, "-c", "pass"])
    assert code_prod == 2
    assert "production" in capsys.readouterr().err

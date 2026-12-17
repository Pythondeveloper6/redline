"""Regression tests for v0.5.0b4 bug fixes (redaction, PostgresStore, MCP)."""

from __future__ import annotations

import io
import json
import weakref
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from redline_core import Settings
from redline_core.agent import mcp
from redline_core.redact import MASK, BodyCapture, Redactor, json_safe
from redline_core.storage.postgres import PostgresStore, mask_url
from redline_core.storage.sqlite import SQLiteStore


class _FakeRecorder:
    def __init__(self, settings: Settings | None = None) -> None:
        self.redactor = Redactor(settings or Settings())


def test_body_capture_redacts_unclosed_truncated_json_secret_with_spaces() -> None:
    payload = b'{"authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.super_secret_token_value", "ok": 1}'
    cap = BodyCapture(limit=48)
    cap.add(payload)
    out = cap.value(_FakeRecorder(), "application/json; charset=utf-8").decode("utf-8")
    assert "eyJhbGci" not in out
    assert "Bearer" not in out
    assert MASK in out


def test_body_capture_preserves_non_secret_truncated_json_fields() -> None:
    payload = b'{"username": "alice", "password": "my multi phrase secret value"}'
    cap = BodyCapture(limit=48)
    cap.add(payload)
    out = cap.value(_FakeRecorder(), "application/json").decode("utf-8")
    assert '"alice"' in out
    assert "multi" not in out
    assert "phrase" not in out
    assert MASK in out


def test_json_safe_handles_memoryview_and_bytearray_without_copying() -> None:
    mv = memoryview(b"abcdef")
    ba = bytearray(b"12345")
    assert json_safe(mv) == "<6 bytes>"
    assert json_safe(ba) == "<5 bytes>"


def test_redactor_has_no_lru_cache_reference_cycle() -> None:
    redactor = Redactor(Settings())
    assert redactor.is_secret_key("password") is True
    assert redactor._sql_mask("SELECT * FROM users WHERE password = %s") == (True,)
    ref = weakref.ref(redactor)
    del redactor
    # Refcount alone (without gc.collect) should free Redactor when there is no cycle.
    assert ref() is None


def test_redactor_precompiled_secret_tables() -> None:
    redactor = Redactor(Settings(redact_tables=("custom_secrets",)))
    assert redactor._is_secret_table("public.custom_secrets") is True
    assert redactor._is_secret_table("public.orders") is False


def test_mask_url_without_path_slash_masks_query_secrets() -> None:
    url = "postgresql://alice:s3cr3t@db.example:5432?password=topsecret&sslmode=require"
    masked = mask_url(url)
    assert "s3cr3t" not in masked
    assert "topsecret" not in masked
    assert "sslmode=require" in masked


def test_postgres_open_preserves_schema_search_path_with_custom_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakePsycopg:
        class Error(Exception):
            pass

        @staticmethod
        def connect(url: str, **kwargs: Any) -> Any:
            captured["url"] = url
            captured["kwargs"] = kwargs
            return object()

    monkeypatch.setattr("redline_core.storage.postgres._import_psycopg", lambda: _FakePsycopg)
    store = PostgresStore.__new__(PostgresStore)
    store.url = "postgresql://user:pw@localhost:5432/redline"
    store.schema = "redline_app"
    store._connect_kwargs = {"options": "-c statement_timeout=5000"}
    store._open()
    assert captured["kwargs"]["options"] == "-c search_path=redline_app -c statement_timeout=5000"


def test_mcp_negotiates_protocol_version_and_handles_non_json_native_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = str(tmp_path / "redline.db")
    store = SQLiteStore(db_path, background=False)
    store.close()

    monkeypatch.setattr(
        mcp,
        "call_tool",
        lambda name, args, **kw: {"amount": Decimal("12.50"), "path": Path("/tmp/demo")},
    )
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_issues"}},
    ]
    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()
    mcp.serve(db_path, stdin, stdout)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert replies[0]["result"]["protocolVersion"] == "2025-03-26"
    payload = json.loads(replies[1]["result"]["content"][0]["text"])
    assert payload["amount"] == "12.50"
    assert payload["path"] == "/tmp/demo"


def test_mcp_catches_unexpected_internal_errors_without_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = str(tmp_path / "redline.db")
    store = SQLiteStore(db_path, background=False)
    store.close()

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp, "_handle", _boom)
    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"})
        + "\n"
    )
    stdout = io.StringIO()
    mcp.serve(db_path, stdin, stdout)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(replies) == 2
    assert replies[0]["id"] == 7
    assert replies[0]["error"]["code"] == -32603
    assert "boom" in replies[0]["error"]["message"]


def test_mcp_command_accepts_store_url_and_missing_store_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: dict[str, Any] = {}
    monkeypatch.setattr(mcp, "serve", lambda store_ref, *a, **kw: called.update(ref=store_ref))
    monkeypatch.delenv("REDLINE_STORAGE_URL", raising=False)

    class _Args:
        store = None
        store_url = "postgresql://user:pw@localhost:5432/redline"
        audit = None
        allow_load = False
        load_target = None
        allow_delete_runs = False

    out, err = io.StringIO(), io.StringIO()
    assert mcp.command(_Args(), out, err) == 0
    assert called["ref"] == "postgresql://user:pw@localhost:5432/redline"

    _Args.store_url = None
    assert mcp.command(_Args(), out, err) == 2
    assert "--store" in err.getvalue()


def test_postgres_reap_dead_runs_uses_greatest_created_at_and_step_time() -> None:
    executed: list[tuple[str, Any]] = []

    class _FakeConn:
        def execute(self, sql: str, params: Any = ()) -> None:
            executed.append((sql, params))

    import threading

    store = PostgresStore.__new__(PostgresStore)
    store._lock = threading.RLock()
    store._conn = _FakeConn()
    store._reap_dead_runs(stale_after_s=120.0)

    update_sql, update_params = next((s, p) for s, p in executed if s.startswith("UPDATE runs"))
    assert "GREATEST(created_at" in update_sql
    assert pytest.approx(120.0, abs=1.0) == update_params[0] - update_params[1]

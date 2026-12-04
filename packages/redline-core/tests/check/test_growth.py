from __future__ import annotations

import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from redline_core import cli
from redline_core.check import runner
from redline_core.check.growth import run_growth
from redline_core.check.suite import Suite
from redline_core.model import Trace, new_id
from redline_core.storage import SQLiteStore
from redline_core.storage import checks as storage_checks

httpx = pytest.importorskip("httpx")


@pytest.fixture
def mock_http(monkeypatch):
    client = httpx.Client

    def setup(handle):
        transport = httpx.MockTransport(handle)
        monkeypatch.setattr(
            httpx, "Client", lambda **kwargs: client(**(kwargs | {"transport": transport}))
        )

    return setup


def test_growth_compares_adjacent_datasets_with_sqlite(tmp_path, mock_http, monkeypatch, capsys):
    calls = []
    clock = 0.0
    db = tmp_path / "shared.sqlite"

    def handle(request):
        nonlocal clock
        clock += 0.01
        host, path = request.url.host, request.url.path
        calls.append((host, path))
        run_id, _, sample = request.headers[runner.CHECK_HEADER].split(";")
        queries = {"small": 1, "medium": 4, "large": 4}[host]
        app_store.save(
            Trace(
                id=new_id(),
                framework="other",
                method="GET",
                path=path,
                status=200,
                query_count=queries,
                tags={"check_run_id": run_id, "check_req": "0", "check_n": sample[2:]},
            )
        )
        return httpx.Response(200, json={"orders": queries})

    mock_http(handle)
    monkeypatch.setattr(runner, "SERVER_METRICS_TIMEOUT_S", 0.05)
    monkeypatch.setattr(runner, "perf_counter", lambda: clock)
    suite = tmp_path / "growth.json"
    suite.write_text(
        json.dumps(
            {
                "repeat": 3,
                "warmup": 1,
                "thresholds": {"slower_ms": 1000},
                "requests": [{"path": "/orders"}, {"path": "/health", "perf": False}],
            }
        )
    )
    args = [
        "check", "growth", str(suite), "--json", "--store", str(db),
        "--dataset", "10", "http://small",
        "--dataset", "100", "http://medium",
        "--dataset", "1000", "http://large",
    ]  # fmt: skip
    monkeypatch.setattr(storage_checks, "CHECK_RETENTION_PER_SUITE", 1)
    with closing(SQLiteStore(str(db), background=False)) as app_store:
        app_store.create_check_run({"id": "regular-baseline", "kind": "baseline", "status": "done"})
        assert cli.main(args) == 1
        assert app_store.get_check_run("regular-baseline") is not None
    report = json.loads(capsys.readouterr().out)["comparisons"]

    assert calls == [(host, "/orders") for host in ("small", "medium", "large") for _ in range(4)]
    first, second = report
    assert (first["from_rows"], first["to_rows"], first["reason"]) == (10, 100, "queries")
    assert first["before"]["queries"] == 1 and first["after"]["queries"] == 4
    assert first["after"]["query_samples"] == 3
    assert first["verdict"] == "slower" and second["verdict"] == "same"


def test_growth_flags_latency_above_suite_thresholds(mock_http, monkeypatch):
    clock = 0.0

    def handle(request):
        nonlocal clock
        clock += 0.01 if request.url.host == "small" else 0.05
        return httpx.Response(200, json={})

    mock_http(handle)
    monkeypatch.setattr(runner, "perf_counter", lambda: clock)
    suite = Suite.from_dict({"repeat": 8, "warmup": 0, "requests": [{"path": "/orders"}]})
    [row] = run_growth(suite, [(10, "http://small"), (100, "http://large")])
    assert (row["verdict"], row["reason"]) == ("slower", "time")
    assert (row["before"]["latency_ms"], row["after"]["latency_ms"]) == (10, 50)


def test_growth_cli_reports_http_failures_and_missing_query_metrics(tmp_path, mock_http, capsys):
    def handle(request):
        status = 200 if request.url.host == "small" else 500
        return httpx.Response(status, json={})

    mock_http(handle)
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps({"repeat": 3, "warmup": 0, "requests": [{"path": "/orders"}]}))
    args = ["check", "growth", str(suite), "--no-store", "--json"]

    assert cli.main([*args, "--dataset", "10", "http://small"]) == 2
    assert "at least two" in capsys.readouterr().err
    assert (
        cli.main([*args, "--dataset", "10", "http://small", "--dataset", "10", "http://large"]) == 2
    )
    assert "increasing" in capsys.readouterr().err
    assert (
        cli.main([*args, "--dataset", "10", "http://small", "--dataset", "100", "http://large"])
        == 1
    )
    row = json.loads(capsys.readouterr().out)["comparisons"][0]
    assert row["verdict"] == "broken"
    assert row["before"]["queries"] is None and row["after"]["latency_ms"] is None


def test_growth_can_allow_linear_latency_while_showing_raw_measurements(mock_http, monkeypatch):
    clock = 0.0

    def handle(request):
        nonlocal clock
        clock += {"small": 0.01, "medium": 0.05, "large": 0.2}[request.url.host]
        return httpx.Response(200, json={})

    mock_http(handle)
    monkeypatch.setattr(runner, "perf_counter", lambda: clock)
    suite = Suite.from_dict({"repeat": 8, "warmup": 0, "requests": [{"path": "/orders"}]})
    linear, superlinear = run_growth(
        suite,
        [(10, "http://small"), (50, "http://medium"), (100, "http://large")],
        allow_linear_latency=True,
    )

    assert linear["verdict"] == "same"
    assert linear["after"]["latency_ms"] == 50
    assert (superlinear["verdict"], superlinear["reason"]) == ("slower", "time")


def test_check_cache_bounds_refreshes_and_picks_up_new_registrations(tmp_path, monkeypatch):
    clock = 10.0
    monkeypatch.setattr(
        storage_checks, "time", SimpleNamespace(monotonic=lambda: clock, time=lambda: clock)
    )
    path = str(tmp_path / "cache.sqlite")
    with (
        closing(SQLiteStore(path, background=False)) as writer,
        closing(SQLiteStore(path, background=False)) as registrar,
    ):
        assert writer.known_check_runs() == set()
        registrar.create_check_run({"id": "next-check", "kind": "baseline"})
        assert writer.known_check_runs({"next-check"}) == set()
        clock += 0.2
        assert writer.known_check_runs({"next-check"}) == {"next-check"}

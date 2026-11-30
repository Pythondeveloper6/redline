from __future__ import annotations

import json
from contextlib import closing

import pytest

from redline_core import cli
from redline_core.check import runner
from redline_core.check.growth import run_growth
from redline_core.check.suite import Suite
from redline_core.model import Trace, new_id
from redline_core.storage import SQLiteStore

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
    db = tmp_path / "shared.sqlite"

    def handle(request):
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
    with closing(SQLiteStore(str(db), background=False)) as app_store:
        assert cli.main(args) == 1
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

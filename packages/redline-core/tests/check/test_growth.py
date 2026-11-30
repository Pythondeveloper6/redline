from __future__ import annotations

import json

import pytest

from redline_core import cli
from redline_core.check import runner
from redline_core.check.growth import run_growth
from redline_core.check.suite import Suite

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


def test_growth_compares_adjacent_datasets_and_reuses_their_measurements(mock_http):
    calls = []
    query_counts = {}

    def handle(request):
        calls.append((request.url.host, request.url.path))
        run_id = request.headers["X-Redline-Check"].split(";", 1)[0]
        query_counts[run_id] = {"small": 1, "medium": 4, "large": 4}[request.url.host]
        return httpx.Response(200, json={"orders": query_counts[run_id]})

    class Metrics:
        def for_check(self, run_id, timeout_s):
            return {0: {"queries_median": query_counts[run_id], "calls": 3}}

    mock_http(handle)
    suite = Suite.from_dict(
        {
            "repeat": 3,
            "warmup": 0,
            "thresholds": {"slower_ms": 1000},
            "requests": [{"path": "/orders"}, {"path": "/health", "perf": False}],
        }
    )
    report = run_growth(
        suite,
        [(10, "http://small"), (100, "http://medium"), (1000, "http://large")],
        server_metrics=Metrics(),
    )

    assert calls == [(host, "/orders") for host in ("small", "medium", "large") for _ in range(3)]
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

"""The merged bottleneck table of a run registered with several applications: the
``redline load report`` subcommand, and the ``merged_bottlenecks`` key of ``--json``."""

from __future__ import annotations

import json

import httpx

from redline_core import cli
from redline_core.api import RedlineAPI
from redline_core.conf import Settings
from redline_core.load import sinks
from redline_core.runs import Run
from redline_core.storage import SQLiteStore

from ..conftest import make_trace, sql_span


def write_scenario(tmp_path, url):
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps({"name": "cli", "base_url": url, "requests": [{"path": "/a"}]}))
    return str(path)


def two_applications(tmp_path, monkeypatch):
    """Two in-process applications, each with its own store, reached through HttpSink."""
    apps = {}
    for name in ("a", "b"):
        store = SQLiteStore(str(tmp_path / f"{name}.db"), background=False)
        apps[f"http://{name}/_redline"] = (
            store,
            RedlineAPI(store, Settings(accept_remote_runs=True)),
        )

    def handler(request):
        key = f"{request.url.scheme}://{request.url.host}/_redline"
        _, api = apps[key]
        path = request.url.path.removeprefix("/_redline/")
        body = json.loads(request.content) if request.content else None
        status, payload = api.dispatch(request.method, path, body=body)
        return httpx.Response(status, json=payload)

    real = sinks.HttpSink

    class Wired(real):
        def __init__(self, base, token=None, **kw):
            client = httpx.Client(transport=httpx.MockTransport(handler))
            super().__init__(base, token, client=client)

    monkeypatch.setattr(sinks, "HttpSink", Wired)
    return apps


def tag_sql(store, run_id, sql_text, step="1"):
    trace = make_trace(
        spans=[sql_span(sql_text, duration_ms=4.0)], tags={"run_id": run_id, "step": step}
    )
    store.save(trace)
    store.flush()


def test_load_report_rebuilds_the_merged_table(tmp_path, capsys, monkeypatch):
    apps = two_applications(tmp_path, monkeypatch)
    for store, _ in apps.values():
        store.save_run(Run(id="g1", name="gen"))
    tag_sql(apps["http://a/_redline"][0], "g1", "SELECT * FROM items WHERE id = 1")
    tag_sql(apps["http://b/_redline"][0], "g1", "SELECT * FROM items WHERE id = 1")
    out = tmp_path / "merged.json"
    code = cli.main(
        [
            "load", "report", "g1",
            "--register-url", "http://a/_redline",
            "--register-url", "http://b/_redline",
            "--json", str(out),
        ]
    )  # fmt: skip
    assert code == 0
    assert "bottlenecks merged over 2 applications" in capsys.readouterr().out
    doc = json.loads(out.read_text())
    assert doc["run_id"] == "g1"
    assert [a["name"] for a in doc["bottlenecks"]["applications"]] == [
        "http://a/_redline",
        "http://b/_redline",
    ]
    [items] = [i for i in doc["bottlenecks"]["items"] if "items" in i["label"]]
    assert items["per_step"][0]["count"] == 2  # one execution from each application
    for store, _ in apps.values():
        store.close()


def test_load_report_needs_a_registered_application(capsys):
    assert cli.main(["load", "report", "g1"]) == 2
    assert "--register-url" in capsys.readouterr().err


def test_load_json_carries_the_merged_table(tmp_path, capsys, monkeypatch, http_server):
    apps = two_applications(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    _, url = http_server
    out = tmp_path / "run.json"
    code = cli.main(
        [
            "load", write_scenario(tmp_path, url),
            "--register-url", "http://a/_redline",
            "--register-url", "http://b/_redline",
            "--rps", "5", "--duration", "2s",
            "--json", str(out),
        ]
    )  # fmt: skip
    assert code == 0
    doc = json.loads(out.read_text())
    merged = doc["merged_bottlenecks"]
    assert [a["name"] for a in merged["applications"]] == [
        "http://a/_redline",
        "http://b/_redline",
    ]
    assert doc["run"]["id"] and "items" in merged
    for store, _ in apps.values():
        store.close()

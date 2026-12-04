"""The recording probe: one tagged request before the run, then check it was recorded."""

from __future__ import annotations

import pytest

from redline_core.load import engine
from redline_core.load.probe import ProbeFailed, run_probe, run_probe_result
from redline_core.load.scenario import parse_scenario


def scenario(url, **extra):
    return parse_scenario(
        {
            "name": "p",
            "base_url": url,
            "headers": {"X-Api": "k"},
            "requests": [
                {"method": "POST", "path": "/write", "weight": 5},
                {"method": "GET", "path": "/a/{random_int:1:3}"},
            ],
            **extra,
        }
    )


def test_probe_sends_one_safe_tagged_request_and_finds_the_trace(http_server):
    state, url = http_server
    seen = []
    run_probe(scenario(url), "run1", lambda rid: seen.append(rid) or True, timeout_s=2.0)
    assert state.count == 1
    assert state.headers == ["run1;step=probe"]
    assert state.paths[0].startswith("/a/")  # never the POST
    assert seen == ["run1"]


def test_probe_fails_with_the_likely_causes_when_nothing_is_recorded(http_server):
    _, url = http_server
    with pytest.raises(ProbeFailed) as info:
        run_probe(scenario(url), "run2", lambda rid: False, timeout_s=0.5)
    text = str(info.value)
    assert "not recording this run" in text
    assert "different store" in text and "sampling" in text and "recording disabled" in text


def test_probe_reports_an_unreachable_application():
    with pytest.raises(ProbeFailed) as info:
        run_probe(scenario("http://127.0.0.1:1"), "run3", lambda rid: True, timeout_s=0.5)
    assert "cannot reach" in str(info.value)


def test_probe_is_skipped_when_the_scenario_has_no_get(http_server):
    state, url = http_server
    sc = parse_scenario(
        {"name": "w", "base_url": url, "requests": [{"method": "POST", "path": "/w"}]}
    )
    assert run_probe(sc, "run4", lambda rid: False, timeout_s=0.2) is False
    assert state.count == 0


def test_probe_reports_status_and_date_clock_estimate(http_server):
    _, url = http_server
    result = run_probe_result(scenario(url), "run-date", lambda _: True)
    assert result.recorded and result.status == 200
    assert result.skipped_reason is None
    assert result.clock_offset_ms is not None


def test_probe_result_explains_why_no_request_was_sent():
    sc = scenario("http://127.0.0.1:1", requests=[{"method": "POST", "path": "/w"}])
    result = run_probe_result(sc, "run-skip", lambda _: False)
    assert not result.recorded and result.status is None
    assert "no safe GET" in result.skipped_reason


def test_engine_stops_a_failed_run_before_any_load(http_server):
    state, url = http_server

    def probe():
        raise ProbeFailed("the application is not recording this run")

    result = engine.run(
        scenario(url),
        profile={"mode": "constant", "rps": 5, "duration_s": 5},
        probe=probe,
        run_id="r5",
    )
    assert result.status == "failed"
    assert "not recording" in result.message
    assert state.count == 0


# ------------------------------------------------- the probe is built like a worker's request
TOKEN = "tok-secret-7"


@pytest.fixture
def guarded_server():
    """Answers 200 only with ``Authorization: Bearer tok-secret-7`` and ``X-User: u1``.
    ``seen`` holds (path, accepted, run tag) for every request."""
    import http.server
    import threading

    seen: list[tuple[str, bool, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            ok = self.headers.get("Authorization") == f"Bearer {TOKEN}" and (
                self.headers.get("X-User") == "u1"
            )
            seen.append((self.path, ok, self.headers.get("X-Redline-Run") or ""))
            self.send_response(200 if ok else 401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    host, port = server.server_address[:2]
    yield seen, f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


def guarded(url, token=TOKEN, **extra):
    import sys

    code = f"print({token!r})"
    return parse_scenario(
        {
            "name": "g",
            "base_url": url,
            "auth": {"provider": "command", "command": [sys.executable, "-c", code]},
            "identities": [{"name": "u1", "headers": {"X-User": "u1"}}],
            **extra,
        }
    )


def test_probe_uses_auth_identity_and_data_row(guarded_server, tmp_path):
    seen, url = guarded_server
    feed = tmp_path / "ids.csv"
    feed.write_text("id\n7\n", encoding="utf-8")
    sc = guarded(
        url,
        data=[{"name": "ids", "file": str(feed)}],
        requests=[{"method": "GET", "path": "/a/{data:ids.id}"}],
    )
    assert run_probe(sc, "run6", lambda rid: True, timeout_s=2.0) is True
    assert seen == [("/a/7", True, "run6;step=probe")]


def test_probe_uses_per_identity_token(guarded_server):
    import sys

    seen, url = guarded_server
    sc = guarded(
        url,
        auth={
            "provider": "command",
            "command": [
                sys.executable,
                "-c",
                "import os; print(os.environ['REDLINE_IDENTITY_TOKEN'])",
            ],
            "per_identity": True,
        },
        identities=[{"name": "u1", "headers": {"X-User": "u1"}, "fields": {"token": TOKEN}}],
        requests=[{"method": "GET", "path": "/a", "headers": {"authorization": "Bearer old"}}],
    )
    assert run_probe(sc, "run", lambda _: True)
    assert seen == [("/a", True, "run;step=probe")]


@pytest.mark.parametrize("recorded", [False, True])
def test_probe_reports_a_rejected_credential_separately(guarded_server, recorded):
    _, url = guarded_server
    sc = guarded(url, token="wrong-value", requests=[{"method": "GET", "path": "/a"}])
    with pytest.raises(ProbeFailed) as info:
        run_probe(sc, "run7", lambda rid: recorded, timeout_s=0.3)
    text = str(info.value)
    assert "rejected the probe request (HTTP 401)" in text
    assert "wrong-value" not in text and TOKEN not in text


def test_flow_only_scenario_probes_with_its_first_get_step(guarded_server):
    seen, url = guarded_server
    sc = guarded(
        url,
        flows=[
            {
                "name": "browse",
                "steps": [
                    {"method": "GET", "path": "/first/1"},
                    {"method": "POST", "path": "/second"},
                ],
            }
        ],
    )
    assert run_probe(sc, "run8", lambda rid: True, timeout_s=2.0) is True
    assert [path for path, _, _ in seen] == ["/first/1"]


def test_no_safe_request_is_a_printed_skip_and_fails_with_require_recording(capsys):
    import argparse
    import io

    from redline_core import cli

    sc = parse_scenario(
        {
            "name": "w",
            "base_url": "http://127.0.0.1:1",
            "requests": [{"method": "POST", "path": "/w"}],
        }
    )
    sink = type("Sink", (), {"has_run_trace": lambda self, rid: True})()

    def args(**extra):
        base = {
            "no_probe": False,
            "probe": True,
            "require_recording": False,
            "store_url": None,
            "register_url": None,
            "probe_timeout": 0.2,
        }
        return argparse.Namespace(**{**base, **extra})

    err = io.StringIO()
    probe = cli._make_probe(args(), sc, "r1", [sink], err)
    probe()  # a skip is only a note by default
    assert "probe was skipped" in err.getvalue()
    strict = cli._make_probe(args(require_recording=True), sc, "r2", [sink], io.StringIO())
    with pytest.raises(ProbeFailed, match="probe was skipped"):
        strict()


def test_a_request_that_cannot_be_built_is_a_probe_failure(guarded_server, tmp_path):
    _, url = guarded_server
    feed = tmp_path / "ids.csv"
    feed.write_text("id\n7\n", encoding="utf-8")
    sc = guarded(
        url,
        data=[{"name": "ids", "file": str(feed)}],
        requests=[{"method": "GET", "path": "/a/{data:ids.missing}"}],
    )
    with pytest.raises(ProbeFailed) as info:
        run_probe(sc, "run9", lambda rid: True, timeout_s=0.5)
    assert "could not build the probe request" in str(info.value)
    assert "data source 'ids' has no column 'missing'" in str(info.value)

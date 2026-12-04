"""Sessions: flows with think time and a connection of their own."""

from __future__ import annotations

import http.server
import json
import threading

import pytest

from redline_core.load import engine
from redline_core.load.profile import ScenarioError
from redline_core.load.scenario import parse_scenario


@pytest.fixture
def ports():
    seen: list[int] = []
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            with lock:
                seen.append(self.client_address[1])
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    host, port = server.server_address[:2]
    yield f"http://{host}:{port}", seen
    server.shutdown()
    server.server_close()


def run(url, flow, rps, duration, **extra):
    sc = parse_scenario(
        {"name": "s", "base_url": url, "flows": [{"name": "visit", **flow}], **extra}
    )
    return engine.run(
        sc, profile={"mode": "constant", "rps": rps, "duration_s": duration}, workers=2
    )


def test_think_time_validation():
    base = {"name": "s", "base_url": "http://x"}
    steps = [{"path": "/a"}, {"path": "/b"}]
    ok = parse_scenario({**base, "flows": [{"steps": steps, "think_s": [1, 3]}]})
    assert ok.flows[0].think_s == (1.0, 3.0)
    assert parse_scenario({**base, "flows": [{"steps": steps, "think_s": "2s"}]}).flows[
        0
    ].think_s == (2.0, 2.0)
    assert ok.to_dict()["flows"][0]["think_s"] == [1.0, 3.0]
    for bad in ([3, 1], [1], "soon", -1, [1, 2, 3], 99999):
        with pytest.raises(ScenarioError):
            parse_scenario({**base, "flows": [{"steps": steps, "think_s": bad}]})
    with pytest.raises(ScenarioError):
        parse_scenario({**base, "flows": [{"steps": steps, "own_connection": "yes"}]})


def test_sessions_with_think_time_hold_about_that_many_in_flight(ports):
    url, _ = ports
    # 20 sessions start per second and each lasts about 3 s of think time: about 60 at once
    result = run(url, {"steps": [{"path": "/a"}, {"path": "/b"}], "think_s": 3}, 20, 6)
    assert result.status == "done" and result.steps[0].errors == 0
    peak = result.summary["sessions"]["max_open"]
    assert 45 <= peak <= 80
    assert result.summary["sessions"]["by_step"][1]["max_open"] == peak
    flow = result.summary["flows"]["visit"]
    assert flow["p50_ms"] >= 2900  # the flow latency includes the think time
    assert flow["steps"][1]["p95_ms"] < 500  # a step's own latency does not


def test_a_flow_without_think_time_is_unchanged_in_shape(ports):
    url, _ = ports
    result = run(url, {"steps": [{"path": "/a"}, {"path": "/b"}]}, 10, 2)
    assert result.summary["flows"]["visit"]["p50_ms"] < 500
    assert result.summary["sessions"]["max_open"] >= 1  # still counted, just short-lived


def test_own_connection_gives_each_session_a_connection(ports):
    url, seen = ports
    run(url, {"steps": [{"path": "/a"}, {"path": "/b"}], "think_s": 0.2}, 10, 3)
    shared = len(set(seen))
    seen.clear()
    run(
        url,
        {"steps": [{"path": "/a"}, {"path": "/b"}], "think_s": 0.2, "own_connection": True},
        10,
        3,
    )
    own = len(set(seen))
    assert own >= 25  # about one connection per session (30 sessions)
    assert shared < own


def test_a_stop_cuts_the_think_time_short(ports):
    import threading
    import time

    url, _ = ports
    stop = threading.Event()
    sc = parse_scenario(
        {
            "name": "s",
            "base_url": url,
            "flows": [{"steps": [{"path": "/a"}, {"path": "/b"}], "think_s": 30}],
        }
    )
    threading.Timer(1.5, stop.set).start()
    t0 = time.monotonic()
    result = engine.run(
        sc, profile={"mode": "constant", "rps": 5, "duration_s": 20}, workers=1, stop_event=stop
    )
    assert result.status == "stopped" and time.monotonic() - t0 < 15


# ------------------------------------------------------------------ users mode
@pytest.fixture
def delayed():
    """Answers every GET after ``state.delay`` seconds; ``state.seen`` holds the identity."""
    import http.server

    state = type("State", (), {"delay": 0.0, "seen": [], "inflight": 0, "peak": 0})()
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            import time

            with lock:
                state.inflight += 1
                state.peak = max(state.peak, state.inflight)
            time.sleep(state.delay)
            with lock:
                state.inflight -= 1
                state.seen.append(self.headers.get("X-Api-Key") or "")
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    host, port = server.server_address[:2]
    yield state, f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


def test_parse_users_profile():
    from redline_core.load.profile import parse_profile

    stages = [{"users": 50, "duration_s": "2m"}, {"users": 100, "duration_s": 120}]
    p = parse_profile({"mode": "users", "stages": stages})
    assert p.user_stages == ((50, 120.0), (100, 120.0))
    assert parse_profile({"stages": stages}).mode == "users"  # inferred from the users key
    assert [s.target_users for s in p.plan()] == [50, 100]
    assert parse_profile({"mode": "users", "users": 7, "duration_s": 5}).user_stages == ((7, 5.0),)
    bad = [
        {"mode": "users"},
        {"mode": "users", "stages": []},
        {"mode": "users", "stages": [{"users": 0, "duration_s": 1}]},
        {"mode": "users", "stages": [{"users": 5}]},
        {"mode": "users", "users": 5, "duration_s": 1, "poisson": True},
        {"mode": "users", "users": 5, "rps": 3, "duration_s": 1},
    ]
    for data in bad:
        with pytest.raises(ScenarioError):
            parse_profile(data)


def test_users_mode_holds_n_sessions_when_the_server_is_fast_and_when_it_is_slow(delayed):
    state, url = delayed
    flow = {"steps": [{"path": "/a"}, {"path": "/b"}], "think_s": [0.5, 1.0]}
    profile = {"mode": "users", "stages": [{"users": 100, "duration_s": 4}]}
    sc = parse_scenario({"name": "s", "base_url": url, "flows": [{"name": "visit", **flow}]})
    fast = engine.run(sc, profile=profile, workers=2)
    state.delay = 0.2  # every request now takes 200 ms
    slow = engine.run(sc, profile=profile, workers=2)
    for result in (fast, slow):
        assert result.status == "done" and result.steps[0].dropped == 0
        assert 98 <= result.summary["sessions"]["max_open"] <= 100
    assert fast.steps[0].sent > slow.steps[0].sent  # the users do less work when slow


def test_thinking_sessions_do_not_use_request_slots(ports):
    url, _ = ports
    result = run(
        url, {"steps": [{"path": "/a"}, {"path": "/b"}], "think_s": 3}, 20, 3, max_inflight=5
    )
    assert result.steps[0].dropped == 0  # 60 sessions open, far above the 5 request slots
    assert result.summary["sessions"]["max_open"] >= 40


def test_max_inflight_caps_running_flow_requests_without_dropping_sessions(delayed):
    state, url = delayed
    state.delay = 0.1
    sc = parse_scenario(
        {
            "name": "s",
            "base_url": url,
            "max_inflight": 1,
            "connections": 10,
            "flows": [{"name": "visit", "steps": [{"path": "/a"}]}],
        }
    )
    result = engine.run(sc, profile={"mode": "constant", "rps": 20, "duration_s": 0.5}, workers=1)
    assert result.status == "done"
    assert result.steps[0].sent == 10 and result.steps[0].dropped == 0
    assert state.peak == 1


def test_sticky_scope_worker_keeps_the_old_behaviour(ports):
    url, _ = ports
    identities = [{"name": f"u{i}"} for i in range(4)]
    result = run(
        url,
        {"steps": [{"path": "/a"}]},
        10,
        2,
        identities=identities,
        identity_mode="sticky",
        sticky_scope="worker",
    )
    assert len(result.summary["identities"]["by_name"]) <= 2  # one identity per worker process


def test_sticky_scope_session_gives_each_arrival_the_next_identity(ports):
    url, _ = ports
    identities = [{"name": f"u{i}"} for i in range(4)]
    result = run(
        url,
        {"steps": [{"path": "/a"}]},
        10,
        2,
        identities=identities,
        identity_mode="sticky",
        sticky_scope="session",
    )
    assert set(result.summary["identities"]["by_name"]) == {"u0", "u1", "u2", "u3"}


def test_users_run_reports_closed_model_and_no_knee(delayed):
    _, url = delayed
    sc = parse_scenario({"name": "s", "base_url": url, "requests": [{"path": "/a"}]})
    profile = {
        "mode": "users",
        "stages": [{"users": 4, "duration_s": 2}, {"users": 8, "duration_s": 2}],
    }
    result = engine.run(sc, profile=profile, workers=2)
    assert result.status == "done"
    assert result.summary["verdict"] == "closed model"
    assert result.knee_step is None
    assert [s["users"] for s in result.summary["users"]] == [4, 8]
    assert all("request_rps" in s and "p95_ms" in s for s in result.summary["users"])


def test_thinking_users_do_not_block_the_next_stage(delayed):
    _, url = delayed
    sc = parse_scenario(
        {
            "name": "s",
            "base_url": url,
            "flows": [{"name": "visit", "think_s": 2, "steps": [{"path": "/a"}, {"path": "/b"}]}],
        }
    )
    profile = {
        "mode": "users",
        "stages": [{"users": 2, "duration_s": 0.5}, {"users": 4, "duration_s": 0.5}],
    }
    result = engine.run(sc, profile=profile, workers=2)
    assert result.status == "done"
    assert [step.target_users for step in result.steps] == [2, 4]
    assert result.steps[1].sent >= 4


def test_cli_users_and_user_stages(tmp_path, capsys, delayed):
    from redline_core import cli

    _, url = delayed
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"name": "u", "base_url": url, "requests": [{"path": "/a"}]}))
    base = ["load", str(path), "--workers", "1", "--no-store"]
    assert cli.main([*base, "--users", "3", "--duration", "1s"]) == 0
    assert "closed model" in capsys.readouterr().out
    assert cli.main([*base, "--user-stages", "2:1s,4:1s"]) == 0
    with pytest.raises(SystemExit) as refused:  # one shape only
        cli.main([*base, "--users", "3", "--rps", "5"])
    assert refused.value.code == 2

"""Flows (chained requests with extracted values) and response assertions."""

from __future__ import annotations

import http.server
import json
import threading
import uuid
from collections import Counter

import pytest

from redline_core.load import engine
from redline_core.load.flows import (
    ExtractError,
    check_expect,
    jsonpath,
    parse_expect,
    parse_extract,
    run_extract,
)
from redline_core.load.profile import ScenarioError
from redline_core.load.scenario import parse_scenario

ITEMS = [{"id": 11, "name": "a"}, {"id": 12, "name": "b"}, {"id": 13, "name": "c"}]


class Shop:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str]] = []  # (path, X-Redline-Run)
        self.statuses: Counter[tuple[str, int]] = Counter()


@pytest.fixture
def shop():
    state = Shop()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            path = self.path
            if path == "/items":
                status, body, hdrs = 200, {"items": ITEMS}, {"X-Next": "tok-9"}
            elif path.startswith("/items/"):
                wanted = path.rsplit("/", 1)[1]
                found = next((i for i in ITEMS if str(i["id"]) == wanted), None)
                status, body, hdrs = (200, found, {}) if found else (404, {"error": "no"}, {})
            elif path == "/broken":
                status, body, hdrs = 200, {"error": "boom"}, {}
            elif path == "/empty":
                status, body, hdrs = 200, {"items": []}, {}
            else:
                status, body, hdrs = 200, {"ok": True}, {}
            raw = json.dumps(body).encode()
            with state.lock:
                state.requests.append((path, self.headers.get("X-Redline-Run") or ""))
                state.statuses[(path.split("?")[0].rsplit("/", 1)[0] or path, status)] += 1
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    host, port = server.server_address[:2]
    yield state, f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


def run(url, data, rps=20, duration=3):
    sc = parse_scenario({**data, "base_url": url})
    return engine.run(
        sc, profile={"mode": "constant", "rps": rps, "duration_s": duration}, workers=2
    )


# ------------------------------------------------------------------ helpers
def test_jsonpath():
    doc = {"a": {"b": [{"c": 5}, {"c": 6}]}}
    assert jsonpath(doc, "$.a.b[1].c") == 6
    assert jsonpath(doc, "$.a.b[-1].c") == 6
    assert jsonpath([1, 2], "$[0]") == 1
    assert repr(jsonpath(doc, "$.a.x")) == repr(jsonpath(doc, "$.nope"))  # both "missing"
    with pytest.raises(ValueError):
        jsonpath(doc, "a.b")


def test_extract_from_json_header_and_regex():
    specs = parse_extract(
        {
            "id": "$.items[0].id",
            "tok": {"header": "X-Next"},
            "n": {"regex": r"\"name\": \"(\w)\"", "group": 1},
        },
        "extract",
    )
    got = run_extract(specs, {"X-Next": "tok-9"}, json.dumps({"items": ITEMS}).encode())
    assert got["id"] == "11" and got["tok"] == "tok-9" and got["n"] == "a"
    with pytest.raises(ExtractError):
        run_extract(parse_extract({"x": "$.nope"}, "e"), {}, b"{}")
    with pytest.raises(ExtractError):  # a non-scalar is not a usable value
        run_extract(parse_extract({"x": "$.items"}, "e"), {}, json.dumps({"items": [1]}).encode())


def test_expect_rules():
    body = json.dumps({"items": [1], "status": "ok"}).encode()
    ok = parse_expect(
        [{"json": "$.items"}, {"json": "$.status", "equals": "ok"}, {"contains": "ok"},
         {"min_bytes": 5}, {"header": "Content-Type", "contains": "json"}],
        "expect",
    )  # fmt: skip
    assert check_expect(ok, {"Content-Type": "application/json"}, body) is None
    for rule, headers in (
        ({"json": "$.error"}, {}),
        ({"json": "$.status", "equals": "bad"}, {}),
        ({"not_contains": "ok"}, {}),
        ({"min_bytes": 10_000}, {}),
        ({"header": "X-Missing", "equals": "1"}, {}),
    ):
        assert check_expect(parse_expect(rule, "e"), headers, body) is not None


def test_scenario_validation():
    with pytest.raises(ScenarioError, match="no earlier step extracts"):
        parse_scenario(
            {"name": "f", "base_url": "http://x", "flows": [{"steps": [{"path": "/a/{var:id}"}]}]}
        )
    with pytest.raises(ScenarioError, match="only be used in the steps of a flow"):
        parse_scenario({"name": "f", "base_url": "http://x", "requests": [{"path": "/a/{var:id}"}]})
    with pytest.raises(ScenarioError):
        parse_scenario(
            {"name": "f", "base_url": "http://x", "requests": [{"path": "/a", "expect": [{}]}]}
        )
    sc = parse_scenario(
        {"name": "f", "base_url": "http://x", "flows": [{"steps": [{"path": "/a"}]}]}
    )
    assert sc.requests == () and len(sc.flows) == 1


# ------------------------------------------------------------------ end to end
FLOW = {
    "name": "journey",
    "flows": [
        {
            "name": "browse",
            "steps": [
                {"path": "/items", "extract": {"id": "$.items[1].id"}},
                {"path": "/items/{var:id}", "expect": [{"json": "$.name", "equals": "b"}]},
            ],
        }
    ],
}


def test_a_two_step_flow_never_requests_a_missing_item(shop):
    state, url = shop
    result = run(url, FLOW)
    assert result.status == "done" and result.steps[0].errors == 0
    paths = Counter(p for p, _ in state.requests)
    assert set(paths) == {"/items", "/items/12"}
    assert paths["/items"] == paths["/items/12"]
    assert not any(code == 404 for (_, code) in state.statuses)
    flow = result.summary["flows"]["browse"]
    assert flow["error_rate"] == 0 and flow["count"] == paths["/items"]
    assert [s["name"] for s in flow["steps"]] == ["GET /items", "GET /items/{var:id}"]
    assert all(s["count"] == flow["count"] for s in flow["steps"])
    tags = {h.split(";", 1)[1] for _, h in state.requests}
    assert any("flow=browse;fstep=1" in t for t in tags) and any("fstep=2" in t for t in tags)


def test_a_failed_step_ends_the_flow_and_counts_once(shop):
    state, url = shop
    data = {
        "name": "f",
        "flows": [
            {
                "name": "broken",
                "steps": [
                    {"path": "/items", "extract": {"id": "$.items[0].id"}},
                    {"path": "/items/999"},
                    {"path": "/never"},
                ],
            }
        ],
    }
    result = run(url, data, rps=10, duration=2)
    flow = result.summary["flows"]["broken"]
    assert flow["errors"] == flow["count"] > 0
    assert flow["error_breakdown"] == {"404": flow["count"]}
    assert not any(p == "/never" for p, _ in state.requests)
    assert result.steps[0].error_breakdown == {"404": flow["count"]}


def test_a_missing_extract_is_its_own_error_class(shop):
    _, url = shop
    data = {
        "name": "f",
        "flows": [
            {
                "steps": [
                    {"path": "/empty", "extract": {"id": "$.items[0].id"}},
                    {"path": "/x/{var:id}"},
                ]
            }
        ],
    }
    result = run(url, data, rps=10, duration=2)
    assert set(result.steps[0].error_breakdown) == {"extract"}


def test_a_200_with_an_error_body_is_an_assertion_failure(shop):
    _, url = shop
    data = {
        "name": "a",
        "requests": [
            {"path": "/broken", "expect": [{"json": "$.error", "exists": False}]},
            {"path": "/items", "expect": {"json": "$.items[0].id"}, "weight": 1},
        ],
    }
    result = run(url, data, rps=40, duration=3)
    breakdown = result.steps[0].error_breakdown
    assert set(breakdown) == {"assertion"}
    assert result.steps[0].errors > 0 and result.steps[0].ok > 0


def test_max_ms_turns_a_slow_success_into_a_failure(shop):
    _, url = shop
    data = {"name": "m", "requests": [{"path": "/items", "max_ms": 0.0001}]}
    result = run(url, data, rps=10, duration=2)
    assert set(result.steps[0].error_breakdown) == {"assertion"}


def test_old_scenarios_run_unchanged(shop):
    _, url = shop
    result = run(url, {"name": "plain", "requests": [{"path": "/items"}]}, rps=10, duration=2)
    assert result.steps[0].errors == 0 and "flows" not in result.summary


def test_a_network_location_path_is_refused():
    with pytest.raises(ScenarioError, match="network location"):
        parse_scenario(
            {
                "name": "f",
                "base_url": "http://x",
                "flows": [{"steps": [{"path": "//evil.example/x"}]}],
            }
        )


def test_flows_cannot_come_from_the_ui(tmp_path):
    from redline_core.api import RedlineAPI
    from redline_core.conf import Settings
    from redline_core.storage import SQLiteStore

    store = SQLiteStore(tmp_path / "u.db", background=False)
    api = RedlineAPI(store, Settings(load_from_ui=True), run_launcher=lambda *a: "r1")
    body = {
        "name": "x",
        "requests": [{"path": "/"}],
        "profile": {"mode": "constant", "rps": 1, "duration_s": 1},
        "flows": [{"steps": [{"path": "/a"}]}],
    }
    status, payload = api.dispatch("POST", "api/runs", body=body, base_url="http://127.0.0.1:8000")
    assert status == 400 and "flows" in payload["error"]["message"]
    store.close()


def test_the_cli_prints_each_flow_and_step(shop, capsys, tmp_path):
    from redline_core import cli

    _, url = shop
    path = tmp_path / "flow.json"
    path.write_text(json.dumps({**FLOW, "base_url": url}))
    code = cli.main(["load", str(path), "--no-store", "--rps", "10", "--duration", "2s", "-q"])
    out = capsys.readouterr().out
    assert code == 0
    assert (
        "flow browse: ran" in out and "1. GET /items:" in out and "2. GET /items/{var:id}:" in out
    )


# ------------------------------------------------------------------ fan-out, pick, json_count
def test_pick_random_spreads_over_the_list_and_is_seeded():
    import random

    items = {"items": [{"id": n} for n in range(100)]}
    body = json.dumps(items).encode()
    specs = parse_extract({"id": {"json": "$.items[*].id", "pick": "random"}}, "e")

    def draws(seed):
        rng = random.Random(seed)
        return [run_extract(specs, {}, body, rng)["id"] for _ in range(500)]

    first = draws(7)
    assert len(set(first)) >= 50
    assert draws(7) == first  # same seed, same sequence
    assert draws(8) != first


def test_pick_first_is_the_default_and_last_is_the_end_of_the_list():
    body = json.dumps({"items": [{"id": 1}, {"id": 2}, {"id": 3}]}).encode()
    default = parse_extract({"id": "$.items[*].id"}, "e")
    last = parse_extract({"id": {"json": "$.items[*].id", "pick": "last"}}, "e")
    assert run_extract(default, {}, body)["id"] == "1"
    assert run_extract(last, {}, body)["id"] == "3"


def test_pick_random_needs_a_list_path():
    with pytest.raises(ScenarioError, match="pick"):
        parse_extract({"id": {"json": "$.items[0].id", "pick": "random"}}, "e")
    with pytest.raises(ScenarioError, match="pick"):
        parse_extract({"id": {"json": "$.items[*].id", "pick": "middle"}}, "e")


def test_json_count_rule():
    body = json.dumps({"items": [1, 2]}).encode()
    at_least = parse_expect({"json_count": "$.items[*]", "min": 1}, "e")
    assert check_expect(at_least, {}, body) is None
    assert check_expect(parse_expect({"json_count": "$.items[*]", "min": 3}, "e"), {}, body)
    assert check_expect(parse_expect({"json_count": "$.items[*]", "max": 1}, "e"), {}, body)
    assert check_expect(parse_expect({"json_count": "$.none[*]", "min": 1}, "e"), {}, body)
    with pytest.raises(ScenarioError):
        parse_expect({"json_count": "$.items[*]"}, "e")  # needs min or max
    with pytest.raises(ScenarioError):
        parse_expect({"json": "$.items", "min": 1}, "e")  # min is for json_count only


def test_an_empty_list_ends_the_flow_as_empty(shop):
    _, url = shop
    data = {
        "name": "f",
        "flows": [
            {
                "steps": [
                    {"path": "/empty", "extract": {"id": "$.items[*].id"}},
                    {"path": "/x/{var:id}"},
                ]
            }
        ],
    }
    result = run(url, data, rps=10, duration=2)
    assert set(result.steps[0].error_breakdown) == {"empty"}


def test_a_random_pick_reaches_more_than_one_item(shop):
    state, url = shop
    pick = {"json": "$.items[*].id", "pick": "random"}
    data = {
        "name": "f",
        "flows": [
            {"steps": [{"path": "/items", "extract": {"id": pick}}, {"path": "/items/{var:id}"}]}
        ],
    }
    run(url, data, rps=60, duration=2)
    opened = {p for p, _ in state.requests if p.startswith("/items/")}
    assert len(opened) >= 2


# ------------------------------------------------------------------ cookies per virtual user
@pytest.fixture
def cookie_app():
    """``/login`` sets a fresh session cookie and returns its id; ``/me`` answers 200 only
    when the cookie it receives is the session named in its query. ``seen`` records every
    request as (path, status, Cookie header)."""
    from urllib.parse import parse_qs

    state = Shop()
    state.seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            path, _, query = self.path.partition("?")
            cookie = self.headers.get("Cookie") or ""
            hdrs = {}
            if path == "/login":
                sid = uuid.uuid4().hex
                status, body = 200, {"sid": sid}
                hdrs["Set-Cookie"] = f"sid={sid}; Path=/"
            elif path == "/me":
                want = parse_qs(query).get("sid", [""])[0]
                ok = bool(want) and f"sid={want}" in cookie.split("; ")
                status, body = (200, {"ok": True}) if ok else (403, {"error": "not you"})
            else:
                status, body = 200, {"ok": True}
            raw = json.dumps(body).encode()
            with state.lock:
                state.seen.append((path, status, cookie))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    host, port = server.server_address[:2]
    yield state, f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


LOGIN_FLOW = {
    "name": "f",
    "flows": [
        {
            "name": "session",
            "think_s": [0.05, 0.1],
            "steps": [
                {"path": "/login", "extract": {"sid": "$.sid"}},
                {"path": "/me?sid={var:sid}"},
            ],
        }
    ],
}


def test_each_flow_gets_back_its_own_cookie(cookie_app):
    state, url = cookie_app
    run(url, LOGIN_FLOW, rps=100, duration=2)
    me = [(status, cookie) for path, status, cookie in state.seen if path == "/me"]
    assert len(me) > 20
    assert {status for status, _ in me} == {200}


def test_plain_requests_send_no_cookie_they_were_not_given(cookie_app):
    state, url = cookie_app
    data = {"name": "p", "requests": [{"path": "/login"}, {"path": "/plain"}]}
    run(url, data, rps=60, duration=2)
    plain = [cookie for path, _, cookie in state.seen if path == "/plain"]
    assert len(plain) > 5
    assert all(cookie == "" for cookie in plain)


def test_identity_cookies_seed_the_jar(cookie_app):
    state, url = cookie_app
    data = {
        "name": "i",
        "identities": [{"name": "u1", "cookies": {"sid": "from-identity"}}],
        "requests": [{"path": "/plain"}],
    }
    run(url, data, rps=40, duration=2)
    plain = [cookie for path, _, cookie in state.seen if path == "/plain"]
    assert plain and all(cookie == "sid=from-identity" for cookie in plain)


def test_cookies_none_sends_only_declared_cookies(cookie_app):
    state, url = cookie_app
    run(url, {**LOGIN_FLOW, "cookies": "none"}, rps=100, duration=2)
    me = [(status, cookie) for path, status, cookie in state.seen if path == "/me"]
    assert len(me) > 20
    assert all(status == 403 and cookie == "" for status, cookie in me)


def test_the_shared_client_keeps_no_cookies(cookie_app):
    import asyncio

    from redline_core.load.worker import _Worker

    _, url = cookie_app
    worker = _Worker.__new__(_Worker)  # only the client factory is needed

    async def fetch_twice():
        async with worker._new_client(base_url=url) as client:
            await client.get("/login")
            await client.get("/plain")
            return len(client.cookies.jar)

    assert asyncio.run(fetch_twice()) == 0


def test_set_cookie_max_age_zero_deletes_and_the_jar_is_capped():
    from redline_core.load.worker import JAR_MAX_COOKIES, _absorb_set_cookies

    jar = {"sid": "1"}
    _absorb_set_cookies(jar, ["sid=; Max-Age=0; Path=/"])
    assert jar == {}
    _absorb_set_cookies(jar, ["a=b; Path=/; HttpOnly"])
    assert jar == {"a": "b"}
    _absorb_set_cookies(jar, [f"c{i}=x" for i in range(200)])
    assert len(jar) == JAR_MAX_COOKIES


# ------------------------------------------------------------------ latency per request
def test_step_latency_excludes_think_time(shop):
    _, url = shop
    data = {
        "name": "f",
        "flows": [
            {
                "name": "browse",
                "think_s": 1,
                "steps": [
                    {"path": "/items", "extract": {"id": "$.items[0].id"}},
                    {"path": "/items/{var:id}"},
                ],
            }
        ],
    }
    result = run(url, data, rps=3, duration=3)
    assert result.steps[0].p(95) < 200  # one request, about 10 ms
    flow = result.summary["flows"]["browse"]
    assert flow["p95_ms"] > 1000  # the whole journey includes the think pause
    assert flow["active_p95_ms"] < 300


def test_request_and_arrival_counts(shop):
    _, url = shop
    data = {
        "name": "f",
        "flows": [
            {
                "name": "browse",
                "steps": [
                    {"path": "/items", "extract": {"id": "$.items[0].id"}},
                    {"path": "/items/{var:id}"},
                    {"path": "/items/12"},
                ],
            }
        ],
    }
    result = run(url, data, rps=5, duration=2)
    flow = result.summary["flows"]["browse"]
    step = result.steps[0]
    assert flow["errors"] == 0 and flow["count"] > 0
    assert step.arrivals == flow["count"]
    assert step.sent == 3 * flow["count"]
    assert step.ok == 3 * flow["count"]


def test_achieved_rate_counts_arrivals_and_request_rate_counts_requests():
    from redline_core.load.analysis import StepResult

    step = StepResult(
        step=1, target_rps=5, started_at=0.0, ended_at=2.0, duration_s=2.0,
        sent=30, ok=30, arrivals=10, arrivals_done=10,
    )  # fmt: skip
    assert step.achieved_rps == 5.0
    assert step.request_rps == 15.0


def test_summary_states_that_latency_is_per_request(shop):
    _, url = shop
    flow = {"name": "f", "flows": [{"name": "one", "steps": [{"path": "/items"}]}]}
    assert run(url, flow, rps=3, duration=2).summary["latency_unit"] == "request"
    plain = run(url, {"name": "p", "requests": [{"path": "/items"}]}, rps=3, duration=1)
    assert plain.summary["latency_unit"] == "request"


# ------------------------------------------------------------------ sessions and slots
def test_thinking_sessions_do_not_use_request_slots(shop):
    _, url = shop
    data = {
        "name": "f",
        "max_inflight": 5,
        "flows": [
            {"name": "s", "think_s": 1, "steps": [{"path": "/items"}, {"path": "/items/12"}]}
        ],
    }
    result = run(url, data, rps=30, duration=2)
    assert result.steps[0].dropped == 0  # about 30 sessions are open at once, all thinking
    assert result.steps[0].arrivals > 20


def test_sticky_scope_session_gives_each_arrival_its_own_identity(cookie_app):
    state, url = cookie_app
    data = {
        "name": "i",
        "identities": [{"name": f"u{n}", "cookies": {"sid": f"s{n}"}} for n in (1, 2, 3)],
        "identity_mode": "sticky",
        "sticky_scope": "session",
        "requests": [{"path": "/plain"}],
    }
    run(url, data, rps=30, duration=2)
    seen = {cookie for path, _, cookie in state.seen if path == "/plain"}
    assert seen == {"sid=s1", "sid=s2", "sid=s3"}


def test_sticky_scope_worker_keeps_one_identity_per_worker(cookie_app):
    state, url = cookie_app
    data = {
        "name": "i",
        "identities": [{"name": f"u{n}", "cookies": {"sid": f"s{n}"}} for n in (1, 2, 3)],
        "identity_mode": "sticky",
        "requests": [{"path": "/plain"}],
    }
    run(url, data, rps=30, duration=2)
    seen = {cookie for path, _, cookie in state.seen if path == "/plain"}
    assert len(seen) == 2  # run() uses two workers; each keeps the identity it started with


def test_a_flow_request_counts_in_the_step_it_is_sent_in(shop):
    state, url = shop
    sc = parse_scenario(
        {
            "name": "f",
            "base_url": url,
            "flows": [
                {"name": "s", "think_s": 0.8, "steps": [{"path": "/items"}, {"path": "/items/12"}]}
            ],
            "profile": {"stages": [{"rps": 5, "duration_s": 1}, {"rps": 5, "duration_s": 1}]},
        }
    )
    first, second = engine.run(sc, workers=1).steps
    assert first.arrivals == second.arrivals == 5
    # most second requests of the first stage's arrivals are sent during the second stage
    assert first.sent <= first.arrivals + 2
    assert first.sent + second.sent == 20
    headers = Counter(value.split(";step=")[1].split(";")[0] for _, value in state.requests)
    assert headers == {"1": first.sent, "2": second.sent}  # the header names the same step

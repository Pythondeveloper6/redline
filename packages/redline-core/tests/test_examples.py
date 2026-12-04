"""The runnable examples in ``examples/`` stay valid: scenario files parse, the mixed DB-API
script records each statement once, and the two-application merge combines its parts."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from redline_core.load.merge import merge_bottlenecks
from redline_core.load.scenario import load_scenario

ROOT = Path(__file__).resolve().parents[3]
LOAD = ROOT / "examples" / "load"


def test_identities_scenario_is_per_identity_login():
    s = load_scenario(LOAD / "identities.toml")
    assert s.auth is not None and s.auth.provider == "request"
    assert s.auth.per_identity is True
    assert s.auth.extract == "access_token"
    assert s.auth.max_concurrent_refresh == 4
    assert s.auth.fail_on_401_ratio == 0.5
    assert s.identity_mode == "round_robin"
    assert s.identities_file == "users.csv"
    rows = (LOAD / "users.csv").read_text(encoding="utf-8").splitlines()[1:]
    assert len(rows) == 3  # one identity per row, each with username and password fields


def test_users_scenario_is_a_closed_model_with_two_stages():
    s = load_scenario(LOAD / "users.toml")
    assert s.profile.mode == "users"
    assert s.profile.user_stages == ((50, 60.0), (100, 60.0))
    assert s.identity_mode == "sticky"
    assert s.sticky_scope == "session"
    assert s.max_sessions == 1000


def test_flows_scenario_has_a_chained_journey():
    s = load_scenario(LOAD / "flows.toml")
    assert [flow.name for flow in s.flows] == ["checkout"]
    checkout = s.flows[0]
    assert len(checkout.steps) == 2
    assert checkout.steps[1].path == "/orders/{var:order_id}"


def test_every_load_example_parses_and_names_only_invented_users():
    for name in ("identities.toml", "users.toml", "flows.toml"):
        load_scenario(LOAD / name)
    csv = (LOAD / "users.csv").read_text(encoding="utf-8")
    assert csv.splitlines()[0] == "name,username,password"
    assert "load-only-password" in csv


def test_multi_application_merge_combines_two_parts():
    def part(count, mean, p95):
        return {
            "steps": [{"step": 1, "rps": 10.0}],
            "items": [
                {
                    "key": "sql:orders",
                    "kind": "sql",
                    "label": "SELECT orders",
                    "callsite": None,
                    "per_step": [{"step": 1, "count": count, "mean_ms": mean, "p95_ms": p95}],
                }
            ],
        }

    merged = merge_bottlenecks([("a", part(10, 2.0, 4.0)), ("b", part(30, 6.0, 9.0))])
    (item,) = merged["items"]
    (row,) = item["per_step"]
    assert row["count"] == 40
    assert row["mean_ms"] == pytest.approx((10 * 2.0 + 30 * 6.0) / 40, abs=1e-3)
    assert row["p95_ms"] == 9.0
    assert row["p95_bound"] == "max"
    assert [a["name"] for a in merged["applications"]] == ["a", "b"]


def test_dbapi_mixed_example_records_each_statement_once(tmp_path):
    module_path = ROOT / "examples" / "dbapi_mixed.py"
    spec = importlib.util.spec_from_file_location("dbapi_mixed", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    recorded = module.run(str(tmp_path / "mixed.db"))

    assert len(recorded) == 4
    assert [source for source, _ in recorded] == ["engine", "raw_cursor", "raw_cursor", "engine"]
    assert recorded[0][1].startswith("INSERT INTO orders")
    assert recorded[2][1].startswith("SELECT id, status FROM orders")

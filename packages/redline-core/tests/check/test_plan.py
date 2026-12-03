from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from redline_core import cli
from redline_core.explain import run_explain


def test_plan_cli_tracks_sqlite_index_changes(tmp_path, capsys):
    current = tmp_path / "explain.json"
    baseline = tmp_path / "plan.json"
    command = ["check", "plan", str(current)]

    def save_plan(db):
        def execute(sql, params):
            return db.execute(sql, params).fetchall()

        result = run_explain("SELECT id FROM orders WHERE id = ?", (42,), "sqlite", execute)
        current.write_text(json.dumps(result.to_dict()), encoding="utf-8")

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE orders (id INTEGER)")
        save_plan(db)
        assert cli.main([*command, "--out", str(baseline)]) == 0
        saved = json.loads(baseline.read_text(encoding="utf-8"))
        assert saved["format"] == "redline-query-plan-baseline"
        assert "plan" not in saved

        assert cli.main([*command, "--baseline", str(baseline)]) == 0
        db.execute("CREATE INDEX orders_id_idx ON orders (id)")
        save_plan(db)
        assert cli.main([*command, "--baseline", str(baseline)]) == 1

    out = capsys.readouterr().out
    assert "SCAN orders" in out and "orders_id_idx" in out


@pytest.mark.parametrize(
    ("vendor", "detail"),
    [
        ("postgresql", "Index Name: {}; Filter: (token = 'sensitive-value')"),
        ("mysql", "key: {}; possible_keys: backup; attached_condition: token = 'sensitive-value'"),
        ("mssql", "[dbo].[orders].[{}]"),
    ],
)
def test_plan_cli_ignores_estimates_and_predicates_but_checks_index_choice(
    vendor, detail, tmp_path, capsys
):
    current = tmp_path / "explain.json"
    baseline = tmp_path / "plan.json"
    command = ["check", "plan", str(current)]
    node = {"label": "Index Scan on orders", "children": [], "rows": 1, "cost": 2}

    def save_plan(index, *, plan_vendor=vendor):
        node["detail"] = detail.format(index)
        current.write_text(json.dumps({"vendor": plan_vendor, "tree": node}), encoding="utf-8")

    save_plan("orders_idx")
    assert cli.main([*command, "--out", str(baseline)]) == 0
    assert "sensitive-value" not in baseline.read_text(encoding="utf-8")

    node.update(rows=100, cost=500, flags=["seq_scan"], actual_ms=200)
    save_plan("orders_idx")
    assert cli.main([*command, "--baseline", str(baseline)]) == 0

    save_plan("new_orders_idx")
    assert cli.main([*command, "--baseline", str(baseline)]) == 1
    assert "new_orders_idx" in capsys.readouterr().out

    save_plan("new_orders_idx", plan_vendor="sqlite")
    assert cli.main([*command, "--baseline", str(baseline)]) == 2
    assert "vendor" in capsys.readouterr().err

    node["children"] = [None]
    save_plan("orders_idx")
    assert cli.main([*command, "--baseline", str(baseline)]) == 2


def test_plan_cli_rejects_boolean_baseline_version(tmp_path, capsys):
    current = tmp_path / "explain.json"
    baseline = tmp_path / "plan.json"
    plan = {"vendor": "sqlite", "tree": {"label": "SCAN orders", "children": []}}
    current.write_text(json.dumps(plan), encoding="utf-8")
    baseline.write_text(
        json.dumps({"format": "redline-query-plan-baseline", "version": True, **plan}),
        encoding="utf-8",
    )

    assert cli.main(["check", "plan", str(current), "--baseline", str(baseline)]) == 2
    assert "version 1" in capsys.readouterr().err

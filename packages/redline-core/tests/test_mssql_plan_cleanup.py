"""SQL Server plan capture leaves the pooled connection clean: checked with a fake driver.

These tests cover cleanup on failures that are hard to force on a live server, alongside
the driver and SQL Server qualification in examples/testing/tests/test_live_mssql_plans.py.
"""

from __future__ import annotations

import pytest

from redline_core.contrib.sqlalchemy import _showplan_statement, build_executor
from redline_core.database_capabilities import partial_visibility, probe_mssql
from redline_core.explain import ExplainError
from redline_core.mssql_actual import collect

XML = '<ShowPlanXML xmlns="http://schemas.microsoft.com/sqlserver/2004/07/showplan"></ShowPlanXML>'


class FakeCursor:
    description = (("plan",),)
    messages: list[str] = []

    def __init__(self, rows):
        self._rows = list(rows)

    def fetchmany(self, size):
        out, self._rows = self._rows[:size], self._rows[size:]
        return out

    def nextset(self):
        return False


class FakeResult:
    def __init__(self, rows=(), cursor=None):
        self._rows = list(rows)
        self.cursor = cursor
        self.returns_rows = True

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeConnection:
    def __init__(self, engine):
        self.engine = engine

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def exec_driver_sql(self, sql, params=None):
        self.engine.log.append(sql)
        for statement, error in self.engine.fail_on.items():
            if sql == statement:
                raise error
        return self.engine.result_for(sql)

    def invalidate(self):
        self.engine.log.append("INVALIDATE")

    def rollback(self):
        self.engine.log.append("ROLLBACK")


class FakeEngine:
    """A synchronous engine: records every statement, can fail chosen ones."""

    def __init__(self, result_for=None, fail_on=None):
        self.log: list[str] = []
        self.fail_on = fail_on or {}
        self._result_for = result_for or (lambda sql: FakeResult())

    def connect(self):
        return FakeConnection(self)

    def result_for(self, sql):
        return self._result_for(sql)


def estimated(engine):
    return build_executor(engine, "mssql", lambda: None).mssql_estimated_plan


def test_estimated_plan_switches_showplan_off_when_the_statement_fails():
    engine = FakeEngine(fail_on={"SELECT broken": RuntimeError("syntax")})
    with pytest.raises(RuntimeError):
        estimated(engine)("SELECT broken", None)
    assert engine.log == [
        "SET SHOWPLAN_XML ON",
        "SELECT broken",
        "SET SHOWPLAN_XML OFF",
        "ROLLBACK",
    ]


def test_estimated_plan_invalidates_the_connection_when_showplan_cannot_be_switched_off():
    engine = FakeEngine(fail_on={"SET SHOWPLAN_XML OFF": RuntimeError("connection lost")})
    with pytest.raises(RuntimeError, match="connection lost"):
        estimated(engine)("SELECT 1", None)
    assert "INVALIDATE" in engine.log and engine.log[-1] == "ROLLBACK"


def test_estimated_plan_returns_the_plan_rows_and_restores_the_connection():
    plan = [(XML,)]
    engine = FakeEngine(
        result_for=lambda sql: FakeResult(plan) if sql == "SELECT 1" else FakeResult()
    )
    assert estimated(engine)("SELECT 1", None) == plan
    assert engine.log == ["SET SHOWPLAN_XML ON", "SELECT 1", "SET SHOWPLAN_XML OFF", "ROLLBACK"]


def test_showplan_substitutes_typed_variables_for_real_binds_only():
    sql, params = _showplan_statement("SELECT '?' WHERE a = ? AND b = ? -- ?", [1, "x"])
    assert params == ()
    assert sql == (
        "DECLARE @redline_showplan_0 int;\n"
        "DECLARE @redline_showplan_1 nvarchar(max);\n"
        "SELECT '?' WHERE a = @redline_showplan_0 AND b = @redline_showplan_1 -- ?"
    )


def test_showplan_reports_missing_positional_bind_values():
    with pytest.raises(ExplainError, match="requires all positional bind values"):
        _showplan_statement("SELECT ? + ?", [1])


def test_actual_plan_refuses_a_statement_that_is_not_one_select_without_touching_the_connection():
    engine = FakeEngine()
    with pytest.raises(ExplainError) as info:
        collect(engine, "DELETE FROM items", None)
    assert info.value.code == "not_explainable"
    assert engine.log == []


def test_actual_plan_without_multiple_result_sets_restores_statistics():
    engine = FakeEngine(result_for=lambda sql: FakeResult(cursor=None))
    with pytest.raises(ExplainError) as info:
        collect(engine, "SELECT id FROM items", None)
    assert info.value.code == "analyze_unsupported"
    assert engine.log[-3:] == ["SET STATISTICS XML OFF", "SET STATISTICS IO OFF", "ROLLBACK"]
    assert "INVALIDATE" not in engine.log


def test_actual_plan_with_no_xml_plan_is_explained_and_restores_statistics():
    engine = FakeEngine(
        result_for=lambda sql: (
            FakeResult(cursor=FakeCursor([("no plan here",)]))
            if sql == "SELECT id FROM items"
            else FakeResult()
        )
    )
    with pytest.raises(ExplainError) as info:
        collect(engine, "SELECT id FROM items", None)
    assert info.value.code == "explain_failed"
    assert "SET STATISTICS XML OFF" in engine.log and engine.log[-1] == "ROLLBACK"


def test_actual_plan_returns_the_xml_plan_and_restores_statistics():
    engine = FakeEngine(
        result_for=lambda sql: (
            FakeResult(cursor=FakeCursor([(XML,)]))
            if sql == "SELECT id FROM items"
            else FakeResult()
        )
    )
    plans = collect(engine, "SELECT id FROM items", None)
    assert plans[0][0] == XML
    assert engine.log[-3:] == ["SET STATISTICS XML OFF", "SET STATISTICS IO OFF", "ROLLBACK"]


def test_actual_plan_invalidates_when_statistics_cannot_be_switched_off():
    engine = FakeEngine(
        result_for=lambda sql: (
            FakeResult(cursor=None) if sql == "SELECT id FROM items" else FakeResult()
        ),
        fail_on={"SET STATISTICS XML OFF": RuntimeError("connection lost")},
    )
    with pytest.raises(RuntimeError, match="connection lost"):
        collect(engine, "SELECT id FROM items", None)
    assert "INVALIDATE" in engine.log


def test_a_null_permission_answer_is_unknown_not_missing():
    # a least-privilege login can get NULL from HAS_PERMS_BY_NAME: that is not a denial
    rows = [("alice", None, None, None, None, 3, 16)]
    report = probe_mssql(lambda sql, params: rows)
    assert report["capabilities"]["estimated_plan"]["status"] == "unknown"
    assert report["capabilities"]["object_definitions"]["status"] == "unknown"
    assert partial_visibility(report) is False


def test_partial_visibility_needs_a_confirmed_missing_grant():
    def report(**status):
        return {"capabilities": {k: {"status": v} for k, v in status.items()}}

    assert partial_visibility(None) is False
    assert partial_visibility(report(object_definitions="missing", index_usage="granted"))
    assert partial_visibility(report(index_usage="missing", object_definitions="granted"))
    assert not partial_visibility(report(object_definitions="unknown", index_usage="granted"))
    assert not partial_visibility(report(object_definitions="granted", index_usage="granted"))

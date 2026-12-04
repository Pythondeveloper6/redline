"""Read-only session metrics for load runs."""

import pytest

from redline_core.contrib import db_metrics


@pytest.mark.parametrize("source", [db_metrics.postgres_sessions, db_metrics.mysql_sessions])
def test_session_metrics_and_unavailable_monitor(source):
    assert source(lambda sql, params: [(3, 2, 125)]) == {
        "db_active_sessions": 3.0,
        "db_blocked_sessions": 2.0,
        "db_wait_ms": 125.0,
    }

    def denied(sql, params):
        raise PermissionError

    assert source(denied) == {}


def test_sql_server_monitor_requires_visible_sessions():
    def executor(sql, params):
        if "HAS_PERMS_BY_NAME" in sql:
            return [(0,)]
        pytest.fail("session view cannot be queried without visibility")

    assert db_metrics.mssql_sessions(executor) == {}

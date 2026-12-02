"""Run each read-only session monitor against the disposable Compose database."""

import os

import pytest
from live_database_helpers import isolated_engine

from redline_core.contrib import db_metrics
from redline_core.contrib.sqlalchemy import build_executor

pytestmark = pytest.mark.skipif(
    os.environ.get("REDLINE_TEST_COMPOSE") != "1",
    reason="Requires explicit disposable Compose integration environment",
)


@pytest.mark.parametrize(
    ("vendor", "source"),
    [
        ("postgres", db_metrics.postgres_sessions),
        ("mysql", db_metrics.mysql_sessions),
        ("mssql", db_metrics.mssql_sessions),
    ],
)
def test_session_metrics_query_runs_on_live_server(vendor, source, monkeypatch):
    if vendor == "mysql":
        # INNODB_TRX needs PROCESS, which the ordinary application login lacks.
        monkeypatch.setenv("REDLINE_TEST_MYSQL_DSN", os.environ["REDLINE_TEST_MYSQL_METRICS_DSN"])
    with isolated_engine(vendor) as (engine, _):
        values = source(build_executor(engine, engine.dialect.name, lambda: None))
    assert values.keys() == {"db_active_sessions", "db_blocked_sessions", "db_wait_ms"}
    assert values["db_active_sessions"] >= values["db_blocked_sessions"] >= 0
    assert values["db_wait_ms"] >= 0

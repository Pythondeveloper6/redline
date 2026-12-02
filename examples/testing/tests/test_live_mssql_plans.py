"""Qualify SQL Server plans and catalog advice against disposable Compose SQL Server."""

import os
import uuid
from contextlib import contextmanager

import pytest
from live_database_helpers import isolated_engine

from redline_core.contrib.sqlalchemy import build_executor
from redline_core.database_capabilities import partial_visibility, probe_mssql
from redline_core.explain import run_explain
from redline_core.index_advisor import unused_indexes

pytestmark = pytest.mark.skipif(
    os.environ.get("REDLINE_TEST_COMPOSE") != "1",
    reason="Requires explicit disposable Compose integration environment",
)


@contextmanager
def plan_logins(engine, table):
    from sqlalchemy import create_engine

    name = "redline_plan_" + uuid.uuid4().hex[:16]
    password = uuid.uuid4().hex + "Aa9!"
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE LOGIN [{name}] WITH PASSWORD = '{password}'")
        conn.exec_driver_sql(f"CREATE USER [{name}] FOR LOGIN [{name}]")
        conn.exec_driver_sql(f"GRANT SELECT ON dbo.[{table.name}] TO [{name}]")
    limited = create_engine(engine.url.set(username=name, password=password), hide_parameters=True)
    try:
        yield limited, name
    finally:
        limited.dispose()
        # ODBC can retain physical sessions after SQLAlchemy disposes its pool.
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            sessions = (
                conn.exec_driver_sql(
                    "SELECT session_id FROM sys.dm_exec_sessions WHERE login_name = ?", (name,)
                )
                .scalars()
                .all()
            )
            for session in sessions:
                conn.exec_driver_sql(f"KILL {int(session)}")
            conn.exec_driver_sql(f"DROP USER [{name}]")
            conn.exec_driver_sql(f"DROP LOGIN [{name}]")


def test_estimated_and_actual_plans_restore_pooled_connection():
    with isolated_engine("mssql", pool_size=1, max_overflow=0) as (engine, table):
        with engine.begin() as conn:
            conn.execute(table.insert().values(id=1))
        executor = build_executor(engine, "mssql", lambda: None)
        sql = f"SELECT id FROM dbo.[{table.name}] WHERE id = ?"
        for analyze in (False, True):
            result = run_explain(sql, [1], "mssql", executor, analyze=analyze, allow_analyze=True)
            assert result.tree
            assert result.analyzed is analyze
            assert executor("SELECT 1", None) == [(1,)]


def test_least_privilege_plan_errors_and_separate_plan_login(tmp_path):
    from redline_core.api import RedlineAPI
    from redline_core.conf import Settings
    from redline_core.model import Span, Trace
    from redline_core.storage import SQLiteStore

    with isolated_engine("mssql") as (engine, table), plan_logins(engine, table) as (limited, name):
        admin = build_executor(engine, "mssql", lambda: None)
        app = build_executor(limited, "mssql", lambda: None)
        assert all(c["status"] == "granted" for c in probe_mssql(admin)["capabilities"].values())
        report = probe_mssql(app)
        assert report["principal"] == name
        assert report["capabilities"]["estimated_plan"]["status"] == "missing"
        assert partial_visibility(report)
        assert report["capabilities"]["index_usage"]["grant"] == (
            f"GRANT VIEW SERVER PERFORMANCE STATE TO [{name}];"
        )

        sql = f"SELECT id FROM dbo.[{table.name}]"
        store = SQLiteStore(tmp_path / "plans.db", background=False)
        try:
            span = Span(
                "span",
                None,
                "sql",
                "SELECT",
                0,
                1,
                data={"sql": sql, "vendor": "mssql", "explainable": True},
            )
            store.save(Trace("trace", "fastapi", "GET", "/", spans=[span]))
            body = {"trace_id": "trace", "span_id": "span"}
            executor = lambda alias, vendor: app  # noqa: E731
            api = RedlineAPI(store, Settings(), explain_executor=executor)
            status, payload = api.dispatch("POST", "api/explain", body=body)
            assert (status, payload["error"]["code"]) == (403, "explain_permission")
            assert "SHOWPLAN" in payload["error"]["message"]

            settings = Settings(explain_url=engine.url.render_as_string(hide_password=False))
            api = RedlineAPI(store, settings, explain_executor=executor)
            actual_executor = api.explain_executor("default", "mssql")
            assert probe_mssql(actual_executor)["principal"] == probe_mssql(admin)["principal"]
            status, payload = api.dispatch("POST", "api/explain", body=body)
            assert status == 200 and payload["tree"]
        finally:
            store.close()


def test_unused_index_is_visible_to_advisor():
    from sqlalchemy import Index

    with isolated_engine("mssql") as (engine, table):
        index = Index("ix_redline_unused", table.c.id)
        index.create(engine)
        executor = build_executor(engine, "mssql", lambda: None)
        assert any(
            row["table"] == table.name and row["index"] == index.name
            for row in unused_indexes(executor, "mssql")
        )

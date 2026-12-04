"""Qualify SQL Server plans and catalog advice against disposable Compose SQL Server."""

import os
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from live_database_helpers import database_url, isolated_engine

from redline_core.contrib.sqlalchemy import build_executor
from redline_core.database_capabilities import partial_visibility, probe_mssql
from redline_core.explain import run_explain
from redline_core.index_advisor import advise, load_catalog, unused_indexes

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


@pytest.mark.parametrize("analyze", [False, True])
def test_estimated_and_actual_plans_restore_pooled_connection(analyze):
    with isolated_engine("mssql", pool_size=1, max_overflow=0) as (engine, table):
        with engine.begin() as conn:
            conn.execute(table.insert().values(id=1))
        executor = build_executor(engine, "mssql", lambda: None)
        sql = f"SELECT id FROM dbo.[{table.name}] WHERE id = ?"
        result = run_explain(sql, [1], "mssql", executor, analyze=analyze, allow_analyze=True)
        assert result.tree
        assert result.analyzed is analyze
        with engine.connect() as connection:
            with connection.connection.cursor() as cursor:
                cursor.execute(sql, (1,))
                assert list(map(tuple, cursor.fetchall())) == [(1,)]
                assert not cursor.messages  # no leaked STATISTICS IO messages
                assert not cursor.nextset()  # no leaked STATISTICS XML result set


@pytest.mark.asyncio
async def test_async_estimated_plan_with_a_parameter():
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine

    with isolated_engine("mssql") as (_, table):
        engine = create_async_engine(database_url("mssql", asynchronous=True), hide_parameters=True)
        try:
            loop = asyncio.get_running_loop()
            executor = build_executor(engine, "mssql", lambda: loop)
            sql = f"SELECT id FROM dbo.[{table.name}] WHERE id = ?"
            result = await asyncio.to_thread(run_explain, sql, [1], "mssql", executor)
            assert result.tree and not result.analyzed
            assert await asyncio.to_thread(executor, "SELECT 1", None) == [(1,)]
        finally:
            await engine.dispose()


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


def test_partial_catalog_lowers_confidence_and_missing_usage_is_classified():
    from sqlalchemy import create_engine

    with isolated_engine("mssql") as (engine, table), plan_logins(engine, table) as (limited, name):
        with engine.begin() as connection:
            connection.exec_driver_sql(f"ALTER TABLE dbo.[{table.name}] ADD sample_flag INT")
        admin = build_executor(engine, "mssql", lambda: None)
        app = build_executor(limited, "mssql", lambda: None)
        catalog = load_catalog("mssql", app)
        assert table.name in catalog.tables
        with isolated_engine("mssql") as (_, hidden):
            assert hidden.name not in load_catalog("mssql", app).tables
            assert hidden.name in load_catalog("mssql", admin).tables
        sql = f"SELECT id FROM {table.name} WHERE sample_flag = 1"
        workload = [
            SimpleNamespace(
                sql=sql,
                fingerprint=sql,
                count=20,
                total_ms=500.0,
                vendor="mssql",
                sample_trace_id=None,
            )
        ]
        full = advise(workload, executor_factory=lambda *_: admin, explain_top=0)
        partial = advise(workload, executor_factory=lambda *_: app, explain_top=0)
        assert full["candidates"][0]["confidence"] == "medium"
        assert partial["candidates"][0]["confidence"] == "low"
        assert partial["capabilities"]["principal"] == name
        assert partial["unused_error"]["code"] == "explain_permission"
        grant = partial["capabilities"]["capabilities"]["index_usage"]["grant"]
        assert grant in partial["unused_error"]["message"]
        master = create_engine(engine.url.set(database="master"), hide_parameters=True)
        try:
            with master.begin() as connection:
                connection.exec_driver_sql(grant)
        finally:
            master.dispose()
        assert probe_mssql(app)["capabilities"]["index_usage"]["status"] == "granted"
        assert isinstance(unused_indexes(app, "mssql"), list)

"""A SQLAlchemy engine and its raw DB-API driver can share a recorder."""

import os

import pytest
from live_database_helpers import isolated_engine

from redline_core import Recorder, Settings
from redline_core.contrib.dbapi import instrument_dbapi, uninstrument_dbapi
from redline_core.contrib.sqlalchemy import instrument_engine

pytestmark = pytest.mark.skipif(
    os.environ.get("REDLINE_TEST_COMPOSE") != "1",
    reason="Requires explicit disposable Compose integration environment",
)


@pytest.mark.parametrize("vendor", ["postgres", "mysql", "mssql"])
def test_engine_and_direct_driver_record_each_query_once(vendor):
    with isolated_engine(vendor) as (engine, _):
        driver = engine.dialect.dbapi
        args, kwargs = engine.dialect.create_connect_args(engine.url)
        recorder = Recorder(Settings(access="local", large_result_rows=2))
        assert instrument_dbapi(driver)
        instrument_engine(engine)
        try:
            # Reopen the engine's physical connection with the driver wrapper installed.
            engine.dispose()
            with engine.connect() as conn, recorder.recording(method="GET", path="/mixed"):
                assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1
                raw = driver.connect(*args, **kwargs)
                try:
                    cursor = raw.cursor()
                    if vendor == "mssql":
                        cursor.execute(
                            "SELECT CAST(? AS int), CAST(? AS int) UNION ALL SELECT NULL, 8",
                            None,
                            7,
                        )
                    else:
                        cursor.execute("SELECT %s, %s UNION ALL SELECT NULL, 8", (None, 7))
                    assert [tuple(row) for row in cursor.fetchall()] == [(None, 7), (None, 8)]
                    cursor.close()
                finally:
                    raw.close()
            spans = recorder.last_trace.sql_spans()
            assert len(spans) == 2
            (direct,) = [span for span in spans if span.data.get("source") == "raw_cursor"]
            assert "large_result" in recorder.last_trace.issue_kinds
            assert direct.data["rows"] == 2
            assert direct.data["fetch_s"] >= 0
        finally:
            uninstrument_dbapi(driver)

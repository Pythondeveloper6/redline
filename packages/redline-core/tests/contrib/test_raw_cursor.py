from __future__ import annotations

import sqlite3
import time
import types
from contextlib import closing
from sqlite3 import dbapi2

import pytest
from sqlalchemy import create_engine, text

from redline_core.contrib._rawcursor import RawCursor
from redline_core.contrib.dbapi import instrument_dbapi, uninstrument_dbapi
from redline_core.contrib.sqlalchemy import instrument_engine


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'raw.db'}")
    instrument_engine(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)"))
    return engine


def test_engine_and_raw_cursor_statements_are_both_recorded(tracer, tmp_path):
    engine = _engine(tmp_path)
    b = tracer.start()
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO t (name) VALUES (:n)"), {"n": "a"})
    raw = engine.raw_connection()
    cur = raw.cursor()
    cur.execute("SELECT * FROM t WHERE id = ?", (1,))
    assert cur.fetchall() == [(1, "a")]
    raw.close()
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert len(spans) == 2
    assert spans[0].data.get("source") != "raw_cursor"
    assert spans[1].data["source"] == "raw_cursor"
    assert spans[1].data["vendor"] == "sqlite"
    assert spans[1].callsite is not None
    assert spans[1].callsite.file.endswith("test_raw_cursor.py")
    engine.dispose()


def test_sqlalchemy_own_connections_are_not_double_recorded(tracer, tmp_path):
    engine = _engine(tmp_path)
    b = tracer.start()
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
        conn.execute(text("SELECT 2"))
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert len(spans) == 2
    assert all(s.data.get("source") != "raw_cursor" for s in spans)
    engine.dispose()


def test_executemany_is_one_span_with_a_batch_size(tracer, tmp_path):
    engine = _engine(tmp_path)
    b = tracer.start()
    raw = engine.raw_connection()
    cur = raw.cursor()
    cur.executemany("INSERT INTO t (name) VALUES (?)", [(f"n{i}",) for i in range(50)])
    raw.commit()
    raw.close()
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert len(spans) == 1
    assert spans[0].data["many"] is True
    assert spans[0].data["batch_size"] == 50
    engine.dispose()


def test_raw_cursor_error_is_reraised_and_counted(tracer, tmp_path):
    engine = _engine(tmp_path)
    b = tracer.start()
    raw = engine.raw_connection()
    try:
        raw.cursor().execute("SELECT * FROM missing_table")
    except sqlite3.OperationalError:
        pass
    else:  # pragma: no cover
        raise AssertionError("driver error must propagate unchanged")
    raw.close()
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert len(spans) == 1
    assert "error" in spans[0].data
    engine.dispose()


def test_no_trace_is_noop_and_proxy_forwards_attributes(tmp_path):
    engine = _engine(tmp_path)
    raw = engine.raw_connection()
    cur = raw.cursor()
    cur.execute("SELECT 1")
    assert cur.fetchone() == (1,)
    assert cur.description is not None
    assert list(raw.cursor().execute("SELECT 2")) == [(2,)]  # iteration is forwarded
    raw.close()
    engine.dispose()


def test_instrument_dbapi_records_direct_driver_use(tracer, tmp_path):
    module = types.SimpleNamespace(connect=sqlite3.connect, __name__="sqlite3")
    assert instrument_dbapi(module) is True
    assert instrument_dbapi(module) is True  # idempotent
    b = tracer.start()
    conn = module.connect(str(tmp_path / "d.db"))
    conn.execute("CREATE TABLE x (a INTEGER)")
    cur = conn.cursor()
    cur.executemany("INSERT INTO x VALUES (?)", [(1,), (2,), (3,)])
    cur.execute("SELECT a FROM x")
    assert len(cur.fetchall()) == 3
    conn.close()
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert len(spans) == 3
    assert {s.data["source"] for s in spans} == {"raw_cursor"}
    assert spans[0].data["vendor"] == "sqlite"
    uninstrument_dbapi(module)
    assert module.connect is sqlite3.connect


class _PositionalDriverCursor:
    """Driver whose execute takes parameters as positional arguments (DB-API style)."""

    def __init__(self):
        self.calls = []
        self.rowcount = -1

    def execute(self, sql, *params):
        self.calls.append((sql, params))
        return self

    def executemany(self, sql, *params):
        self.calls.append((sql, params))
        return self

    def callproc(self, name, *params):
        self.calls.append((name, params))
        return params


def test_none_parameter_is_forwarded_as_the_only_argument():
    driver = _PositionalDriverCursor()
    cur = RawCursor(driver, "sqlite", "default")
    cur.execute("INSERT INTO t VALUES (?)", None)
    assert driver.calls == [("INSERT INTO t VALUES (?)", (None,))]


def test_none_leading_parameter_is_forwarded_with_later_arguments():
    driver = _PositionalDriverCursor()
    cur = RawCursor(driver, "sqlite", "default")
    cur.execute("INSERT INTO t VALUES (?, ?)", None, 5)
    assert driver.calls == [("INSERT INTO t VALUES (?, ?)", (None, 5))]


def test_no_parameters_are_forwarded_as_no_parameters():
    driver = _PositionalDriverCursor()
    cur = RawCursor(driver, "sqlite", "default")
    cur.execute("SELECT 1")
    assert driver.calls == [("SELECT 1", ())]


def test_all_positional_parameters_are_forwarded_and_recorded(tracer):
    driver = _PositionalDriverCursor()
    cur = RawCursor(driver, "sqlite", "default")
    b = tracer.start()
    cur.execute("INSERT INTO t VALUES (?, ?)", 1, "x")
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert driver.calls == [("INSERT INTO t VALUES (?, ?)", (1, "x"))]
    assert spans[0].data["params"] == [1, "x"] or spans[0].data["params"] == (1, "x")


def test_keyword_arguments_are_forwarded_unchanged():
    class KwDriver(_PositionalDriverCursor):
        def execute(self, sql, parameters=None, *, timeout=None):
            self.calls.append((sql, parameters, timeout))
            return self

    driver = KwDriver()
    cur = RawCursor(driver, "sqlite", "default")
    cur.execute("SELECT ?", parameters=[1], timeout=3)
    assert driver.calls == [("SELECT ?", [1], 3)]


def test_callproc_forwards_none_parameter():
    driver = _PositionalDriverCursor()
    cur = RawCursor(driver, "sqlite", "default")
    cur.callproc("proc", None)
    assert driver.calls == [("proc", (None,))]


# SQLAlchemy's sqlite dialect connects through sqlite3.dbapi2, not the sqlite3 package attribute
def _statement_spans(tracer, builder):
    """SQL spans of the application's statements; the dialect's own PRAGMAs are not the subject."""
    return [
        s
        for s in tracer.finish(builder)
        if s.kind == "sql" and not s.name.upper().startswith("PRAGMA")
    ]


def _sqlite_driver_instrumented(engine_connections="skip"):
    instrument_dbapi(dbapi2, engine_connections=engine_connections)


def test_engine_and_direct_connections_on_one_driver_are_each_recorded_once(tracer, tmp_path):
    path = tmp_path / "both.db"
    _sqlite_driver_instrumented()
    try:
        engine = create_engine(f"sqlite:///{path}")
        instrument_engine(engine)
        b = tracer.start()
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)"))
        raw = dbapi2.connect(path)
        raw.execute("INSERT INTO t (name) VALUES ('a')")
        raw.commit()
        raw.close()
        spans = _statement_spans(tracer, b)
        assert len(spans) == 2
        assert sum(1 for s in spans if s.data.get("source") == "raw_cursor") == 1
        engine.dispose()
    finally:
        uninstrument_dbapi(dbapi2)


def test_record_mode_does_not_duplicate_engine_statements(tracer, tmp_path):
    path = tmp_path / "record.db"
    _sqlite_driver_instrumented(engine_connections="record")
    try:
        engine = create_engine(f"sqlite:///{path}")
        instrument_engine(engine)
        b = tracer.start()
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)"))
        spans = _statement_spans(tracer, b)
        assert len(spans) == 1
        assert spans[0].data.get("source") != "raw_cursor"
        engine.dispose()
    finally:
        uninstrument_dbapi(dbapi2)


async def test_record_mode_does_not_duplicate_async_engine_statements(tracer):
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine("sqlite+aiosqlite://")
    driver = engine.sync_engine.dialect.dbapi
    assert instrument_dbapi(driver, engine_connections="record")
    try:
        instrument_engine(engine)
        builder = tracer.start()
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
        (sql,) = _statement_spans(tracer, builder)
        assert sql.data.get("source") != "raw_cursor"
    finally:
        await engine.dispose()
        uninstrument_dbapi(driver)


def test_uninstrumented_engine_is_still_recorded_through_the_proxy(tracer, tmp_path):
    path = tmp_path / "bare.db"
    registered = _engine(tmp_path)
    _sqlite_driver_instrumented()
    try:
        engine = create_engine(f"sqlite:///{path}")
        b = tracer.start()
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)"))
        spans = _statement_spans(tracer, b)
        assert len(spans) == 1
        assert spans[0].data["source"] == "raw_cursor"
        engine.dispose()
    finally:
        registered.dispose()
        uninstrument_dbapi(dbapi2)


def _big_table(tmp_path, n):
    path = str(tmp_path / "big.db")
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE big (id INTEGER PRIMARY KEY)")
    raw.executemany("INSERT INTO big (id) VALUES (?)", [(i,) for i in range(n)])
    raw.commit()
    raw.close()
    return path


class _SlowFetchCursor:
    """Driver cursor whose fetchall takes ``delay`` seconds (a large or slow result)."""

    rowcount = -1

    def __init__(self, rows, delay=0.0):
        self._rows = rows
        self._delay = delay

    def execute(self, sql, params=None):
        return self

    def fetchall(self):
        time.sleep(self._delay)
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


def test_fetchall_sets_rows_and_fetch_time(tracer, tmp_path):
    from redline_core.contrib._rawcursor import RawCursor

    path = _big_table(tmp_path, 10000)
    raw = sqlite3.connect(path)
    b = tracer.start()
    cur = RawCursor(raw.cursor(), "sqlite", "default")
    cur.execute("SELECT id FROM big")
    assert len(cur.fetchall()) == 10000
    raw.close()
    (sql,) = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert sql.data["rows"] == 10000
    assert sql.data["fetch_s"] >= 0


def test_fetchval_capability_matches_driver():
    with closing(sqlite3.connect(":memory:")) as raw:
        cur = RawCursor(raw.cursor(), "sqlite", "default")
        assert not hasattr(cur, "fetchval")


def test_fetchval_does_not_count_an_ambiguous_none_as_a_row(tracer):
    class ScalarCursor(_SlowFetchCursor):
        def fetchval(self):
            return self._rows.pop(0) if self._rows else None

    b = tracer.start()
    cur = RawCursor(ScalarCursor([0, None]), "mssql", "default")
    cur.execute("SELECT amount FROM invoice")
    assert [cur.fetchval(), cur.fetchval(), cur.fetchval()] == [0, None, None]
    (sql,) = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert sql.data["rows"] == 1


def test_iteration_and_fetchone_count_rows(tracer, tmp_path):
    from redline_core.contrib._rawcursor import RawCursor

    path = _big_table(tmp_path, 10000)
    raw = sqlite3.connect(path)
    b = tracer.start()
    cur = RawCursor(raw.cursor(), "sqlite", "default")
    cur.execute("SELECT id FROM big")
    assert cur.fetchone() == (0,)
    assert len(cur.fetchmany(4)) == 4
    rest = sum(1 for _ in cur)
    assert rest == 9995
    raw.close()
    (sql,) = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert sql.data["rows"] == 10000


def test_fetch_time_is_covered_by_a_fetch_span(tracer):
    b = tracer.recorder.start_trace(framework="fastapi", method="GET", path="/")
    cur = RawCursor(_SlowFetchCursor([(1,), (2,)], delay=0.2), "sqlite", "default")
    cur.execute("SELECT 1")
    cur.fetchall()
    trace = tracer.recorder.finish_trace(b, status=200)
    (sql,) = [s for s in trace.spans if s.kind == "sql"]
    (fetch,) = [s for s in trace.spans if s.kind == "custom" and s.name == "fetch"]
    assert fetch.parent_id == sql.id
    assert fetch.duration_ms >= 150
    assert sql.data["fetch_s"] >= 0.15
    assert sql.data["rows"] == 2
    assert all(issue.kind != "unattributed_time" for issue in trace.issues)


def test_small_fetch_gets_no_child_span(tracer):
    from redline_core.contrib._rawcursor import RawCursor

    b = tracer.start()
    cur = RawCursor(_SlowFetchCursor([(1,)]), "sqlite", "default")
    cur.execute("SELECT 1")
    cur.fetchall()
    spans = tracer.finish(b)
    assert not [s for s in spans if s.kind == "custom"]
    assert [s.data["rows"] for s in spans if s.kind == "sql"] == [1]


def test_fetch_after_finished_trace_is_not_recorded(tracer):
    from redline_core.contrib._rawcursor import RawCursor

    b = tracer.start()
    cur = RawCursor(_SlowFetchCursor([(1,)]), "sqlite", "default")
    cur.execute("SELECT 1")
    spans = tracer.finish(b)
    cur.fetchall()
    (sql,) = [s for s in spans if s.kind == "sql"]
    assert sql.data.get("rows") is None


def test_engine_counting_cursor_still_counts(tracer, tmp_path):
    engine = _engine(tmp_path)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO t (name) VALUES ('a'), ('b'), ('c')"))
    b = tracer.start()
    with engine.connect() as conn:
        result = conn.execute(text("SELECT id FROM t ORDER BY id"))
        assert len(result.fetchall()) == 3
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert spans[-1].data["rows"] == 3
    engine.dispose()


_PG_DSN = __import__("os").environ.get("REDLINE_TEST_PG_DSN")


@pytest.fixture
def psycopg2_instrumented():
    psycopg2 = pytest.importorskip("psycopg2")
    if not _PG_DSN:
        pytest.skip("needs REDLINE_TEST_PG_DSN")
    yield psycopg2
    uninstrument_dbapi(psycopg2)


def test_psycopg2_connections_stay_real_driver_objects(tracer, psycopg2_instrumented):
    psycopg2 = psycopg2_instrumented
    from psycopg2 import extras, sql

    assert instrument_dbapi(psycopg2)
    b = tracer.start()
    with closing(psycopg2.connect(_PG_DSN)) as conn:
        extras.register_default_jsonb(conn)  # C type check on the connection
        assert sql.Identifier("t").as_string(conn) == '"t"'
        with conn.cursor() as cur:
            assert sql.Identifier("t").as_string(cur) == '"t"'
            cur.execute(sql.SQL("SELECT %s AS {}").format(sql.Identifier("n")), (1,))
            assert cur.fetchone() == (1,)
        with conn.cursor(cursor_factory=extras.RealDictCursor) as cur:
            cur.execute("SELECT 2 AS n")
            assert cur.fetchone() == {"n": 2}
    with closing(psycopg2.connect(_PG_DSN, connection_factory=extras.DictConnection)) as conn:
        cur = conn.cursor()
        cur.executemany("SELECT %s", [(1,), (2,)])
        cur.execute("SELECT 3 AS n")
        assert cur.fetchone()["n"] == 3  # the connection's own cursor default is kept
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert [s.data["source"] for s in spans] == ["raw_cursor"] * 4
    assert spans[0].data["vendor"] == "postgresql" and spans[0].data["rows"] == 1
    assert '"n"' in spans[0].data["sql"]  # a composed statement is recorded as its SQL text
    assert spans[2].data["batch_size"] == 2


@pytest.mark.parametrize("factory", [None, "DictCursor", "RealDictCursor"])
def test_psycopg2_fetches_set_rows_and_time(tracer, psycopg2_instrumented, factory):
    psycopg2 = psycopg2_instrumented
    from psycopg2 import extras

    assert instrument_dbapi(psycopg2)
    query = "SELECT generate_series(1, 5) AS n"
    kwargs = {"cursor_factory": getattr(extras, factory)} if factory else {}
    b = tracer.start()
    with closing(psycopg2.connect(_PG_DSN)) as conn:
        cur = conn.cursor(**kwargs)
        cur.execute(query)
        assert len([cur.fetchone(), *cur.fetchmany(2), *cur.fetchall()]) == 5
        cur.execute(query)
        assert len(list(cur)) == 5
        with conn.cursor("server_side", **kwargs) as named:  # rowcount is unknown here
            named.execute(query)
            assert len(named.fetchall()) == 5
    spans = [s for s in tracer.finish(b) if s.kind == "sql"]
    assert [s.data["rows"] for s in spans] == [5, 5, 5]
    assert all(s.data["fetch_s"] >= 0 for s in spans)


@pytest.mark.parametrize("mode", ["skip", "record"])
def test_psycopg2_engine_connections_keep_working(tracer, psycopg2_instrumented, mode):
    psycopg2 = psycopg2_instrumented
    assert instrument_dbapi(psycopg2, engine_connections=mode)
    engine = create_engine(_PG_DSN.replace("postgresql://", "postgresql+psycopg2://", 1))
    if mode == "record":
        instrument_engine(engine)
    try:
        b = tracer.start()
        with engine.connect() as conn:  # the dialect registers native types on connect
            assert conn.execute(text("SELECT '{\"a\": 1}'::jsonb")).scalar() == {"a": 1}
        spans = [s for s in tracer.finish(b) if s.kind == "sql"]
        assert len([s for s in spans if "jsonb" in s.data["sql"]]) == 1
    finally:
        engine.dispose()

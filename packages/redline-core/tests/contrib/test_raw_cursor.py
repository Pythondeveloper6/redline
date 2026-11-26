from __future__ import annotations

import gc
import sqlite3
import types
from sqlite3 import dbapi2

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


def test_uninstrumented_engine_is_still_recorded_through_the_proxy(tracer, tmp_path):
    path = tmp_path / "bare.db"
    # engines from earlier tests may still be alive; drop them so no engine is instrumented
    gc.collect()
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
        uninstrument_dbapi(dbapi2)

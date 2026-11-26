"""Recording proxies for DB-API connections and cursors used without an ORM engine.

Used by the SQLAlchemy integration (``Engine.raw_connection()``) and by
:func:`redline_core.contrib.dbapi.instrument_dbapi`. Spans carry ``source="raw_cursor"``.
Everything the proxies do not record is forwarded to the driver object untouched, and driver
errors propagate unchanged.
"""

from __future__ import annotations

import time
from typing import Any

from redline_core.recorder import current, record_query, record_span

__all__ = ["FetchCountingMixin", "RawConnection", "RawCursor", "wrap_connection"]

_perf = time.perf_counter
SOURCE = "raw_cursor"
#: Fetch time below this is not worth a child span; ``fetch_s`` on the statement still records it.
FETCH_SPAN_MIN_S = 0.005


class FetchCountingMixin:
    """Fetch methods that count rows and time each driver call.

    Subclasses provide ``_cursor`` (the driver cursor) and ``_on_fetch(rows, seconds, started)``;
    ``_fetch_active()`` returns False when nothing is recording, so the driver is called
    directly with no timing work. Iteration is counted per row.
    """

    __slots__ = ()

    def _fetch_active(self) -> bool:
        return True

    def _on_fetch(self, rows: int, seconds: float, started: float) -> None:
        raise NotImplementedError

    def fetchone(self) -> Any:
        if not self._fetch_active():
            return self._cursor.fetchone()
        start = _perf()
        row = self._cursor.fetchone()
        self._on_fetch(0 if row is None else 1, _perf() - start, start)
        return row

    def fetchmany(self, *args: Any, **kw: Any) -> Any:
        if not self._fetch_active():
            return self._cursor.fetchmany(*args, **kw)
        start = _perf()
        rows = self._cursor.fetchmany(*args, **kw)
        self._on_fetch(_row_count(rows), _perf() - start, start)
        return rows

    def fetchall(self) -> Any:
        if not self._fetch_active():
            return self._cursor.fetchall()
        start = _perf()
        rows = self._cursor.fetchall()
        self._on_fetch(_row_count(rows), _perf() - start, start)
        return rows

    def __iter__(self) -> Any:
        if not self._fetch_active():
            return iter(self._cursor)
        return self._iterate()

    def _iterate(self) -> Any:
        iterator = iter(self._cursor)
        while True:
            start = _perf()
            try:
                row = next(iterator)
            except StopIteration:
                self._on_fetch(0, _perf() - start, start)
                return
            self._on_fetch(1, _perf() - start, start)
            yield row

    def __next__(self) -> Any:
        start = _perf()
        try:
            row = next(self._cursor)
        except StopIteration:
            self._on_fetch(0, _perf() - start, start)
            raise
        self._on_fetch(1, _perf() - start, start)
        return row


def _row_count(rows: Any) -> int:
    try:
        return len(rows)
    except TypeError:
        return 0


class _FetchTally:
    """Running fetch totals of one statement, kept on the cursor proxy."""

    __slots__ = ("child", "first_start", "rows", "seconds", "span")

    def __init__(self, span: Any, started: float) -> None:
        self.span = span
        self.first_start = started
        self.rows = 0
        self.seconds = 0.0
        self.child: Any = None


def _note_fetch(tally: _FetchTally, span: Any, rows: int, seconds: float) -> None:
    tally.rows += rows
    tally.seconds += seconds
    span.data["rows"] = tally.rows
    span.data["fetch_s"] = round(tally.seconds, 6)
    if tally.child is not None:
        tally.child.duration_ms = round(tally.seconds * 1000.0, 3)
        tally.child.data["rows"] = tally.rows
    elif tally.seconds >= FETCH_SPAN_MIN_S:
        tally.child = record_span(
            "custom",
            "fetch",
            tally.first_start,
            tally.seconds,
            {"source": SOURCE, "rows": tally.rows},
            capture_callsite=False,
            callsite=span.callsite,
        )


def _text(query: Any) -> str:
    if isinstance(query, str):
        return query
    if isinstance(query, bytes):
        return query.decode("utf-8", "replace")
    try:  # psycopg.sql.Composable
        return str(query.as_string(None))
    except Exception:
        return str(query)


def _batch_size(params: Any) -> int | None:
    try:
        return len(params)
    except Exception:
        return None


def _record(
    cursor: Any,
    vendor: str,
    alias: str,
    sql: str,
    params: Any,
    start: float,
    *,
    many: bool,
    error: BaseException | None,
) -> Any:
    builder = current()
    if builder is None or builder.finished:
        return None
    try:
        rows = cursor.rowcount
    except Exception:
        rows = None
    span = record_query(
        sql,
        params,
        start=start,
        duration=_perf() - start,
        db_alias=alias,
        vendor=vendor,
        rows=rows if isinstance(rows, int) and rows >= 0 else None,
        many=many,
        honor_ignore=error is None,
    )
    if span is None:
        return None
    span.data["source"] = SOURCE
    if many:
        span.data["batch_size"] = _batch_size(params)
    if error is not None:
        builder.sql_errors += 1
        span.data["error"] = {"type": type(error).__name__, "message": "[not captured]"}
        span.data["explainable"] = False
    return span


class RawCursor(FetchCountingMixin):
    """Cursor proxy that records ``execute``, ``executemany``, ``callproc`` and the fetches.

    Fetch time and rows read are written to the last statement's span (``fetch_s`` and
    ``rows``) and, once the fetching is slow enough, to one ``custom`` child span ``fetch``.
    """

    __slots__ = ("_alias", "_cursor", "_last", "_tally", "_vendor")

    def __init__(self, cursor: Any, vendor: str, alias: str) -> None:
        object.__setattr__(self, "_cursor", cursor)
        object.__setattr__(self, "_vendor", vendor)
        object.__setattr__(self, "_alias", alias)
        object.__setattr__(self, "_last", None)
        object.__setattr__(self, "_tally", None)

    def __getattr__(self, name: str) -> Any:
        if name == "fetchval":  # single-value helper: one row when present
            return self._counted_fetchval
        return getattr(self._cursor, name)

    def _counted_fetchval(self, *args: Any, **kw: Any) -> Any:
        if not self._fetch_active():
            return self._cursor.fetchval(*args, **kw)
        start = _perf()
        value = self._cursor.fetchval(*args, **kw)
        self._on_fetch(1, _perf() - start, start)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        if name in RawCursor.__slots__:
            object.__setattr__(self, name, value)
        else:
            setattr(self._cursor, name, value)

    def _fetch_active(self) -> bool:
        return self._last is not None

    def _on_fetch(self, rows: int, seconds: float, started: float) -> None:
        span = self._last
        if span is None:
            return
        try:
            builder = current()
            if builder is None or builder.finished:
                return
            tally = self._tally
            if tally is None or tally.span is not span:
                tally = _FetchTally(span, started)
                object.__setattr__(self, "_tally", tally)
            _note_fetch(tally, span, rows, seconds)
        except Exception:  # recording must never break the application's fetch
            pass

    def __enter__(self) -> Any:
        result = self._cursor.__enter__()
        return self if result is self._cursor else result

    def __exit__(self, *exc: Any) -> Any:
        return self._cursor.__exit__(*exc)

    def _run(self, method: str, sql: Any, params: Any, args: tuple, kw: dict, many: bool) -> Any:
        call = getattr(self._cursor, method)
        has_params = params is not _MISSING
        if current() is None:
            return call(sql, params, *args, **kw) if has_params else call(sql, *args, **kw)
        start = _perf()
        error: BaseException | None = None
        try:
            return call(sql, params, *args, **kw) if has_params else call(sql, *args, **kw)
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                span = _record(
                    self._cursor,
                    self._vendor,
                    self._alias,
                    _text(sql),
                    None if not has_params else params,
                    start,
                    many=many,
                    error=error,
                )
                object.__setattr__(self, "_last", span)
            except Exception:  # recording must never break the application's query
                pass

    def execute(self, sql: Any, params: Any = None, *args: Any, **kw: Any) -> Any:
        result = self._run(
            "execute", sql, params if params is not None else _MISSING, args, kw, False
        )
        return self if result is self._cursor else result

    def executemany(self, sql: Any, params: Any, *args: Any, **kw: Any) -> Any:
        result = self._run("executemany", sql, params, args, kw, True)
        return self if result is self._cursor else result

    def callproc(self, name: str, params: Any = None, *args: Any, **kw: Any) -> Any:
        call = self._cursor.callproc
        if current() is None:
            return call(name, params, *args, **kw) if params is not None else call(name)
        start = _perf()
        error: BaseException | None = None
        try:
            return call(name, params, *args, **kw) if params is not None else call(name)
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                span = _record(
                    self._cursor,
                    self._vendor,
                    self._alias,
                    f"CALL {name}",
                    params,
                    start,
                    many=False,
                    error=error,
                )
                object.__setattr__(self, "_last", span)
            except Exception:
                pass

    def nextset(self) -> Any:
        """Time spent advancing to the next result set is added to the last span."""
        start = _perf()
        try:
            return self._cursor.nextset()
        finally:
            span = self._last
            if span is not None:
                try:
                    span.data["nextset_s"] = round(
                        float(span.data.get("nextset_s") or 0.0) + (_perf() - start), 6
                    )
                except Exception:
                    pass


class _Missing:
    __slots__ = ()


_MISSING: Any = _Missing()


class RawConnection:
    """Connection proxy whose ``cursor()`` (and ``execute`` shortcuts) record statements."""

    __slots__ = ("_alias", "_conn", "_vendor")

    def __init__(self, conn: Any, vendor: str, alias: str) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_vendor", vendor)
        object.__setattr__(self, "_alias", alias)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._conn, name)
        if name in ("execute", "executemany"):  # sqlite3-style connection shortcuts
            return self._shortcut(name)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        if name in RawConnection.__slots__:
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)

    def _wrap(self, cursor: Any) -> Any:
        return RawCursor(cursor, self._vendor, self._alias)

    def cursor(self, *args: Any, **kw: Any) -> Any:
        return self._wrap(self._conn.cursor(*args, **kw))

    def _shortcut(self, name: str) -> Any:
        def run(sql: Any, *args: Any, **kw: Any) -> Any:
            cursor = self._wrap(self._conn.cursor())
            getattr(cursor, name)(sql, *args, **kw)
            return cursor

        return run

    def __enter__(self) -> Any:
        result = self._conn.__enter__()
        return self if result is self._conn else result

    def __exit__(self, *exc: Any) -> Any:
        return self._conn.__exit__(*exc)


def wrap_connection(conn: Any, vendor: str, alias: str = "default") -> Any:
    """Return ``conn`` unchanged when already wrapped, else a recording proxy."""
    if isinstance(conn, RawConnection):
        return conn
    return RawConnection(conn, vendor, alias)

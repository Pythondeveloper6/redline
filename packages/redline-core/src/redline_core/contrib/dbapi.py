"""SQL sent through a raw DB-API driver, with no SQLAlchemy engine, as ``sql`` spans.

Call :func:`instrument_dbapi` once at startup with the driver module (``sqlite3``,
``psycopg2``, ``pymysql`` ...). It replaces the module's ``connect`` with a function that
returns a recording connection proxy; ``execute``, ``executemany`` and ``callproc`` become
spans with ``source="raw_cursor"``. Opt-in and reversible with :func:`uninstrument_dbapi`.
psycopg2 gets recording subclasses of its own connection and cursor classes instead of a
proxy, because its C functions accept only real driver objects.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from redline_core.recorder import current

from ._callers import engine_connecting, engine_executing, opened_by_django, opened_by_sqlalchemy
from ._rawcursor import RawCursor, _record, _row_count, _text, wrap_connection

__all__ = ["instrument_dbapi", "uninstrument_dbapi"]

_ENGINE_MODES = ("skip", "record")

_ORIGINAL = "_redline_original_connect"

_VENDORS = (
    ("sqlite", "sqlite"),
    ("psycopg", "postgresql"),
    ("pg8000", "postgresql"),
    ("mysql", "mysql"),
    ("pymysql", "mysql"),
    ("MySQLdb", "mysql"),
    ("pyodbc", "mssql"),
    ("pymssql", "mssql"),
    ("oracledb", "oracle"),
    ("cx_Oracle", "oracle"),
)


def _vendor_of(module: Any) -> str:
    from redline_core.vendors import get_vendor

    name = str(getattr(module, "__name__", ""))
    for prefix, vendor in _VENDORS:
        if name.startswith(prefix):
            return get_vendor(vendor).name
    return "other"


def instrument_dbapi(
    module: Any,
    alias: str = "default",
    engine_connections: str = "skip",
    *,
    _auto: bool = False,
) -> bool:
    """Wrap ``module.connect`` so connections record their cursor statements. Idempotent.

    ``engine_connections`` says what to do with connections that SQLAlchemy opens on this
    driver. ``"skip"`` (default) leaves them unwrapped when that engine is instrumented, because
    the engine events already record their statements. ``"record"`` wraps them anyway; the
    cursor proxy then stays quiet during engine statements, so nothing is recorded twice.
    Django backend connections are left native for Django's execute wrapper and driver setup.
    """
    if engine_connections not in _ENGINE_MODES:
        raise ValueError(f"engine_connections must be one of {_ENGINE_MODES}")
    if getattr(module, _ORIGINAL, None) is not None:
        return True
    original = module.connect
    vendor = _vendor_of(module)
    driver = getattr(module, "__name__", "")
    warned_engine = False

    def connect(*args: Any, **kwargs: Any) -> Any:
        nonlocal warned_engine
        if opened_by_django():
            return original(*args, **kwargs)
        if engine_connections == "skip" and opened_by_sqlalchemy():
            if engine_connecting.get() or (_auto and driver == "psycopg2"):
                # The psycopg2 dialect uses native type registration on the connection.
                return original(*args, **kwargs)
            if not warned_engine:
                warned_engine = True
                logging.getLogger("redline").warning(
                    "Redline is recording SQLAlchemy queries through the %s driver. "
                    "Call instrument_engine() for engine-level capture.",
                    driver,
                )
        if driver == "psycopg2":
            return _psycopg2_connect(original, args, kwargs, alias)
        return wrap_connection(original(*args, **kwargs), vendor, alias)

    try:
        setattr(module, _ORIGINAL, original)
        module.connect = connect
    except (AttributeError, TypeError):
        return False
    return True


# psycopg2's C functions (register_type, sql.Composable.as_string, extras.register_*) reject
# proxies, so its connections and cursors are recording subclasses of the driver's own types.
_psycopg2_classes: dict[tuple[type, type], type] = {}
_psycopg2_recording: tuple[type, type] | None = None


def _psycopg2_subclass(cls: type, recording: type) -> type:
    """``cls`` with ``recording`` next to the driver base, so ``cls``'s own overrides (a
    ``DictConnection`` default, a ``RealDictCursor`` row factory) still run first."""
    if issubclass(recording, cls):  # the driver's base class itself
        return recording
    if issubclass(cls, recording):
        return cls
    key = (cls, recording)
    if key not in _psycopg2_classes:
        try:
            _psycopg2_classes[key] = type(f"Redline{cls.__name__}", (cls, recording), {})
        except TypeError:  # an unusual class layout: keep the driver's own class, unrecorded
            _psycopg2_classes[key] = cls
    return _psycopg2_classes[key]


def _psycopg2_types() -> tuple[type, type]:
    global _psycopg2_recording
    if _psycopg2_recording is not None:
        return _psycopg2_recording
    from psycopg2 import extensions

    class RecordingCursor(extensions.cursor):  # type: ignore[misc]
        # Fetch counting is the proxy cursor's. Iteration over a named (server-side) cursor
        # fetches in C batches and is not counted.
        _last = _tally = _trace_id = None
        _on_fetch = RawCursor._on_fetch
        _set_last_span = RawCursor._set_last_span

        def _fetched(self, method: Any, count: Any, *args: Any, **kwargs: Any) -> Any:
            if self._last is None:
                return method(*args, **kwargs)
            start = time.perf_counter()
            result = method(*args, **kwargs)
            self._on_fetch(count(result), time.perf_counter() - start, start)
            return result

        def fetchone(self) -> Any:
            return self._fetched(super().fetchone, lambda row: 0 if row is None else 1)

        def fetchmany(self, *args: Any, **kwargs: Any) -> Any:
            return self._fetched(super().fetchmany, _row_count, *args, **kwargs)

        def fetchall(self) -> Any:
            return self._fetched(super().fetchall, _row_count)

        def __iter__(self) -> Any:  # psycopg2's own iteration does not call fetchone()
            if self.name is not None or self._last is None:
                return super().__iter__()
            fetch = super().fetchone
            return iter(lambda: self._fetched(fetch, lambda row: int(row is not None)), None)

        def _recorded(self, method: Any, sql: Any, params: Any, many: bool) -> Any:
            if self._last is not None:
                self._set_last_span(None)
            if current() is None or engine_executing.get():
                return method(sql, params)
            start = time.perf_counter()
            error: BaseException | None = None
            try:
                return method(sql, params)
            except BaseException as exc:
                error = exc
                raise
            finally:
                try:
                    alias = getattr(self.connection, "_redline_alias", "default")
                    if hasattr(sql, "as_string"):  # psycopg2.sql.Composable needs a context
                        sql = sql.as_string(self)
                    span = _record(
                        self, "postgresql", alias, _text(sql), params, start, many=many, error=error
                    )
                    self._set_last_span(span)
                except Exception:  # recording must never break the application's query
                    pass

        def execute(self, query: Any, vars: Any = None) -> Any:
            return self._recorded(super().execute, query, vars, False)

        def executemany(self, query: Any, vars_list: Any) -> Any:
            return self._recorded(super().executemany, query, vars_list, True)

        def callproc(self, procname: Any, parameters: Any = None) -> Any:
            return self._recorded(
                lambda _sql, p: super(RecordingCursor, self).callproc(procname, p),
                f"CALL {procname}",
                parameters,
                False,
            )

    class RecordingConnection(extensions.connection):  # type: ignore[misc]
        def cursor(self, *args: Any, **kwargs: Any) -> Any:
            if len(args) > 1:  # cursor(name, cursor_factory, ...)
                args = (
                    args[0],
                    _psycopg2_subclass(args[1] or extensions.cursor, RecordingCursor),
                    *args[2:],
                )
            else:
                factory = kwargs.get("cursor_factory") or self.cursor_factory
                kwargs["cursor_factory"] = _psycopg2_subclass(
                    factory or extensions.cursor, RecordingCursor
                )
            return super().cursor(*args, **kwargs)

    _psycopg2_recording = (RecordingConnection, RecordingCursor)
    return _psycopg2_recording


def _psycopg2_connect(original: Any, args: tuple, kwargs: dict, alias: str) -> Any:
    if len(args) > 1:  # connection_factory passed positionally: leave the call untouched
        return original(*args, **kwargs)
    from psycopg2 import extensions

    recording = _psycopg2_types()[0]
    factory = kwargs.get("connection_factory") or extensions.connection
    kwargs = {**kwargs, "connection_factory": _psycopg2_subclass(factory, recording)}
    conn = original(*args, **kwargs)
    conn._redline_alias = alias
    return conn


def uninstrument_dbapi(module: Any) -> None:
    """Undo :func:`instrument_dbapi` for ``module``."""
    original = getattr(module, _ORIGINAL, None)
    if original is not None:
        module.connect = original
        delattr(module, _ORIGINAL)

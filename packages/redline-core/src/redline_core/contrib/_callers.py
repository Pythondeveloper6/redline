"""Caller checks shared by the SQLAlchemy and DB-API instrumentation.

SQLAlchemy opens its own driver connections and runs its own statements. Those statements
are already recorded by the engine events, so the DB-API layer must not record them again.
"""

from __future__ import annotations

import sys
from contextvars import ContextVar
from typing import Any

__all__ = [
    "called_by_sqlalchemy",
    "engine_connecting",
    "engine_executing",
    "opened_by_django",
    "opened_by_sqlalchemy",
]

#: True while an instrumented engine is executing a statement on this context. The cursor
#: proxy checks it so a statement is recorded once, by the engine events.
engine_executing: ContextVar[bool] = ContextVar("redline_engine_executing", default=False)
engine_connecting: ContextVar[bool] = ContextVar("redline_engine_connecting", default=False)

_DEPTH_LIMIT = 6


def _is_module_frame(frame: Any, root: str) -> bool:
    name = frame.f_globals.get("__name__", "") if frame is not None else ""
    return name == root or name.startswith(root + ".")


def called_by_sqlalchemy(frame: Any) -> bool:
    """True when ``frame`` belongs to SQLAlchemy itself (its own events already record it)."""
    return _is_module_frame(frame, "sqlalchemy")


def opened_by_sqlalchemy(depth_limit: int = _DEPTH_LIMIT) -> bool:
    """True when a SQLAlchemy frame is among the callers of the current ``connect`` wrapper.

    Call it from the wrapper. The search climbs at most ``depth_limit`` caller frames.
    """
    return _opened_by("sqlalchemy", depth_limit)


def opened_by_django() -> bool:
    """True when Django's database backend opens the connection."""
    return _opened_by("django.db.backends", _DEPTH_LIMIT)


def _opened_by(root: str, depth_limit: int) -> bool:
    try:
        frame = sys._getframe(3)
    except ValueError:
        return False
    for _ in range(depth_limit):
        if frame is None:
            return False
        if _is_module_frame(frame, root):
            return True
        frame = frame.f_back
    return False

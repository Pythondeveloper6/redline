"""Caller checks shared by the SQLAlchemy and DB-API instrumentation.

SQLAlchemy opens its own driver connections and runs its own statements. Those statements
are already recorded by the engine events, so the DB-API layer must not record them again.
"""

from __future__ import annotations

import sys
from contextvars import ContextVar
from typing import Any

__all__ = ["called_by_sqlalchemy", "engine_executing", "opened_by_sqlalchemy"]

#: True while an instrumented engine is executing a statement on this context. The cursor
#: proxy checks it so a statement is recorded once, by the engine events.
engine_executing: ContextVar[bool] = ContextVar("redline_engine_executing", default=False)

_DEPTH_LIMIT = 6


def _is_sqlalchemy_frame(frame: Any) -> bool:
    name = frame.f_globals.get("__name__", "") if frame is not None else ""
    return name == "sqlalchemy" or name.startswith("sqlalchemy.")


def called_by_sqlalchemy(frame: Any) -> bool:
    """True when ``frame`` belongs to SQLAlchemy itself (its own events already record it)."""
    return _is_sqlalchemy_frame(frame)


def opened_by_sqlalchemy(depth_limit: int = _DEPTH_LIMIT) -> bool:
    """True when a SQLAlchemy frame is among the callers of the current ``connect`` wrapper.

    Call it from the wrapper: frame 0 is this function, frame 1 the wrapper, so the search
    starts at the wrapper's caller and climbs at most ``depth_limit`` frames.
    """
    try:
        frame = sys._getframe(2)
    except ValueError:
        return False
    for _ in range(depth_limit):
        if frame is None:
            return False
        if _is_sqlalchemy_frame(frame):
            return True
        frame = frame.f_back
    return False

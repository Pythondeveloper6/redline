"""pymongo collection calls as spans (document database).

Call :func:`instrument_pymongo` once at startup. Each ``Collection`` write, count and
``find_one`` call becomes one ``custom`` span with ``client="mongodb"``, the operation, the
``database.collection`` target and, on failure, the exception class. A ``find()`` cursor
fetches lazily, so its network batches (``Cursor._refresh``) are recorded as ``find``
spans instead of the cursor's construction. Aggregation (``aggregate``,
``aggregate_raw_batches``) and ``list_indexes`` return command cursors: the call is one span,
and each further batch fetched from the server is a span named after the call that created
the cursor. Database commands (``Database.command``) are named by their first key only.
Filters, pipelines, documents and results are never captured. Built on
:func:`redline_core.extending.instrument_client_method`; pymongo is imported only when this
function runs.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from redline_core.extending import instrument_client_method

__all__ = ["instrument_pymongo", "uninstrument_pymongo"]

_originals: dict[str, Any] = {}
#: Names this integration lists that the installed library does not have (reported as partial).
_missing: list[str] = []
_COLLECTION_OPS = (
    "insert_one",
    "insert_many",
    "update_one",
    "update_many",
    "replace_one",
    "delete_one",
    "delete_many",
    "bulk_write",
    "find_one",
    "find_one_and_update",
    "find_one_and_replace",
    "find_one_and_delete",
    "count_documents",
    "estimated_document_count",
    "distinct",
    "create_index",
    "aggregate",
    "aggregate_raw_batches",
    "list_indexes",
    "drop",
    "rename",
)
#: Collection calls that return a command cursor; their batches take the same operation name.
_CURSOR_OPS = frozenset({"aggregate", "aggregate_raw_batches", "list_indexes"})


def _collection_name(self: Any, args: Any, kwargs: Any) -> str | None:
    name = getattr(self, "full_name", None)
    return name if isinstance(name, str) else None


def _cursor_target(self: Any, args: Any, kwargs: Any) -> str | None:
    return _collection_name(getattr(self, "collection", None), args, kwargs)


def _command_cursor_target(self: Any, args: Any, kwargs: Any) -> str | None:
    return getattr(self, "_redline_target", None) or _collection_name(
        getattr(self, "_collection", None), args, kwargs
    )


def _command_cursor_op(self: Any, args: Any, kwargs: Any) -> str:
    origin = getattr(self, "_redline_op", None)
    return origin if isinstance(origin, str) and origin else "command_cursor"


def _tag_cursor(op: str, command_cursor: type) -> Any:
    """An ``after`` hook that names a returned command cursor after the call that made it."""

    def tag(self: Any, args: Any, kwargs: Any, result: Any) -> None:
        if isinstance(result, command_cursor):
            result._redline_op = op
            result._redline_target = _collection_name(self, args, kwargs)

    return tag


def _database_target(self: Any, args: Any, kwargs: Any) -> str | None:
    name = getattr(self, "name", None)
    return name if isinstance(name, str) else None


def _command_name(self: Any, args: Any, kwargs: Any) -> str | None:
    """The command's name: its first key (or the string itself). Values are never read."""
    command = args[0] if args else kwargs.get("command")
    if isinstance(command, str):
        return command or None
    if isinstance(command, Mapping) and command:
        first = next(iter(command))
        return first if isinstance(first, str) and first else None
    return None


def instrument_pymongo() -> bool:
    """Patch pymongo's collections, cursors, command cursors and databases.

    ``False`` if pymongo is missing.
    """
    if _originals:
        return True
    try:
        from pymongo.collection import Collection
        from pymongo.command_cursor import CommandCursor
        from pymongo.cursor import Cursor
        from pymongo.database import Database
    except ImportError:
        return False
    _missing.clear()
    for op in _COLLECTION_OPS:
        if hasattr(Collection, op):
            _originals[f"collection.{op}"] = instrument_client_method(
                Collection,
                op,
                client="mongodb",
                operation=op,
                target=_collection_name,
                after=_tag_cursor(op, CommandCursor) if op in _CURSOR_OPS else None,
            )
        else:
            _missing.append(f"Collection.{op}")
    if hasattr(Cursor, "_refresh"):
        _originals["cursor._refresh"] = instrument_client_method(
            Cursor, "_refresh", client="mongodb", operation="find", target=_cursor_target
        )
    else:
        _missing.append("Cursor._refresh")
    send_method = "_send_message"
    if not hasattr(CommandCursor, send_method):
        send_method = "_CommandCursor__send_message"  # PyMongo 4.6
    if hasattr(CommandCursor, send_method):
        # one getMore round trip per span; _refresh can return without one, so wrap the send
        _originals[f"command_cursor.{send_method}"] = instrument_client_method(
            CommandCursor,
            send_method,
            client="mongodb",
            operation=_command_cursor_op,
            target=_command_cursor_target,
        )
    else:
        _missing.append("CommandCursor._send_message")
    if hasattr(Database, "command"):
        _originals["database.command"] = instrument_client_method(
            Database,
            "command",
            client="mongodb",
            operation=_command_name,
            target=_database_target,
        )
    return True


def uninstrument_pymongo() -> None:
    """Undo :func:`instrument_pymongo`."""
    for restore in list(_originals.values()):
        restore()
    _originals.clear()


_motor_originals: dict[str, Any] = {}
#: The collection calls that motor awaits. ``aggregate`` and ``list_indexes`` are not among
#: them: motor returns their cursor at once, without a round trip.
_MOTOR_OPS = tuple(op for op in _COLLECTION_OPS if op not in _CURSOR_OPS)


def _motor_target(self: Any, args: Any, kwargs: Any) -> str | None:
    name = getattr(self, "full_name", None)
    return name if isinstance(name, str) else None


def instrument_motor() -> bool:
    """Patch motor's ``AsyncIOMotorCollection`` (the asyncio driver for MongoDB).

    Each awaited collection call is one ``custom`` span (``client="mongodb"``) that lasts until
    its result arrives. Cursor batches are not separate spans. ``False`` if motor is missing.

    Motor runs each call in a worker thread. With :func:`~redline_core.contrib.threads.
    instrument_threads` on, pymongo's own spans from that thread appear too, so a motor
    application should use one of the two integrations for the same calls.
    """
    if _motor_originals:
        return True
    try:
        from motor.motor_asyncio import AsyncIOMotorCollection
    except ImportError:
        return False
    for op in _MOTOR_OPS:
        if hasattr(AsyncIOMotorCollection, op):
            _motor_originals[f"motor.collection.{op}"] = instrument_client_method(
                AsyncIOMotorCollection,
                op,
                client="mongodb",
                operation=op,
                target=_motor_target,
            )
    return True


def uninstrument_motor() -> None:
    """Undo :func:`instrument_motor`."""
    for restore in list(_motor_originals.values()):
        restore()
    _motor_originals.clear()

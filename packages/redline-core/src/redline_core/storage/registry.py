"""Store backends by URL scheme.

The built-in backends are a file path (SQLite) and ``postgresql://`` (PostgreSQL). A third-party
backend is a package that registers an entry point in the ``redline.stores`` group::

    [project.entry-points."redline.stores"]
    mydb = "redline_mydb:open_store"

Its ``open_store(url, settings)`` is called for ``mydb://...`` URLs and returns an object that
satisfies :class:`~redline_core.storage.base.Store` (and, for load runs,
:func:`~redline_core.load.sinks.store_supports_runs`).
"""

from __future__ import annotations

from typing import Any

__all__ = ["GROUP", "StoreBackendError", "is_store_url", "open_store", "plugin_schemes"]

GROUP = "redline.stores"
_POSTGRES = ("postgresql", "postgres")


class StoreBackendError(RuntimeError):
    """No store backend is registered for the URL's scheme."""


def _entry_points() -> list[Any]:
    from importlib.metadata import entry_points

    return list(entry_points(group=GROUP))


def scheme_of(url: Any) -> str | None:
    """The lower-cased scheme of ``url`` (``mydb`` for ``mydb://x``), or ``None`` for a path."""
    if not isinstance(url, str):
        return None
    scheme, sep, _ = url.strip().partition("://")
    return scheme.lower() if sep and scheme else None


def plugin_schemes() -> list[str]:
    """The schemes of the installed third-party store backends, sorted."""
    return sorted({ep.name.lower() for ep in _entry_points()})


def is_store_url(url: Any) -> bool:
    """Whether ``url`` names a shared store: ``postgresql://`` or an installed backend."""
    scheme = scheme_of(url)
    return scheme is not None and (scheme in _POSTGRES or scheme in plugin_schemes())


def open_store(url: str, settings: Any = None, **kwargs: Any) -> Any:
    """Open the store ``url`` names: a file path (SQLite), ``postgresql://``, or the backend
    registered for its scheme (called as ``open_store(url, settings)``).

    Raises :class:`StoreBackendError` when no backend is registered for the scheme.
    """
    scheme = scheme_of(url)
    if scheme is None:
        from . import SQLiteStore

        return SQLiteStore(url, **kwargs)
    if scheme in _POSTGRES:
        from .postgres import PostgresStore

        return PostgresStore(url, **kwargs)
    for ep in _entry_points():
        if ep.name.lower() == scheme:
            return ep.load()(url, settings)
    installed = ", ".join(plugin_schemes()) or "none"
    raise StoreBackendError(
        f"no store backend for scheme {scheme!r}; installed: {installed} "
        "(a backend registers an entry point in the 'redline.stores' group)"
    )

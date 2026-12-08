"""Live terminal watch mode (``redline watch``) for local dev and staging.

Polls a SQLite or PostgreSQL Redline store and streams newly recorded requests, slow
endpoints, errors and detected issues (N+1, blocking calls, high memory, etc.) directly
to the terminal.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, TextIO

from .storage.base import Filters

__all__ = ["command", "configure", "format_trace_line", "matches_watch_filter", "watch_store"]


def matches_watch_filter(
    item: dict[str, Any],
    *,
    slow_ms: float = 0.0,
    only_issues: bool = False,
    route: str | None = None,
) -> bool:
    """Return True when trace summary ``item`` passes the watch filters."""
    if slow_ms > 0 and float(item.get("duration_ms") or 0.0) < slow_ms:
        return False
    if only_issues and int(item.get("issue_count") or 0) <= 0:
        return False
    if route:
        target = str(item.get("route") or item.get("path") or "")
        if route not in target:
            return False
    return True


def format_trace_line(item: dict[str, Any]) -> str:
    """Render one trace summary as a compact, scannable terminal line."""
    ts = time.strftime("%H:%M:%S", time.localtime(float(item.get("started_at") or 0.0)))
    method = str(item.get("method") or "GET").ljust(6)
    status = int(item.get("status") or 0)
    duration = float(item.get("duration_ms") or 0.0)
    queries = int(item.get("query_count") or 0)
    q_ms = float(item.get("query_ms") or 0.0)
    target = str(item.get("route") or item.get("path") or "/")
    kinds = item.get("issue_kinds") or []
    issues_part = f"  [{', '.join(kinds)}]" if kinds else ""
    return (
        f"{ts}  {status:>3}  {method} {target}  "
        f"{duration:6.1f}ms  {queries:>3}q ({q_ms:.1f}ms){issues_part}"
    )


def _emit(item: dict[str, Any], out: TextIO, *, as_json: bool) -> None:
    if as_json:
        out.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")
    else:
        out.write(format_trace_line(item) + "\n")
    out.flush()


def watch_store(
    store: Any,
    out: TextIO,
    *,
    slow_ms: float = 0.0,
    only_issues: bool = False,
    route: str | None = None,
    tail: int = 10,
    interval: float = 0.5,
    as_json: bool = False,
    once: bool = False,
    max_polls: int | None = None,
) -> int:
    """Stream matching traces from ``store`` to ``out``. Returns the count emitted."""
    emitted = 0
    seen_ids: set[str] = set()
    after_seq: int | None = None
    since = time.time()
    last_id = ""

    if tail > 0:
        page = store.list(Filters(), limit=tail)
        items = list(reversed(page.items))
        for item in items:
            tid = str(item.get("id") or "")
            seen_ids.add(tid)
            if item.get("seq") is not None:
                after_seq = int(item["seq"])
            started = float(item.get("started_at") or 0.0)
            if started >= since or not last_id:
                since = started
                last_id = tid
            if matches_watch_filter(item, slow_ms=slow_ms, only_issues=only_issues, route=route):
                _emit(item, out, as_json=as_json)
                emitted += 1
        # Keep the high-water mark even when tail returned nothing.
        if items and items[-1].get("seq") is not None:
            after_seq = int(items[-1]["seq"])
    else:
        latest = store.list(Filters(), limit=1).items
        if latest:
            if latest[0].get("seq") is not None:
                after_seq = int(latest[0]["seq"])
            since = float(latest[0].get("started_at") or since)
            last_id = str(latest[0].get("id") or "")

    if once:
        return emitted

    polls = 0
    sleep_s = max(0.05, float(interval))
    try:
        while max_polls is None or polls < max_polls:
            polls += 1
            fn = getattr(store, "traces_since", None)
            if callable(fn):
                batch = (
                    list(fn(since, last_id, 100, after_seq=after_seq))
                    if after_seq is not None
                    else list(fn(since, last_id, 100))
                )
            else:
                batch = list(reversed(store.list(Filters(since=since), limit=100).items))
            for item in batch:
                tid = str(item.get("id") or "")
                if item.get("seq") is not None:
                    after_seq = int(item["seq"])
                since = max(since, float(item.get("started_at") or since))
                last_id = tid
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
                if len(seen_ids) > 10_000:
                    seen_ids.clear()
                    seen_ids.add(tid)
                if matches_watch_filter(
                    item, slow_ms=slow_ms, only_issues=only_issues, route=route
                ):
                    _emit(item, out, as_json=as_json)
                    emitted += 1
            if max_polls is not None and polls >= max_polls:
                break
            time.sleep(sleep_s)
    except KeyboardInterrupt:
        pass
    return emitted


def configure(parser: Any) -> None:
    parser.add_argument(
        "--store",
        default=None,
        help="path to a redline SQLite store (default: .redline/redline.db or REDLINE_STORAGE_URL)",
    )
    parser.add_argument(
        "--store-url",
        default=None,
        help="postgresql:// URL of a shared redline store (defaults to REDLINE_STORAGE_URL)",
    )
    parser.add_argument(
        "--slow-ms",
        type=float,
        default=0.0,
        help="only print requests taking at least this many milliseconds",
    )
    parser.add_argument(
        "--only-issues",
        action="store_true",
        help="only print requests with at least one detected issue (N+1, slow query, error, ...)",
    )
    parser.add_argument(
        "--route",
        default=None,
        help="only print requests whose route or path contains this substring",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=10,
        help="number of recent traces to print before following live (default: 10)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="poll interval in seconds (default: 0.5)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit one JSON object per line instead of formatted text",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="print the matching tail and exit without polling",
    )


def command(args: Any, out: TextIO, err: TextIO) -> int:
    from .storage.postgres import PostgresStore, is_postgres_url
    from .storage.sqlite import SQLiteStore

    store_ref = (
        getattr(args, "store_url", None)
        or args.store
        or os.environ.get("REDLINE_STORAGE_URL")
        or ".redline/redline.db"
    )
    if is_postgres_url(store_ref):
        store: Any = PostgresStore(store_ref, background=False)
    else:
        if not os.path.isfile(store_ref):
            err.write(f"redline watch: store not found: {store_ref}\n")
            return 2
        store = SQLiteStore(store_ref, background=False)
    try:
        watch_store(
            store,
            out,
            slow_ms=max(0.0, float(args.slow_ms)),
            only_issues=bool(args.only_issues),
            route=args.route,
            tail=max(0, int(args.tail)),
            interval=max(0.05, float(args.interval)),
            as_json=bool(args.json),
            once=bool(args.once),
        )
    finally:
        store.close()
    return 0

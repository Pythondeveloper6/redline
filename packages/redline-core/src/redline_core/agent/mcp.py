"""A small Model Context Protocol server over stdio (line-delimited JSON-RPC 2.0).

Implements ``initialize``, ``ping``, ``tools/list`` and ``tools/call`` only, with the
read-only tools of :mod:`redline_core.agent.tools`. The store is opened read-only. Nothing
is written to stdout except protocol messages; a bad line gets an error reply and the loop
carries on.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, TextIO

from .audit import AuditLog
from .base import ServerOptions
from .tools import call_tool, visible_tools

__all__ = ["serve"]

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
MAX_LINE = 1_048_576


def _error(id_: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _handle(
    msg: Any, store: Any, audit: AuditLog | None, options: ServerOptions | None = None
) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request")
    method, id_, params = msg["method"], msg.get("id"), msg.get("params")
    if "id" not in msg:  # a notification never gets a reply
        return None
    if method == "initialize":
        from .. import __version__

        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "redline", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": id_, "result": {}}
    if method == "tools/list":
        tools = [
            {"name": t.name, "description": t.description, "inputSchema": t.schema}
            for t in visible_tools(options)
        ]
        return {"jsonrpc": "2.0", "id": id_, "result": {"tools": tools}}
    if method == "tools/call":
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error(id_, -32602, "tools/call needs params.name")
        args = params.get("arguments", {})
        result = call_tool(params["name"], args, store=store, audit=audit, options=options)
        return {
            "jsonrpc": "2.0",
            "id": id_,
            "result": {
                "content": [
                    {"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}
                ],
                "isError": "error" in result,
            },
        }
    return _error(id_, -32601, f"Method not found: {str(method)[:60]}")


def _open_store(store_path: str) -> Any:
    from ..storage.postgres import PostgresStore, is_postgres_url

    if is_postgres_url(store_path):
        return PostgresStore(store_path, background=False)
    from ..storage.multiple import TraceReader

    return TraceReader(store_path)


def serve(
    store_path: str,
    stdin: TextIO,
    stdout: TextIO,
    *,
    audit_path: str | None = None,
    options: ServerOptions | None = None,
) -> None:
    """Serve until ``stdin`` closes.

    ``store_path`` is an existing SQLite store or ``postgresql://`` URL.
    """
    store = _open_store(store_path)
    options = options or ServerOptions()
    if options.store_path is None:
        options = replace(options, store_path=store_path)
    audit = AuditLog(audit_path) if audit_path else None
    try:
        while True:
            line = stdin.readline(MAX_LINE + 1)
            if not line:
                return
            if len(line) > MAX_LINE:
                while line and not line.endswith("\n"):  # drop the rest of the oversized line
                    line = stdin.readline(MAX_LINE)
                reply: dict[str, Any] | None = _error(None, -32600, "Request too large")
            elif not line.strip():
                continue
            else:
                req_id: Any = None
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        req_id = parsed.get("id")
                    reply = _handle(parsed, store, audit, options)
                except json.JSONDecodeError:
                    reply = _error(None, -32700, "Parse error")
                except RecursionError:
                    reply = _error(None, -32600, "Request too deeply nested")
                except Exception as exc:
                    reply = _error(req_id, -32603, f"Internal error: {str(exc)[:200]}")
            if reply is not None:
                stdout.write(json.dumps(reply, ensure_ascii=False, default=str) + "\n")
                stdout.flush()
    finally:
        store.close()


def configure(parser: Any) -> None:
    parser.add_argument(
        "--store",
        help="path to an existing redline SQLite store (or use --store-url / REDLINE_STORAGE_URL)",
    )
    parser.add_argument(
        "--store-url",
        help="postgresql:// URL of a shared redline store (defaults to REDLINE_STORAGE_URL)",
    )
    parser.add_argument("--audit", metavar="FILE", help="append a JSONL record of each tool call")
    parser.add_argument(
        "--allow-load",
        action="store_true",
        help="also offer start_load_run and stop_load_run (sends real traffic to --load-target)",
    )
    parser.add_argument(
        "--load-target",
        metavar="URL",
        help="the only URL a started load run may target (required with --allow-load)",
    )
    parser.add_argument(
        "--allow-delete-runs",
        action="store_true",
        help="also offer delete_load_run (removes a finished run from the store)",
    )


def command(args: Any, out: TextIO, err: TextIO) -> int:
    import os
    import sys

    from ..storage.postgres import is_postgres_url

    store_ref = (
        getattr(args, "store_url", None) or args.store or os.environ.get("REDLINE_STORAGE_URL")
    )
    if not store_ref:
        err.write("redline mcp: pass --store PATH or --store-url postgresql://...\n")
        return 2
    if not is_postgres_url(store_ref) and not os.path.isfile(store_ref):
        err.write(f"redline mcp: store not found: {store_ref}\n")
        return 2
    target = args.load_target
    if args.allow_load or target:
        from ..load.profile import ScenarioError
        from ..load.scenario import validate_base_url

        if not target:
            err.write("redline mcp: --allow-load needs --load-target URL\n")
            return 2
        try:
            target = validate_base_url(target, "--load-target")
        except ScenarioError as exc:
            err.write(f"redline mcp: {exc}\n")
            return 2
    options = ServerOptions(
        store_path=store_ref,
        allow_load=bool(args.allow_load),
        load_target=target if args.allow_load else None,
        allow_delete_runs=bool(args.allow_delete_runs),
    )
    serve(store_ref, sys.stdin, out, audit_path=args.audit, options=options)
    return 0

"""PostgreSQL ``HypoPG`` what-if index verification.

Tests a suggested ``CREATE INDEX`` statement against a PostgreSQL connection without
creating any physical index on disk or taking table locks, using the ``hypopg`` extension:

1. Runs ``EXPLAIN (FORMAT JSON)`` on a read-only ``SELECT`` to capture the baseline cost.
2. Creates a session-local hypothetical index with ``hypopg_create_index(...)``.
3. Runs ``EXPLAIN (FORMAT JSON)`` again to see whether the planner picked the index and
   how much the estimated total cost dropped.
4. Always calls ``hypopg_reset()`` in ``finally`` so the session is left clean.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from . import sql as sqlmod

__all__ = [
    "HypoPGResult",
    "is_hypopg_available",
    "validate_create_index_ddl",
    "verify_hypothetical_index",
]

_CREATE_INDEX_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r".+\s+ON\s+.+\(.+\)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def validate_create_index_ddl(ddl: str) -> str:
    """Validate that ``ddl`` is a single ``CREATE [UNIQUE] INDEX`` statement."""
    cleaned = ddl.strip().rstrip(";").strip()
    if not cleaned or ";" in cleaned:
        raise ValueError("create_index_ddl must be a single CREATE INDEX statement")
    if not _CREATE_INDEX_RE.match(cleaned):
        raise ValueError("create_index_ddl must be a CREATE INDEX ... ON ... (...) statement")
    # HypoPG does not accept CONCURRENTLY or IF NOT EXISTS in its DDL parser.
    cleaned = re.sub(r"\bCONCURRENTLY\s+", "", cleaned, count=1, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bIF\s+NOT\s+EXISTS\s+", "", cleaned, count=1, flags=re.IGNORECASE)
    return cleaned


def _exec(conn: Any, sql: str, params: Any = None) -> list[Any]:
    cur = conn.cursor()
    try:
        if params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)
        return list(cur.fetchall())
    finally:
        close = getattr(cur, "close", None)
        if callable(close):
            close()


def is_hypopg_available(conn: Any) -> bool:
    """Return True when the ``hypopg`` extension is installed on ``conn``."""
    try:
        rows = _exec(conn, "SELECT 1 FROM pg_extension WHERE extname = 'hypopg'")
    except Exception:
        return False
    return bool(rows)


def _extract_plan(raw_rows: list[Any]) -> dict[str, Any]:
    if not raw_rows:
        return {}
    first = raw_rows[0][0]
    doc = json.loads(first) if isinstance(first, str) else first
    if isinstance(doc, list) and doc:
        plan = doc[0].get("Plan")
        if isinstance(plan, dict):
            return plan
    if isinstance(doc, dict) and isinstance(doc.get("Plan"), dict):
        return doc["Plan"]
    return {}


def _walk_plan(plan: dict[str, Any]) -> tuple[list[str], set[str]]:
    nodes: list[str] = []
    indexes: set[str] = set()

    def visit(node: dict[str, Any]) -> None:
        ntype = node.get("Node Type")
        if isinstance(ntype, str):
            nodes.append(ntype)
        iname = node.get("Index Name")
        if isinstance(iname, str):
            indexes.add(iname)
        for child in node.get("Plans") or ():
            if isinstance(child, dict):
                visit(child)

    if plan:
        visit(plan)
    return nodes, indexes


@dataclass(frozen=True)
class HypoPGResult:
    """Outcome of a HypoPG what-if index experiment."""

    supported: bool
    index_used: bool = False
    hypothetical_index: str | None = None
    before_cost: float | None = None
    after_cost: float | None = None
    cost_reduction_pct: float | None = None
    before_nodes: list[str] = field(default_factory=list)
    after_nodes: list[str] = field(default_factory=list)
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "index_used": self.index_used,
            "hypothetical_index": self.hypothetical_index,
            "before_cost": self.before_cost,
            "after_cost": self.after_cost,
            "cost_reduction_pct": self.cost_reduction_pct,
            "before_nodes": list(self.before_nodes),
            "after_nodes": list(self.after_nodes),
            "reason": self.reason,
        }


def verify_hypothetical_index(
    conn: Any,
    query_sql: str,
    create_index_ddl: str,
    params: Any = None,
) -> HypoPGResult:
    """Measure the predicted PostgreSQL planner cost change of a hypothetical index.

    ``conn`` is a DB-API 2.0 connection (e.g. psycopg 3 / psycopg2) to a PostgreSQL
    database. Only read-only explainable queries and a single ``CREATE INDEX`` statement
    are accepted; ``hypopg_reset()`` is always called before returning.
    """
    if not sqlmod.is_explainable(query_sql):
        return HypoPGResult(supported=False, reason="Query is not an explainable read statement.")
    try:
        ddl = validate_create_index_ddl(create_index_ddl)
    except ValueError as exc:
        return HypoPGResult(supported=False, reason=str(exc))

    if not is_hypopg_available(conn):
        return HypoPGResult(
            supported=False,
            reason="The hypopg extension is not installed in this PostgreSQL database.",
        )

    explain_sql = f"EXPLAIN (FORMAT JSON) {query_sql}"
    before_plan = _extract_plan(_exec(conn, explain_sql, params))
    before_cost = (
        round(float(before_plan["Total Cost"]), 3) if "Total Cost" in before_plan else None
    )
    before_nodes, _ = _walk_plan(before_plan)

    hypo_name: str | None = None
    try:
        created = _exec(conn, "SELECT indexrelid, indexname FROM hypopg_create_index(%s)", (ddl,))
        if not created:
            return HypoPGResult(
                supported=True,
                before_cost=before_cost,
                before_nodes=before_nodes,
                reason="hypopg_create_index returned no hypothetical index.",
            )
        hypo_name = str(created[0][1])
        after_plan = _extract_plan(_exec(conn, explain_sql, params))
        after_cost = (
            round(float(after_plan["Total Cost"]), 3) if "Total Cost" in after_plan else None
        )
        after_nodes, after_indexes = _walk_plan(after_plan)
    finally:
        try:
            _exec(conn, "SELECT hypopg_reset()")
        except Exception:
            pass

    reduction: float | None = None
    if before_cost and before_cost > 0 and after_cost is not None:
        reduction = round(((before_cost - after_cost) / before_cost) * 100.0, 2)

    return HypoPGResult(
        supported=True,
        index_used=hypo_name in after_indexes if hypo_name else False,
        hypothetical_index=hypo_name,
        before_cost=before_cost,
        after_cost=after_cost,
        cost_reduction_pct=reduction,
        before_nodes=before_nodes,
        after_nodes=after_nodes,
    )

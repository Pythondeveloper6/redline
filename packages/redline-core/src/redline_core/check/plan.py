"""Save and compare the structure of Redline's EXPLAIN trees."""

from __future__ import annotations

import json
from collections.abc import Iterator
from difflib import unified_diff
from pathlib import Path
from typing import Any

FORMAT = "redline-query-plan-baseline"
VERSION = 1
VENDORS = ("postgresql", "mysql", "sqlite", "mssql")


def _access_detail(vendor: str, detail: Any) -> str:
    if not isinstance(detail, str):
        return ""
    if vendor == "mssql":
        return detail  # SQL Server's detail holds only the object name.
    prefix = {"postgresql": "Index Name: ", "mysql": "key: "}.get(vendor)
    if prefix and detail.startswith(prefix):
        return detail.partition("; ")[0].removeprefix(prefix)
    return ""  # SQLite includes the access detail in the node label.


def _tree(node: Any, vendor: str, *, baseline: bool) -> dict[str, Any]:
    if not isinstance(node, dict) or not isinstance(node.get("label"), str) or not node["label"]:
        raise ValueError("each plan node needs a label")
    children = node.get("children")
    if not isinstance(children, list):
        raise ValueError("each plan node needs a children list")
    access = node.get("access", "") if baseline else _access_detail(vendor, node.get("detail"))
    if not isinstance(access, str):
        raise ValueError("plan node access must be text")
    return {
        "label": node["label"],
        **({"access": access} if access else {}),
        "children": [_tree(child, vendor, baseline=baseline) for child in children],
    }


def read_plan(path: str, *, baseline: bool = False) -> dict[str, Any]:
    """Read an EXPLAIN response or a saved baseline, keeping only plan structure."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("expected a JSON object")
        version = document.get("version")
        if baseline and (
            document.get("format") != FORMAT or isinstance(version, bool) or version != VERSION
        ):
            raise ValueError(f"expected a {FORMAT} version {VERSION} document")
        if not baseline and document.get("format") == FORMAT:
            raise ValueError("expected a Redline EXPLAIN response for the current plan")
        vendor = document.get("vendor")
        if vendor not in VENDORS:
            raise ValueError("expected a supported plan vendor (postgresql, mysql, sqlite, mssql)")
        return {
            "format": FORMAT,
            "version": VERSION,
            "vendor": vendor,
            "tree": _tree(document.get("tree"), vendor, baseline=baseline),
        }
    except RecursionError:
        raise ValueError(f"{path}: plan is nested too deeply") from None
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from None


def _lines(node: dict[str, Any], depth: int = 0) -> Iterator[str]:
    # Keep one line per node even when a database identifier contains line breaks.
    label = json.dumps(node["label"], ensure_ascii=False)
    access = f" [{json.dumps(node['access'], ensure_ascii=False)}]" if "access" in node else ""
    yield f"{'  ' * depth}{label}{access}"
    for child in node["children"]:
        yield from _lines(child, depth + 1)


def compare_plans(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Return a unified diff of two plans from the same database vendor."""
    if before["vendor"] != after["vendor"]:
        raise ValueError(f"plan vendor changed from {before['vendor']} to {after['vendor']}")
    if before["tree"] == after["tree"]:
        return []
    return list(
        unified_diff(
            list(_lines(before["tree"])),
            list(_lines(after["tree"])),
            "baseline",
            "current",
            lineterm="",
        )
    )

"""One load run seen by several applications, each with its own store.

Every application records the requests that reached it, so the numbers of one run are split
across them. These functions put the parts back together:

* :func:`merge_bottlenecks` adds up the bottleneck tables (counts and totals add, so the merged
  means are exact; a merged p95 is only an upper bound, the largest of the parts);
* :func:`merge_resource_steps` combines per-step resource samples (averages are averaged,
  peaks are the highest peak seen).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

__all__ = ["merge_bottlenecks", "merge_resource_steps"]

_MAX_ITEMS = 50


def merge_bottlenecks(parts: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, Any]:
    """One table from ``(application label, GET api/runs/{id}/bottlenecks payload)`` pairs.

    Items are matched by ``key``. Each merged step row has ``count`` (the sum), ``mean_ms``
    (exact: the count-weighted mean of the parts), ``p95_ms`` and ``p95_bound`` (``"max"`` when
    several applications contributed, else ``"exact"``). ``growth`` is recomputed from the
    merged means, and ``applications`` lists each part with its item count.
    """
    exact = len(parts) == 1
    steps: dict[int, Any] = {}
    rows: dict[str, dict[str, Any]] = {}
    for _name, payload in parts:
        for step in payload.get("steps", []):
            steps.setdefault(int(step["step"]), step)
        for item in payload.get("items", []):
            row = rows.setdefault(
                item["key"],
                {
                    "key": item["key"],
                    "kind": item["kind"],
                    "label": item["label"],
                    "callsite": None,
                    "_per": {},
                },
            )
            if row["callsite"] is None and item.get("callsite"):
                row["callsite"] = item["callsite"]
            for ps in item.get("per_step", []):
                acc = row["_per"].setdefault(int(ps["step"]), [0, 0.0, 0.0])
                count = int(ps["count"])
                acc[0] += count
                acc[1] += float(ps["mean_ms"]) * count
                acc[2] = max(acc[2], float(ps["p95_ms"]))
    items = []
    for row in rows.values():
        per_step = []
        for step, (count, total, p95) in sorted(row.pop("_per").items()):
            per_step.append(
                {
                    "step": step,
                    "mean_ms": round(total / count, 3) if count else 0.0,
                    "p95_ms": round(p95, 3),
                    "p95_bound": "exact" if exact else "max",
                    "count": count,
                }
            )
        growth = 1.0
        if len(per_step) > 1:
            growth = round(per_step[-1]["mean_ms"] / max(per_step[0]["mean_ms"], 0.01), 2)
        items.append({**row, "per_step": per_step, "growth": growth})
    items.sort(key=lambda i: (-i["growth"], -i["per_step"][-1]["mean_ms"], i["key"]))
    return {
        "steps": [steps[s] for s in sorted(steps)],
        "items": items[:_MAX_ITEMS],
        "applications": [
            {"name": name, "items": len(payload.get("items", []))} for name, payload in parts
        ],
    }


def merge_resource_steps(reports: Sequence[Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """Per-step resource samples from several applications, as one list.

    Each metric's ``avg`` is the mean of the applications' averages and its ``max`` the highest
    of their maxima. Steps and metrics present in only one application are kept as they are.
    """
    from ..run_metrics import merge_recording, worker_saturation

    by_step: dict[int, dict[str, list[dict[str, Any]]]] = {}
    recording: dict[int, list[Mapping[str, Any]]] = {}
    worker_evidence: dict[int, tuple[float, float, Sequence[float]]] = {}
    extras: dict[int, dict[str, Any]] = {}
    for steps in reports:
        for step in steps:
            number = int(step["step"])
            extra = extras.setdefault(
                number,
                {
                    k: v
                    for k, v in step.items()
                    if k not in ("metrics", "recording", "worker_capacity", "inflight_by_second")
                },
            )
            if measured_workers := worker_saturation(step):
                capacity, busy, at_capacity = measured_workers
                share = at_capacity / len(busy)
                previous = worker_evidence.get(number)
                if previous is None or share > previous[0]:
                    worker_evidence[number] = (share, capacity, busy)
            if (measured := step.get("recording")) is not None:
                recording.setdefault(number, []).append(measured)
            if (blocked := step.get("db_blocked_fraction")) is not None:
                extra["db_blocked_fraction"] = max(extra.get("db_blocked_fraction", 0), blocked)
            metrics = by_step.setdefault(number, {})
            for name, sample in (step.get("metrics") or {}).items():
                if isinstance(sample, Mapping):
                    metrics.setdefault(name, []).append(dict(sample))
    out = []
    for number in sorted(by_step):
        merged: dict[str, Any] = {**extras[number], "step": number, "metrics": {}}
        for name, samples in by_step[number].items():
            avgs = [s["avg"] for s in samples if s.get("avg") is not None]
            maxes = [s["max"] for s in samples if s.get("max") is not None]
            merged["metrics"][name] = {
                "avg": round(sum(avgs) / len(avgs), 3) if avgs else None,
                "max": max(maxes) if maxes else None,
            }
        if number in recording:
            merged["recording"] = merge_recording(recording[number])
        if evidence := worker_evidence.get(number):
            _, capacity, busy = evidence
            merged.update(worker_capacity=capacity, inflight_by_second=busy)
        out.append(merged)
    return out

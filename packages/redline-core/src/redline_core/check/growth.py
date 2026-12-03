"""Measure how a check suite's requests behave as the dataset grows."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise
from typing import Any

from ..redact import Redactor
from ..storage.checks import CHECK_CACHE_MISS_INTERVAL_S
from .baseline import Baseline
from .report import compare_performance
from .runner import CheckSink, ServerMetrics, run_suite
from .suite import CheckRequest, Suite, SuiteError, Thresholds, validate_base_url

MAX_DATASET_ROWS = 2**53 - 1  # The browser report needs exact integer row counts.


def _measurements(entry: dict[str, Any]) -> dict[str, Any]:
    server = entry.get("server") or {}
    return {
        "latency_ms": (entry.get("perf") or {}).get("median"),
        "queries": server.get("queries_median"),
        "query_samples": server.get("calls", 0),
    }


def _successful(entry: dict[str, Any]) -> bool:
    statuses = entry["statuses"]
    return bool(statuses) and not entry["failed"] and all(200 <= int(s) < 300 for s in statuses)


def _compare(
    request: CheckRequest,
    before: dict[str, Any],
    after: dict[str, Any],
    thresholds: Thresholds,
    latency_scale: float,
    redactor: Redactor,
) -> dict[str, Any]:
    before_ok, after_ok = _successful(before), _successful(after)
    note = None
    if before_ok and after_ok:
        perf = compare_performance(request, before, after, thresholds, latency_scale=latency_scale)
        verdict, reason, note = perf["verdict"], perf["reason"], perf["note"]
    else:
        verdict, reason = "broken", "failed calls or non-2xx responses"
    return {
        "request": redactor.text(request.name),
        "verdict": verdict,
        "reason": reason,
        "note": note,
        "before": _measurements(before if before_ok else {}),
        "after": _measurements(after if after_ok else {}),
    }


def run_growth(
    suite: Suite,
    datasets: Sequence[tuple[int, str]],
    *,
    sink: CheckSink | None = None,
    server_metrics: ServerMetrics | None = None,
    redactor: Redactor | None = None,
    allow_linear_latency: bool = False,
) -> list[dict[str, Any]]:
    """Run the suite once per dataset and compare consecutive sizes."""
    if len(datasets) < 2:
        raise SuiteError("provide at least two datasets", "--dataset")
    sizes = [rows for rows, _ in datasets]
    if sizes[0] < 0 or sizes[-1] > MAX_DATASET_ROWS:
        raise SuiteError(f"row counts must be between 0 and {MAX_DATASET_ROWS}", "--dataset")
    if any(after <= before for before, after in pairwise(sizes)):
        raise SuiteError("row counts must be strictly increasing", "--dataset")
    urls = [validate_base_url(url, "--dataset URL") for _, url in datasets]
    requests = tuple(req for req in suite.requests if req.perf)
    if not requests:
        raise SuiteError("growth needs at least one request with perf enabled")
    suite = suite.replace(requests=requests)

    redactor = redactor if redactor is not None else Redactor()
    comparisons = []
    previous: Baseline | None = None
    for index, url in enumerate(urls):
        result = run_suite(
            suite,
            base_url=url,
            kind="baseline",
            suite_id="data-growth",
            label=f"Data growth: {sizes[index]:,} rows",
            sink=sink,
            # Cross-process writers can refresh their active check set before the first call.
            registration_wait_s=CHECK_CACHE_MISS_INTERVAL_S,
            server_metrics=server_metrics,
            redactor=redactor,
            git={},
        )
        assert isinstance(result, Baseline)
        if result.status == "stopped":
            raise KeyboardInterrupt
        if previous is not None:
            from_rows, to_rows = sizes[index - 1], sizes[index]
            latency_scale = to_rows / from_rows if allow_linear_latency and from_rows else 1.0
            for req, before, after in zip(
                requests, previous.requests, result.requests, strict=True
            ):
                comparisons.append(
                    {
                        "from_rows": from_rows,
                        "to_rows": to_rows,
                        **_compare(req, before, after, suite.thresholds, latency_scale, redactor),
                    }
                )
        previous = result
    return comparisons

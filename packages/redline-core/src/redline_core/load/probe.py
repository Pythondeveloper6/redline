"""One tagged request before a run, to check the application records it.

A run only fills the bottleneck table when the application tags its traces with the run
(``X-Redline-Run``), which needs the run to exist in the application's store and recording
to be on. Sending the whole run first and finding an empty table afterwards wastes the
test, so one harmless GET goes first and the result is looked up. The probe never sends a
write. It is built the way a worker builds a request: the scenario and request headers, the
first identity, a token from ``[auth]`` and one data row. It uses the first enabled plain
``GET`` or, when there is none, the first step of the first enabled flow if that step is a
``GET`` that needs no extracted value. It is tagged ``step=probe``, which the bottleneck
analysis ignores.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

from .flows import var_refs
from .request_builder import build_request, replace_header
from .scenario import RequestSpec, Scenario
from .variation import (
    AuthError,
    DataColumnError,
    DataFeed,
    Identity,
    IdentityPicker,
    TokenManager,
    load_identities,
)

__all__ = ["ProbeFailed", "ProbeResult", "run_probe", "run_probe_result"]

POLL_S = 0.2
REJECTED = (401, 403)


class ProbeFailed(RuntimeError):
    """The application did not record the probe request."""


@dataclass(frozen=True)
class ProbeResult:
    """The recorded response or the reason a safe probe was skipped."""

    recorded: bool
    status: int | None = None
    clock_offset_ms: float | None = None  # coarse estimate from Date, not a queue calibration
    skipped_reason: str | None = None


def _probe_request(scenario: Scenario) -> RequestSpec | None:
    """The first enabled plain GET; else the first step of the first enabled flow when that
    step is a GET and needs no extracted value."""
    for request in scenario.requests:
        if request.method == "GET" and request.type != "websocket" and request.weight > 0:
            return request
    for flow in scenario.flows:
        if flow.weight > 0 and flow.steps:
            step = flow.steps[0]
            uses_vars = var_refs(step.path) or any(var_refs(v) for v in step.headers.values())
            if step.method == "GET" and step.type != "websocket" and not uses_vars:
                return step
            return None
    return None


def _token_header(scenario: Scenario, identity: Identity | None) -> tuple[str, str] | None:
    """The ``[auth]`` header, fetched once. Errors name the reason, never the token."""
    if scenario.auth is None:
        return None
    manager = TokenManager(scenario.auth, scenario.base_url)
    try:
        asyncio.run(manager.refresh(identity if scenario.auth.per_identity else None))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, AuthError) else type(exc).__name__
        raise ProbeFailed(f"could not get the token for the probe: {reason}") from None
    return manager.header()


def _build(
    scenario: Scenario, request: RequestSpec
) -> tuple[str, str, dict[str, str], bytes | None]:
    """The path and headers a worker would send for this request, using the first identity
    and the first data row."""
    rng = random.Random(0)
    lookup = DataFeed(scenario.data, 0, 1).new_context(rng) if scenario.data else None
    headers = dict(scenario.headers)
    identity = None
    if scenario.identities or scenario.identities_file:
        identities = load_identities(
            scenario.identities, scenario.identities_file, scenario.base_dir
        )
        if identities:
            picker = IdentityPicker(identities, scenario.identity_mode, 0, 1, scenario.sticky_scope)
            identity = picker.pick(rng)
            headers.update(identity.request_headers())
    method, path, headers, content = build_request(request.to_dict(), headers, lookup, None, rng)
    if pair := _token_header(scenario, identity):
        replace_header(headers, *pair)
    return method, path, headers, content


def run_probe(
    scenario: Scenario,
    run_id: str,
    find_trace: Callable[[str], bool],
    *,
    timeout_s: float = 5.0,
) -> bool:
    """Whether the probe sent a request and found the recording."""
    return run_probe_result(scenario, run_id, find_trace, timeout_s=timeout_s).recorded


def run_probe_result(
    scenario: Scenario,
    run_id: str,
    find_trace: Callable[[str], bool],
    *,
    timeout_s: float = 5.0,
) -> ProbeResult:
    """Send the probe and report the response after ``find_trace(run_id)`` finds it.

    Raises :class:`ProbeFailed` when the application cannot be reached, the request cannot
    be built (for example a token or a data row is missing), the application rejects the
    credentials, or no trace tagged with the run appears within
    ``timeout_s``. Messages never contain a token or a header value.
    """
    import httpx

    request = _probe_request(scenario)
    if request is None:
        return ProbeResult(
            recorded=False,
            skipped_reason="the scenario has no safe GET request or safe first flow step",
        )
    if not scenario.base_url:
        return ProbeResult(recorded=False, skipped_reason="the scenario has no base URL")
    try:
        method, path, headers, content = _build(scenario, request)
    except ProbeFailed:
        raise
    except Exception as exc:
        reason = str(exc) if isinstance(exc, DataColumnError) else type(exc).__name__
        raise ProbeFailed(f"could not build the probe request: {reason}") from None
    replace_header(headers, "X-Redline-Run", f"{run_id};step=probe")
    try:
        with httpx.Client(base_url=scenario.base_url, timeout=scenario.timeout_s) as client:
            started = time.time()
            with client.stream(method, path, headers=headers, content=content) as response:
                received = time.time()
                status = response.status_code
                date = response.headers.get("Date")
                if request.type == "http":
                    response.read()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise ProbeFailed(
            f"cannot reach the application for the probe request: {type(exc).__name__}"
        ) from None
    if status in REJECTED:
        raise ProbeFailed(
            f"the application rejected the probe request (HTTP {status}): check the "
            "scenario's credentials and identities"
        )
    clock_offset_ms = None
    if date:
        try:
            date_value = parsedate_to_datetime(date)
            if date_value.tzinfo is not None:
                clock_offset_ms = (date_value.timestamp() - (started + received) / 2) * 1000
        except (ValueError, OverflowError, OSError):
            pass
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if find_trace(run_id):
                return ProbeResult(recorded=True, status=status, clock_offset_ms=clock_offset_ms)
        except Exception:  # a store that cannot be read is the same as "not found" here
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_S)
    raise ProbeFailed(
        f"the application is not recording this run (probe answered HTTP {status}). "
        "Likely causes: the application uses a "
        "different store than the one this run was written to, sampling dropped the "
        "request, or recording disabled (or Redline is not installed in the application)"
    )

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

from .flows import var_refs
from .scenario import RequestSpec, Scenario, render_path
from .variation import (
    AuthError,
    DataFeed,
    IdentityPicker,
    TokenManager,
    load_identities,
    render_data,
)

__all__ = ["ProbeFailed", "run_probe"]

POLL_S = 0.2
REJECTED = (401, 403)


class ProbeFailed(RuntimeError):
    """The application did not record the probe request."""


def _probe_request(scenario: Scenario) -> RequestSpec | None:
    """The first enabled plain GET; else the first step of the first enabled flow when that
    step is a GET and needs no extracted value."""
    for request in scenario.requests:
        if request.method == "GET" and request.weight > 0:
            return request
    for flow in scenario.flows:
        if flow.weight > 0 and flow.steps:
            step = flow.steps[0]
            uses_vars = var_refs(step.path) or any(var_refs(v) for v in step.headers.values())
            if step.method == "GET" and not uses_vars:
                return step
            return None
    return None


def _token_header(scenario: Scenario) -> dict[str, str]:
    """The ``[auth]`` header, fetched once. Errors name the reason, never the token."""
    if scenario.auth is None:
        return {}
    manager = TokenManager(scenario.auth, scenario.base_url)
    try:
        asyncio.run(manager.refresh())
    except Exception as exc:
        reason = str(exc) if isinstance(exc, AuthError) else type(exc).__name__
        raise ProbeFailed(f"could not get the token for the probe: {reason}") from None
    pair = manager.header()
    return {pair[0]: pair[1]} if pair else {}


def _build(scenario: Scenario, request: RequestSpec) -> tuple[str, dict[str, str]]:
    """The path and headers a worker would send for this request, using the first identity
    and the first data row."""
    rng = random.Random(0)
    lookup = DataFeed(scenario.data, 0, 1).new_context(rng) if scenario.data else None
    headers = dict(scenario.headers)
    headers.update({k: render_data(v, lookup) for k, v in request.headers.items()})
    if scenario.identities or scenario.identities_file:
        identities = load_identities(
            scenario.identities, scenario.identities_file, scenario.base_dir
        )
        if identities:
            picker = IdentityPicker(identities, scenario.identity_mode, 0, 1)
            headers.update(picker.pick(rng).request_headers())
    headers.update(_token_header(scenario))
    path = render_path(request.path, rng, lookup)
    return path, headers


def run_probe(
    scenario: Scenario,
    run_id: str,
    find_trace: Callable[[str], bool],
    *,
    timeout_s: float = 5.0,
) -> bool:
    """Send the probe and wait for ``find_trace(run_id)``.

    Returns ``False`` when the scenario has no request that is safe to probe (nothing is
    sent), and ``True`` once the run's trace is found.

    Raises :class:`ProbeFailed` when the application cannot be reached, the request cannot
    be built (for example a token or a data row is missing), the application rejects the
    credentials, or no trace tagged with the run appears within
    ``timeout_s``. Messages never contain a token or a header value.
    """
    import httpx

    request = _probe_request(scenario)
    if request is None or not scenario.base_url:
        return False
    try:
        path, headers = _build(scenario, request)
    except ProbeFailed:
        raise
    except Exception as exc:
        raise ProbeFailed(
            f"could not build the probe request: {type(exc).__name__}: {exc}"
        ) from None
    headers["X-Redline-Run"] = f"{run_id};step=probe"
    try:
        with httpx.Client(base_url=scenario.base_url, timeout=scenario.timeout_s) as client:
            status = client.request("GET", path, headers=headers).status_code
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise ProbeFailed(
            f"cannot reach {scenario.base_url} for the probe request: {type(exc).__name__}"
        ) from None
    if status in REJECTED:
        raise ProbeFailed(
            f"the application rejected the probe request (HTTP {status}): check the "
            "scenario's credentials and identities"
        )
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if find_trace(run_id):
                return True
        except Exception:  # a store that cannot be read is the same as "not found" here
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_S)
    raise ProbeFailed(
        "the application is not recording this run. Likely causes: the application uses a "
        "different store than the one this run was written to, sampling dropped the "
        "request, or recording disabled (or Redline is not installed in the application)"
    )

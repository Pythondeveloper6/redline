"""Scenario files: what to send, and how fast (``CONTRACT.md`` section 13).

A scenario is JSON, TOML (``tomllib`` on Python 3.11+, or the ``tomli`` package on 3.10)
or a Python file that defines ``SCENARIO = {...}``::

    name = "browse"
    base_url = "http://127.0.0.1:8000"
    headers = { Accept = "application/json" }
    timeout_s = 10

    [[requests]]
    name = "orders"
    path = "/api/orders/?page={random_int:1:20}"
    weight = 3

    [[requests]]
    method = "POST"
    path = "/api/cart/"
    json = { sku = "A-1", qty = 1 }
    expect_status = [200, 201]

    [profile]
    mode = "steps"
    start_rps = 10
    end_rps = 100
    step_rps = 10
    step_duration_s = "20s"
    stop_on = { error_rate = 0.05, p95_ms = 2000 }

Defaults: ``method`` GET, ``weight`` 1 (0 keeps a request in the file but never sends
it), ``expect_status`` any status below 400, ``timeout_s`` 10, profile constant 10 rps
for 30 s. Per worker process: ``connections`` 64 (HTTP/1.1 keep-alive pool) and
``max_inflight`` 1000 (arrivals beyond it are counted ``dropped``).

Path placeholders, rendered for every request: ``{random_int:A:B}`` (inclusive),
``{random_choice:a|b|c}`` and ``{uuid}``. Any other ``{...}`` in a path is an error, so
an OpenAPI template such as ``/orders/{id}`` cannot be sent by accident.
"""

from __future__ import annotations

import json
import os
import random
import re
import runpy
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from .profile import Profile, ScenarioError, _unknown, parse_duration, parse_profile
from .variation import (
    AuthSpec,
    DataSource,
    data_refs,
    parse_auth,
    parse_data_sources,
    parse_identities,
)

__all__ = [
    "METHODS",
    "RequestSpec",
    "Scenario",
    "ScenarioError",
    "load_scenario",
    "parse_scenario",
    "render_path",
]

METHODS = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE")
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_CONNECTIONS = 64
DEFAULT_MAX_INFLIGHT = 1_000
#: Flows open per worker at once (a thinking session holds a session, not a request slot).
DEFAULT_MAX_SESSIONS = 10_000
MAX_WORKERS = 256
MAX_CONNECTIONS = 10_000
MAX_INFLIGHT = 100_000

_SCENARIO_KEYS = {
    "name",
    "description",
    "base_url",
    "headers",
    "timeout_s",
    "requests",
    "profile",
    "workers",
    "connections",
    "max_inflight",
    "max_sessions",
    "sticky_scope",
    "seed",
    "ui_url",
    "identities",
    "identities_file",
    "identity_mode",
    "cookies",
    "data",
    "auth",
    "flows",
    "metric_sources",
}
_REQUEST_KEYS = {
    "name",
    "method",
    "path",
    "weight",
    "headers",
    "json",
    "body",
    "expect_status",
    "expect",
    "max_ms",
    "extract",
    "type",
    "hold_s",
    "messages",
    "reply_timeout_s",
}
REQUEST_TYPES = ("http", "stream", "websocket")
MAX_HOLD_S = 3_600.0
MAX_MESSAGES = 100
_FLOW_KEYS = {"name", "weight", "steps", "think_s", "own_connection"}
MAX_FLOW_STEPS = 50

_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_RANDOM_INT = re.compile(r"^random_int:(-?\d+):(-?\d+)$")
_RANDOM_CHOICE = re.compile(r"^random_choice:(.+)$")


@dataclass(frozen=True)
class RequestSpec:
    name: str
    method: str
    path: str
    weight: float = 1.0
    headers: dict[str, str] = field(default_factory=dict)
    json: Any = None
    body: str | None = None
    has_json: bool = False
    expect_status: tuple[int, ...] | None = None  # None = any status < 400
    #: Response rules (see :mod:`redline_core.load.flows`); a failed rule is an ``assertion`` error.
    expect: tuple[dict[str, Any], ...] = ()
    max_ms: float | None = None  # a slower success counts as an ``assertion`` failure
    #: Variables read from the response for later steps of a flow: ``{name: source}``.
    extract: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: ``http`` (default), ``stream`` (hold a server-sent-events/chunked response open for
    #: ``hold_s``) or ``websocket`` (connect, send ``messages``, hold ``hold_s``).
    type: str = "http"
    hold_s: float | None = None
    messages: tuple[Any, ...] = ()
    reply_timeout_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "method": self.method,
            "path": self.path,
            "weight": self.weight,
        }
        if self.headers:
            out["headers"] = dict(self.headers)
        if self.has_json:
            out["json"] = self.json
        if self.body is not None:
            out["body"] = self.body
        if self.expect_status is not None:
            out["expect_status"] = list(self.expect_status)
        if self.expect:
            out["expect"] = [dict(r) for r in self.expect]
        if self.max_ms is not None:
            out["max_ms"] = self.max_ms
        if self.extract:
            out["extract"] = {k: dict(v) for k, v in self.extract.items()}
        if self.type != "http":
            out["type"] = self.type
        if self.hold_s is not None:
            out["hold_s"] = self.hold_s
        if self.messages:
            out["messages"] = list(self.messages)
        if self.reply_timeout_s is not None:
            out["reply_timeout_s"] = self.reply_timeout_s
        return out


@dataclass(frozen=True)
class FlowSpec:
    """An ordered journey one arrival runs: each step may extract values for the next."""

    name: str
    steps: tuple[RequestSpec, ...]
    weight: float = 1.0
    #: Pause between steps, ``(min, max)`` seconds picked at random: a user reading a page.
    think_s: tuple[float, float] | None = None
    #: Give each session its own connection (a separate browser) instead of the shared pool.
    own_connection: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "weight": self.weight,
            "steps": [s.to_dict() for s in self.steps],
        }
        if self.think_s is not None:
            lo, hi = self.think_s
            out["think_s"] = lo if lo == hi else [lo, hi]
        if self.own_connection:
            out["own_connection"] = True
        return out


@dataclass(frozen=True)
class MetricSource:
    callable: str
    interval_s: float

    def to_dict(self) -> dict[str, str | float]:
        return {"callable": self.callable, "mode": "live", "interval_s": self.interval_s}


@dataclass(frozen=True)
class Scenario:
    name: str
    base_url: str | None
    requests: tuple[RequestSpec, ...]
    profile: Profile
    headers: dict[str, str] = field(default_factory=dict)
    timeout_s: float = DEFAULT_TIMEOUT_S
    workers: int | None = None
    connections: int = DEFAULT_CONNECTIONS
    max_inflight: int = DEFAULT_MAX_INFLIGHT
    #: Flows (sessions with think time) open per worker at once; they do not use max_inflight.
    max_sessions: int = DEFAULT_MAX_SESSIONS
    #: ``worker``: a sticky identity is one per worker process (the old meaning); ``session``:
    #: sticky means one identity per arrival, the next one in turn.
    sticky_scope: str = "worker"
    seed: int | None = None
    #: Where the Redline UI is mounted (a path on ``base_url`` or an absolute URL); only
    #: used for the link ``redline load`` prints.
    ui_url: str | None = None
    source: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)  # private ``_keys``, kept verbatim
    #: Named header/cookie sets picked per request (see :mod:`redline_core.load.variation`).
    identities: tuple[dict[str, Any], ...] = ()
    identities_file: str | None = None
    identity_mode: str = "round_robin"
    #: ``per_user``: each virtual user keeps the cookies its own responses set (its jar);
    #: ``none``: only cookies the scenario declares are sent.
    cookies: str = "per_user"
    #: CSV / JSON Lines files filling ``{data:source.column}``.
    data: tuple[DataSource, ...] = ()
    auth: AuthSpec | None = None
    base_dir: str | None = None  # relative file paths resolve against this
    #: Weighted journeys; each arrival starts one flow or one plain request.
    flows: tuple[FlowSpec, ...] = ()
    #: ``module:function`` callables returning ``{name: number}`` per step (local files only).
    metric_sources: tuple[str | MetricSource, ...] = ()

    def replace(self, **changes: Any) -> Scenario:
        from dataclasses import replace

        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "base_url": self.base_url,
            "headers": dict(self.headers),
            "timeout_s": self.timeout_s,
            "requests": [r.to_dict() for r in self.requests],
            "profile": self.profile.to_dict(),
            "connections": self.connections,
            "max_inflight": self.max_inflight,
        }
        if self.max_sessions != DEFAULT_MAX_SESSIONS:
            out["max_sessions"] = self.max_sessions
        if self.sticky_scope != "worker":
            out["sticky_scope"] = self.sticky_scope
        if self.workers is not None:
            out["workers"] = self.workers
        if self.seed is not None:
            out["seed"] = self.seed
        if self.ui_url is not None:
            out["ui_url"] = self.ui_url
        if self.identities:
            out["identities"] = [dict(i) for i in self.identities]
        if self.identities_file:
            out["identities_file"] = self.identities_file
        if self.identities or self.identities_file:
            out["identity_mode"] = self.identity_mode
        if self.cookies != "per_user":
            out["cookies"] = self.cookies
        if self.data:
            out["data"] = [d.to_dict() for d in self.data]
        if self.auth is not None:
            out["auth"] = self.auth.to_dict()
        if self.flows:
            out["flows"] = [f.to_dict() for f in self.flows]
        if self.metric_sources:
            out["metric_sources"] = [
                s if isinstance(s, str) else s.to_dict() for s in self.metric_sources
            ]
        return out


# ---------------------------------------------------------------------------- loading
def load_scenario(source: str | os.PathLike[str] | Mapping[str, Any] | Scenario) -> Scenario:
    """Load and validate a scenario from a path (``.json``/``.toml``/``.py``) or a mapping."""
    if isinstance(source, Scenario):
        return source
    if isinstance(source, Mapping):
        return parse_scenario(source)
    path = Path(source)
    label = str(source)
    if not path.is_file():
        raise ScenarioError("file not found", source=label)
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
        elif suffix == ".toml":
            data = _toml_loads(path.read_text(encoding="utf-8"))
        elif suffix == ".py":
            namespace = runpy.run_path(str(path))
            if "SCENARIO" not in namespace:
                raise ScenarioError("a Python scenario must define SCENARIO = {...}")
            data = namespace["SCENARIO"]
        else:
            raise ScenarioError(f"unsupported scenario type {suffix!r}; use .json, .toml or .py")
    except ScenarioError as exc:
        raise exc.with_source(label) from None
    except json.JSONDecodeError as exc:
        raise ScenarioError(f"invalid JSON: {exc}", source=label) from None
    except ValueError as exc:  # tomllib.TOMLDecodeError subclasses ValueError
        raise ScenarioError(f"invalid TOML: {exc}", source=label) from None
    try:
        return parse_scenario(data, default_name=path.stem, source=label)
    except ScenarioError as exc:
        raise exc.with_source(label) from None


def _toml_loads(text: str) -> Any:
    if sys.version_info >= (3, 11):
        import tomllib
    else:  # pragma: no cover - exercised on 3.10 only
        try:
            import tomli as tomllib
        except ImportError:
            raise ScenarioError(
                "reading TOML on Python 3.10 needs the 'tomli' package "
                "(pip install tomli), or use a .json / .py scenario"
            ) from None
    return tomllib.loads(text)


# ---------------------------------------------------------------------------- validation
def parse_scenario(
    data: Any, *, default_name: str = "load test", source: str | None = None
) -> Scenario:
    if not isinstance(data, Mapping):
        raise ScenarioError("a scenario must be a table/object at the top level")
    _unknown(data, _SCENARIO_KEYS, "")

    name = data.get("name", default_name)
    if not isinstance(name, str) or not name.strip():
        raise ScenarioError(f"must be a non-empty string (got {name!r})", "name")

    base_url = data.get("base_url")
    if base_url is not None:
        base_url = validate_base_url(base_url, "base_url")

    headers = _headers(data.get("headers"), "headers")
    timeout_s = (
        parse_duration(data["timeout_s"], "timeout_s")
        if data.get("timeout_s") is not None
        else DEFAULT_TIMEOUT_S
    )

    base_dir = str(Path(source).resolve().parent) if source and Path(source).is_file() else None
    identities, identities_file, identity_mode = parse_identities(data)
    cookies = data.get("cookies", "per_user")
    if cookies not in ("per_user", "none"):
        raise ScenarioError("must be per_user or none", "cookies")
    sources = parse_data_sources(data.get("data"), base_dir)
    auth = parse_auth(data.get("auth"))
    if auth is not None and auth.per_identity and not (identities or identities_file):
        raise ScenarioError("needs identities: one token per identity", "auth.per_identity")
    if auth is not None:
        for i, ident in enumerate(identities):
            names = (ident.get("headers") or {}).keys()
            if any(h.lower() == auth.header.lower() for h in names):
                raise ScenarioError(
                    f"an identity must not set {auth.header}; the token header is set last",
                    f"identities[{i}].headers",
                )

    raw_requests = data.get("requests")
    raw_flows = data.get("flows")
    if raw_requests is None and raw_flows is None:
        raise ScenarioError("is required: a list of requests to send", "requests")
    names = {d.name for d in sources}
    requests: tuple[RequestSpec, ...] = ()
    if raw_requests is not None:
        if not isinstance(raw_requests, (list, tuple)) or (not raw_requests and not raw_flows):
            raise ScenarioError("must be a non-empty list", "requests")
        requests = tuple(_request(r, i, names) for i, r in enumerate(raw_requests))
    flows = _flows(raw_flows, names)
    sources_raw = data.get("metric_sources")
    metric_sources: list[str | MetricSource] = []
    if sources_raw is not None:
        if not isinstance(sources_raw, (list, tuple)):
            raise ScenarioError("must be a list of metric sources", "metric_sources")
        for index, source in enumerate(sources_raw):
            field = f"metric_sources[{index}]"
            spec = source.get("callable") if isinstance(source, Mapping) else source
            if not isinstance(spec, str) or not re.fullmatch(r"[\w.]+:[\w.]+", spec):
                raise ScenarioError("expected 'package.module:function'", field)
            if isinstance(source, Mapping):
                mode = source.get("mode", "step")
                if mode == "live" and set(source) <= {"callable", "mode", "interval_s"}:
                    interval = parse_duration(source.get("interval_s", 2), field)
                    metric_sources.append(MetricSource(spec, interval))
                    continue
                if mode != "step" or set(source) - {"callable", "mode"}:
                    raise ScenarioError("invalid metric source mode or options", field)
            metric_sources.append(spec)
    if not any(r.weight > 0 for r in requests) and not any(f.weight > 0 for f in flows):
        raise ScenarioError("at least one request or flow needs a weight > 0", "requests")

    profile = parse_profile(data.get("profile"), "profile")
    workers = _int(data.get("workers"), "workers", minimum=1, maximum=MAX_WORKERS)
    connections = (
        _int(data.get("connections"), "connections", minimum=1, maximum=MAX_CONNECTIONS)
        or DEFAULT_CONNECTIONS
    )
    max_inflight = (
        _int(data.get("max_inflight"), "max_inflight", minimum=1, maximum=MAX_INFLIGHT)
        or DEFAULT_MAX_INFLIGHT
    )
    max_sessions = (
        _int(data.get("max_sessions"), "max_sessions", minimum=1, maximum=MAX_INFLIGHT)
        or DEFAULT_MAX_SESSIONS
    )
    sticky_scope = data.get("sticky_scope", "worker")
    if sticky_scope not in ("worker", "session"):
        raise ScenarioError("must be worker or session", "sticky_scope")
    seed = data.get("seed")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise ScenarioError(f"must be an integer (got {seed!r})", "seed")
    ui_url = data.get("ui_url")
    if ui_url is not None:
        ui_url = validate_ui_url(ui_url, "ui_url")
    extra = {k: v for k, v in data.items() if isinstance(k, str) and k.startswith("_")}
    return Scenario(
        name=name.strip(),
        base_url=base_url,
        requests=requests,
        profile=profile,
        headers=headers,
        timeout_s=timeout_s,
        workers=workers,
        connections=connections,
        max_inflight=max_inflight,
        max_sessions=max_sessions,
        sticky_scope=sticky_scope,
        seed=seed,
        ui_url=ui_url,
        source=source,
        extra=extra,
        identities=identities,
        identities_file=identities_file,
        identity_mode=identity_mode,
        cookies=cookies,
        data=sources,
        auth=auth,
        base_dir=base_dir,
        flows=flows,
        metric_sources=tuple(metric_sources),
    )


def validate_ui_url(value: Any, path: str = "ui_url") -> str:
    """The Redline UI location: a path (``/redline``) or an ``http(s)://`` URL."""
    if isinstance(value, str):
        value = value.strip()
        if re.match(r"^https?://[^/\s]+", value) or re.match(r"^/(?![/\\])\S*$", value):
            return value.rstrip("/") or "/"
    raise ScenarioError(
        f"must be a path such as '/redline' or an http(s):// URL (got {value!r})", path
    )


def validate_base_url(value: Any, path: str = "base_url") -> str:
    if not isinstance(value, str) or not re.match(r"^https?://[^/\s]+", value.strip()):
        raise ScenarioError(f"must be an http:// or https:// URL (got {value!r})", path)
    return value.strip().rstrip("/")


def _int(value: Any, path: str, *, minimum: int, maximum: int | None = None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ScenarioError(f"must be an integer ≥ {minimum} (got {value!r})", path)
    if maximum is not None and value > maximum:
        raise ScenarioError(f"must be ≤ {maximum} (got {value!r})", path)
    return value


def _headers(value: Any, path: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ScenarioError("must be a table/object of header names to values", path)
    out: dict[str, str] = {}
    for key, val in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
            raise ScenarioError(f"invalid header name {key!r}", path)
        if isinstance(val, bool) or not isinstance(val, (str, int, float)):
            raise ScenarioError(f"must be a string (got {val!r})", f"{path}.{key}")
        out[key] = str(val)
    return out


def _think(raw: Any, where: str) -> tuple[float, float] | None:
    """``think_s``: seconds, ``"2s"``, or a ``[min, max]`` range picked uniformly."""
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        if len(raw) != 2:
            raise ScenarioError("must be a number or a [min, max] pair", where)
        lo, hi = (parse_duration(v, where) for v in raw)
    else:
        lo = hi = parse_duration(raw, where)
    if hi < lo or hi > MAX_HOLD_S:
        raise ScenarioError(f"needs min ≤ max ≤ {MAX_HOLD_S:g}s", where)
    return float(lo), float(hi)


def _own_connection(raw: Any, where: str) -> bool:
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise ScenarioError(f"must be true or false (got {raw!r})", where)
    return raw


def _flows(raw: Any, sources: set[str]) -> tuple[FlowSpec, ...]:
    from .flows import var_refs

    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ScenarioError("must be a non-empty list", "flows")
    out: list[FlowSpec] = []
    for i, item in enumerate(raw):
        where = f"flows[{i}]"
        if not isinstance(item, Mapping):
            raise ScenarioError("must be a table with steps", where)
        _unknown(item, _FLOW_KEYS, where)
        name = item.get("name") or f"flow {i + 1}"
        if not isinstance(name, str) or any(f.name == name for f in out):
            raise ScenarioError("must be a unique string", f"{where}.name")
        weight = item.get("weight", 1)
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
            raise ScenarioError(f"must be a number ≥ 0 (got {weight!r})", f"{where}.weight")
        raw_steps = item.get("steps")
        if not isinstance(raw_steps, (list, tuple)) or not raw_steps:
            raise ScenarioError("must be a non-empty list of requests", f"{where}.steps")
        if len(raw_steps) > MAX_FLOW_STEPS:
            raise ScenarioError(f"at most {MAX_FLOW_STEPS} steps", f"{where}.steps")
        steps = tuple(
            _request(
                {"weight": 1, **s} if isinstance(s, Mapping) else s, j, sources, f"{where}.steps"
            )
            for j, s in enumerate(raw_steps)
        )
        have: set[str] = set()
        for j, step in enumerate(steps):
            used = set(var_refs(step.path))
            for _, text in _strings_of(
                {
                    "headers": step.headers,
                    "json": step.json if step.has_json else None,
                    "body": step.body,
                }
            ):
                used.update(var_refs(text))
            missing = sorted(used - have)
            if missing:
                raise ScenarioError(
                    f"uses {{var:{missing[0]}}} that no earlier step extracts",
                    f"{where}.steps[{j}]",
                )
            have.update(step.extract)
        out.append(
            FlowSpec(
                name=name,
                steps=steps,
                weight=float(weight),
                think_s=_think(item.get("think_s"), f"{where}.think_s"),
                own_connection=_own_connection(
                    item.get("own_connection"), f"{where}.own_connection"
                ),
            )
        )
    return tuple(out)


def _request(
    raw: Any, index: int, sources: set[str] | None = None, prefix: str = "requests"
) -> RequestSpec:
    path = f"{prefix}[{index}]"
    if not isinstance(raw, Mapping):
        raise ScenarioError("must be a table/object with at least a path", path)
    _unknown(raw, _REQUEST_KEYS, path)
    url_path = raw.get("path")
    if not isinstance(url_path, str) or not url_path.startswith("/"):
        raise ScenarioError(f"must be a path starting with '/' (got {url_path!r})", f"{path}.path")
    if url_path.startswith("//"):
        raise ScenarioError(
            "must be a path on the base_url, not a network location", f"{path}.path"
        )
    known = sources or set()

    def declared(source: str, column: str) -> str:
        if source not in known:
            raise ValueError(f"unknown data source {source!r}; declare it under [[data]]")
        return "x"

    in_flow = prefix != "requests"
    try:
        render_path(url_path, random.Random(0), declared, _AnyVars() if in_flow else None)
    except ValueError as exc:
        raise ScenarioError(str(exc), f"{path}.path") from None
    method = raw.get("method", "GET")
    if not isinstance(method, str) or method.upper() not in METHODS:
        raise ScenarioError(
            f"must be one of {', '.join(METHODS)} (got {method!r})", f"{path}.method"
        )
    method = method.upper()
    weight = raw.get("weight", 1)
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
        raise ScenarioError(f"must be a number ≥ 0 (got {weight!r})", f"{path}.weight")
    has_json = "json" in raw and raw["json"] is not None
    body = raw.get("body")
    if has_json and body is not None:
        raise ScenarioError("set either json or body, not both", path)
    if body is not None and not isinstance(body, str):
        raise ScenarioError(f"must be a string (got {type(body).__name__})", f"{path}.body")
    if has_json:
        try:
            json.dumps(raw["json"])
        except (TypeError, ValueError) as exc:
            raise ScenarioError(f"is not JSON-serialisable: {exc}", f"{path}.json") from None
    expect = raw.get("expect_status")
    expect_t: tuple[int, ...] | None = None
    if expect is not None:
        items = expect if isinstance(expect, (list, tuple)) else [expect]
        if not items or any(
            isinstance(s, bool) or not isinstance(s, int) or not 100 <= s <= 599 for s in items
        ):
            raise ScenarioError(
                f"must be a status code or a list of them (got {expect!r})",
                f"{path}.expect_status",
            )
        expect_t = tuple(items)
    for where, text in _strings_of(raw):
        if not in_flow and "{var:" in text:
            raise ScenarioError(
                "{var:...} can only be used in the steps of a flow", f"{path}.{where}"
            )
        for source, _ in data_refs(text):
            if source not in known:
                raise ScenarioError(
                    f"unknown data source {source!r}; declare it under [[data]]", f"{path}.{where}"
                )
    from .flows import parse_expect, parse_extract

    expect_rules = parse_expect(raw.get("expect"), f"{path}.expect")
    extract = parse_extract(raw.get("extract"), f"{path}.extract")
    max_ms = raw.get("max_ms")
    if max_ms is not None and (
        isinstance(max_ms, bool) or not isinstance(max_ms, (int, float)) or max_ms <= 0
    ):
        raise ScenarioError(f"must be a number > 0 (got {max_ms!r})", f"{path}.max_ms")
    kind = raw.get("type", "http")
    if kind not in REQUEST_TYPES:
        raise ScenarioError(
            f"must be one of {', '.join(REQUEST_TYPES)} (got {kind!r})", f"{path}.type"
        )
    hold = raw.get("hold_s")
    if hold is not None:
        hold = parse_duration(hold, f"{path}.hold_s")
        if hold > MAX_HOLD_S:
            raise ScenarioError(f"must be at most {MAX_HOLD_S:g}s", f"{path}.hold_s")
    if kind == "stream" and not hold:
        raise ScenarioError("a stream request needs hold_s (how long to hold it open)", path)
    messages_raw = raw.get("messages")
    messages: tuple[Any, ...] = ()
    if messages_raw is not None:
        if kind != "websocket":
            raise ScenarioError("only a websocket request has messages", f"{path}.messages")
        if not isinstance(messages_raw, (list, tuple)) or len(messages_raw) > MAX_MESSAGES:
            raise ScenarioError(
                f"must be a list of at most {MAX_MESSAGES} messages", f"{path}.messages"
            )
        try:
            json.dumps(list(messages_raw))
        except (TypeError, ValueError):
            raise ScenarioError("messages must be JSON values", f"{path}.messages") from None
        messages = tuple(messages_raw)
    if kind == "websocket" and not (hold or messages):
        raise ScenarioError("a websocket request needs messages or hold_s", path)
    if kind != "http" and (raw.get("has_json") or raw.get("json") is not None or body):
        raise ScenarioError("only an http request has a body", path)
    reply_timeout = raw.get("reply_timeout_s")
    if reply_timeout is not None:
        reply_timeout = parse_duration(reply_timeout, f"{path}.reply_timeout_s")
    name = raw.get("name") or f"{method} {url_path}"
    if not isinstance(name, str):
        raise ScenarioError(f"must be a string (got {name!r})", f"{path}.name")
    return RequestSpec(
        name=name,
        method=method,
        path=url_path,
        weight=float(weight),
        headers=_headers(raw.get("headers"), f"{path}.headers"),
        json=raw.get("json") if has_json else None,
        body=body,
        has_json=has_json,
        expect_status=expect_t,
        expect=expect_rules,
        max_ms=float(max_ms) if max_ms is not None else None,
        extract=extract,
        type=kind,
        hold_s=float(hold) if hold else None,
        messages=messages,
        reply_timeout_s=float(reply_timeout) if reply_timeout else None,
    )


def _strings_of(raw: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The strings of a request that may hold ``{data:...}`` (headers, json, body)."""
    out: list[tuple[str, str]] = []

    def walk(value: Any, where: str) -> None:
        if isinstance(value, str):
            out.append((where, value))
        elif isinstance(value, Mapping):
            for k, v in value.items():
                walk(v, f"{where}.{k}")
        elif isinstance(value, (list, tuple)):
            for i, v in enumerate(value):
                walk(v, f"{where}[{i}]")

    for key in ("headers", "json", "body"):
        if raw.get(key) is not None:
            walk(raw[key], key)
    return out


# ---------------------------------------------------------------------------- placeholders
class _AnyVars(dict):  # type: ignore[type-arg]
    """Stands in for a flow's variables while a scenario is validated."""

    def __contains__(self, key: object) -> bool:
        return True

    def __getitem__(self, key: str) -> str:
        return "x"


_WHOLE_DATA = re.compile(r"/?\{data:[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\}")


def render_path(
    path: str,
    rng: random.Random,
    data: Callable[[str, str], str] | None = None,
    variables: Mapping[str, str] | None = None,
) -> str:
    """Expand ``{random_int:A:B}``, ``{random_choice:a|b}``, ``{uuid}`` and, with a ``data``
    lookup, ``{data:source.column}``.

    ``{var:name}`` reads a variable extracted by an earlier step of a flow (``variables``).
    Raises ``ValueError`` for anything else in braces.

    Values from ``{var:...}`` and ``{data:...}`` are URL-encoded: ``/`` and ``?`` inside a
    path segment, and ``&``, ``=`` and ``+`` inside the query, stay part of one value. Write
    ``{raw:var:name}`` or ``{raw:data:source.column}`` to insert a value unchanged. A path
    that is exactly one ``{data:...}`` placeholder, or one after a single ``/``, is raw.
    Random placeholders are never encoded.
    """
    if "{" not in path:
        return path
    whole_raw = _WHOLE_DATA.fullmatch(path) is not None
    head, sep, query = path.partition("?")

    def expander(quote_value: Callable[[str], str]) -> Callable[[re.Match[str]], str]:
        def sub(m: re.Match[str]) -> str:
            token = m.group(1).strip()
            raw = whole_raw or token.startswith("raw:")
            if token.startswith("raw:"):
                token = token[4:]
            value = _expand_placeholder(token, rng, data, variables)
            if raw or not (token.startswith("var:") or token.startswith("data:")):
                return value
            return quote_value(value)

        return sub

    out = _PLACEHOLDER.sub(expander(lambda v: quote(v, safe="")), head)
    if sep:
        out += "?" + _PLACEHOLDER.sub(expander(lambda v: quote_plus(v, safe="")), query)
    return out


def _expand_placeholder(
    token: str,
    rng: random.Random,
    data: Callable[[str, str], str] | None,
    variables: Mapping[str, str] | None,
) -> str:
    if token.startswith("var:"):
        if variables is None:
            raise ValueError("{var:...} can only be used in the steps of a flow")
        name = token[4:]
        if name not in variables:
            from .flows import ExtractError

            raise ExtractError(f"variable {name!r} was not extracted")
        return variables[name]
    if token.startswith("data:"):
        ref = re.fullmatch(r"data:([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)", token)
        if ref is None or data is None:
            raise ValueError(f"bad placeholder {{{token}}}; use {{data:source.column}}")
        return data(ref.group(1), ref.group(2))
    if token == "uuid":
        return uuid.UUID(int=rng.getrandbits(128), version=4).hex
    im = _RANDOM_INT.match(token)
    if im:
        lo, hi = int(im.group(1)), int(im.group(2))
        if hi < lo:
            raise ValueError(f"placeholder {{{token}}}: B must be ≥ A")
        return str(rng.randint(lo, hi))
    cm = _RANDOM_CHOICE.match(token)
    if cm:
        return rng.choice(cm.group(1).split("|"))
    raise ValueError(
        f"unknown placeholder {{{token}}}; use a concrete value or "
        "{random_int:A:B}, {random_choice:a|b} or {uuid}"
    )

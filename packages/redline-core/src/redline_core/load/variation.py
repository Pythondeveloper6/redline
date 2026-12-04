"""What varies between requests: identities, data feeds and token refresh.

Three optional scenario blocks make the offered load look like many different users:

``identities`` / ``identities_file`` / ``identity_mode``
    Named sets of headers and cookies, one picked per request (``round_robin``,
    ``random`` or ``sticky``). Values may read the environment with ``${VAR}``, so secrets
    stay out of the scenario file. Only the identity *name* is ever recorded (as the
    ``identity`` trace tag and in the run summary), never a header or cookie value.
``data``
    CSV or JSON Lines files whose columns fill ``{data:source.column}`` in a request's
    path, headers and body. All references to one source within a request use the same row.
``auth``
    A token provider (a command, a token request or a Python callable) refreshed in each
    worker before the token expires, off the request path and outside the latency numbers.

Everything here is local: scenario files are trusted, and none of these keys is accepted
from the UI or the HTTP API (they can run a command and read files).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import csv
import importlib
import inspect
import json
import math
import os
import random
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .profile import ScenarioError, _unknown, parse_duration

__all__ = [
    "LOCAL_ONLY_KEYS",
    "AuthError",
    "AuthSpec",
    "DataSource",
    "Identity",
    "TokenManager",
    "identity_tag",
    "load_data_rows",
    "load_identities",
    "parse_auth",
    "parse_data_sources",
    "parse_identities",
]

#: Scenario keys that can run code or read files: refused from the UI and the HTTP API.
LOCAL_ONLY_KEYS = (
    "auth",
    "identities",
    "identities_file",
    "identity_mode",
    "data",
    "flows",
    "metric_sources",
)

IDENTITY_MODES = ("round_robin", "random", "sticky")
PICK_MODES = ("sequential", "random", "zipf")
MAX_ROWS = 1_000_000
MAX_IDENTITIES = 100_000
_NAME = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
_HEADER = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_COOKIE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DATA_REF = re.compile(r"^data:([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)$")


class AuthError(RuntimeError):
    """A token could not be obtained or refreshed."""


class DataColumnError(ValueError):
    """A requested data column does not exist."""


# ---------------------------------------------------------------------------- identities
_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_IDENTITY_REF = re.compile(r"\{identity:([A-Za-z_][A-Za-z0-9_]{0,63})\}")


@dataclass(frozen=True)
class Identity:
    name: str
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    #: Any other values of the identity (a user name, a password): used by the token
    #: request through ``{identity:field}`` and by a command as ``REDLINE_IDENTITY_<FIELD>``.
    fields: dict[str, str] = field(default_factory=dict)

    def request_headers(self) -> dict[str, str]:
        """Headers to send: the identity's headers plus its cookies as one ``Cookie``."""
        out = dict(self.headers)
        if self.cookies:
            out["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return out


def render_identity(text: str, identity: Identity | None) -> str:
    """Replace ``{identity:field}`` (``{identity:name}`` too) in ``text``."""
    if "{identity:" not in text:
        return text

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key == "name" and identity is not None:
            return identity.name
        if identity is None or key not in identity.fields:
            raise ValueError(f"the identity has no field {key!r}")
        return identity.fields[key]

    return _IDENTITY_REF.sub(sub, text)


def identity_tag(name: str) -> str:
    """The identity name made safe for the ``X-Redline-Run`` header and a trace tag."""
    return re.sub(r"[^A-Za-z0-9_.@-]", "_", name)[:64] or "identity"


def _expand_env(value: str, where: str) -> str:
    def sub(m: re.Match[str]) -> str:
        var = m.group(1)
        if var not in os.environ:
            raise ScenarioError(f"environment variable {var} is not set", where)
        return os.environ[var]

    return _ENV.sub(sub, value)


def _identity(raw: Any, where: str, *, expand: bool) -> Identity:
    if not isinstance(raw, Mapping):
        raise ScenarioError("must be a table/object with a name", where)
    _unknown(raw, {"name", "headers", "cookies", "fields"}, where)
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        raise ScenarioError(
            f"must be 1-64 letters, digits, '_', '.', '@' or '-' (got {name!r})", f"{where}.name"
        )
    parts: dict[str, dict[str, str]] = {}
    for key, pattern in (("headers", _HEADER), ("cookies", _COOKIE), ("fields", _FIELD)):
        value = raw.get(key) or {}
        if not isinstance(value, Mapping):
            raise ScenarioError("must be a table/object of names to values", f"{where}.{key}")
        out: dict[str, str] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not pattern.match(k):
                raise ScenarioError(f"invalid name {k!r}", f"{where}.{key}")
            if isinstance(v, bool) or not isinstance(v, (str, int, float)):
                raise ScenarioError("must be a string", f"{where}.{key}.{k}")
            text = str(v)
            if "\r" in text or "\n" in text:
                raise ScenarioError("must not contain a line break", f"{where}.{key}.{k}")
            out[k] = _expand_env(text, f"{where}.{key}.{k}") if expand else text
        parts[key] = out
    return Identity(
        name=name,
        headers=parts["headers"],
        cookies=parts["cookies"],
        fields=parts["fields"],
    )


def parse_identities(data: Mapping[str, Any]) -> tuple[tuple[dict[str, Any], ...], str | None, str]:
    """Validate the identity keys of a scenario (structure only; no file or env access).

    Returns ``(identities, identities_file, identity_mode)`` with the identities as the
    raw (still unexpanded) dicts; :func:`load_identities` resolves them.
    """
    raw = data.get("identities")
    items: tuple[dict[str, Any], ...] = ()
    if raw is not None:
        if not isinstance(raw, (list, tuple)) or not raw:
            raise ScenarioError("must be a non-empty list", "identities")
        if len(raw) > MAX_IDENTITIES:
            raise ScenarioError(f"at most {MAX_IDENTITIES} identities", "identities")
        for i, item in enumerate(raw):
            _identity(item, f"identities[{i}]", expand=False)  # shape only; env read at run time
        items = tuple(dict(i) for i in raw)
    path = data.get("identities_file")
    if path is not None and (not isinstance(path, str) or not path.strip()):
        raise ScenarioError(f"must be a file path (got {path!r})", "identities_file")
    mode = data.get("identity_mode", "round_robin")
    if mode not in IDENTITY_MODES:
        raise ScenarioError(
            f"must be one of {', '.join(IDENTITY_MODES)} (got {mode!r})", "identity_mode"
        )
    return items, (path.strip() if isinstance(path, str) else None), mode


def _read_rows(path: Path, where: str) -> list[dict[str, str]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ScenarioError(f"cannot read {path.name}: {exc.strerror or exc}", where) from None
    rows: list[dict[str, str]] = []
    if path.suffix.lower() in (".jsonl", ".ndjson"):
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                raise ScenarioError(f"{path.name} line {n} is not valid JSON", where) from None
            if not isinstance(obj, Mapping):
                raise ScenarioError(f"{path.name} line {n} must be an object", where)
            rows.append({str(k): ("" if v is None else str(v)) for k, v in obj.items()})
            if len(rows) > MAX_ROWS:
                raise ScenarioError(f"{path.name} has more than {MAX_ROWS} rows", where)
        return rows
    reader = csv.DictReader(text.splitlines())
    for row in reader:
        rows.append({str(k): (v or "") for k, v in row.items() if k is not None})
        if len(rows) > MAX_ROWS:
            raise ScenarioError(f"{path.name} has more than {MAX_ROWS} rows", where)
    return rows


def load_identities(
    items: Sequence[Mapping[str, Any]], file: str | None, base_dir: str | None = None
) -> list[Identity]:
    """Resolve the scenario's identities: inline ones, then the file's, ``${VAR}`` expanded.

    CSV columns: ``name``, ``header:<Header-Name>``, ``cookie:<name>``; any other column is an
    identity field (``{identity:column}`` in a token request). JSON Lines objects:
    ``{"name": ..., "headers": {...}, "cookies": {...}, "fields": {...}}``.
    """
    out = [_identity(item, f"identities[{i}]", expand=True) for i, item in enumerate(items)]
    if file:
        path = Path(file)
        if not path.is_absolute() and base_dir:
            path = Path(base_dir) / path
        rows = _read_rows(path, "identities_file")
        if path.suffix.lower() in (".jsonl", ".ndjson"):
            for i, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines()):
                if line.strip():
                    out.append(_identity(json.loads(line), f"identities_file[{i}]", expand=True))
        else:
            for i, row in enumerate(rows):
                headers = {k[7:]: v for k, v in row.items() if k.startswith("header:") and v}
                cookies = {k[7:]: v for k, v in row.items() if k.startswith("cookie:") and v}
                fields = {
                    k: v
                    for k, v in row.items()
                    if k and k != "name" and not k.startswith(("header:", "cookie:")) and v
                }
                out.append(
                    _identity(
                        {
                            "name": row.get("name", ""),
                            "headers": headers,
                            "cookies": cookies,
                            "fields": fields,
                        },
                        f"identities_file row {i + 2}",
                        expand=True,
                    )
                )
    names = [i.name for i in out]
    if len(set(names)) != len(names):
        dup = next(n for n in names if names.count(n) > 1)
        raise ScenarioError(f"identity names must be unique (duplicate {dup!r})", "identities")
    if len(out) > MAX_IDENTITIES:
        raise ScenarioError(f"at most {MAX_IDENTITIES} identities", "identities")
    return out


class IdentityPicker:
    """Chooses an identity per request: the same union order across all workers."""

    def __init__(
        self,
        identities: Sequence[Identity],
        mode: str,
        worker: int,
        workers: int,
        sticky_scope: str = "worker",
    ):
        self.identities = list(identities)
        self.mode = mode
        self.worker = worker
        self.workers = max(1, workers)
        self.sticky_scope = sticky_scope
        self._n = 0

    def pick(self, rng: random.Random) -> Identity:
        ids = self.identities
        if self.mode == "random":
            return rng.choice(ids)
        if self.mode == "sticky" and self.sticky_scope == "worker":
            # one identity per worker process (one virtual user per process)
            return ids[self.worker % len(ids)]
        # sticky with session scope: the next identity in turn for each arrival
        index = (self.worker + self._n * self.workers) % len(ids)
        self._n += 1
        return ids[index]


# ---------------------------------------------------------------------------- data feeds
@dataclass(frozen=True)
class DataSource:
    name: str
    file: str
    pick: str = "sequential"
    zipf_s: float = 1.1

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "file": self.file, "pick": self.pick}
        if self.pick == "zipf":
            out["zipf_s"] = self.zipf_s
        return out


def parse_data_sources(raw: Any, base_dir: str | None) -> tuple[DataSource, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ScenarioError("must be a non-empty list", "data")
    out: list[DataSource] = []
    for i, item in enumerate(raw):
        where = f"data[{i}]"
        if not isinstance(item, Mapping):
            raise ScenarioError("must be a table/object", where)
        _unknown(item, {"name", "file", "pick", "zipf_s"}, where)
        name = item.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            raise ScenarioError(
                f"must be 1-32 letters, digits, '_' or '-' (got {name!r})", f"{where}.name"
            )
        if any(d.name == name for d in out):
            raise ScenarioError(f"duplicate data source {name!r}", f"{where}.name")
        file = item.get("file")
        if not isinstance(file, str) or not file.strip():
            raise ScenarioError("is required: a CSV or JSON Lines file", f"{where}.file")
        pick = item.get("pick", "sequential")
        if pick not in PICK_MODES:
            raise ScenarioError(
                f"must be one of {', '.join(PICK_MODES)} (got {pick!r})", f"{where}.pick"
            )
        s = item.get("zipf_s", 1.1)
        if isinstance(s, bool) or not isinstance(s, (int, float)) or not 0 < s <= 10:
            raise ScenarioError(f"must be a number in (0, 10] (got {s!r})", f"{where}.zipf_s")
        path = Path(file)
        if not path.is_absolute() and base_dir:
            path = Path(base_dir) / path
        out.append(DataSource(name=name, file=str(path), pick=pick, zipf_s=float(s)))
    return tuple(out)


def load_data_rows(source: DataSource) -> list[dict[str, str]]:
    rows = _read_rows(Path(source.file), f"data.{source.name}.file")
    if not rows:
        raise ScenarioError("has no rows", f"data.{source.name}.file")
    return rows


class DataFeed:
    """Rows of the scenario's data sources, picked per request (seeded)."""

    def __init__(
        self,
        sources: Sequence[DataSource],
        worker: int,
        workers: int,
        rows: Mapping[str, list[dict[str, str]]] | None = None,
    ) -> None:
        self.sources = {s.name: s for s in sources}
        # ``rows`` come inline when a controller sent them (an agent reads no files)
        self.rows = {s.name: (rows[s.name] if rows else load_data_rows(s)) for s in sources}
        self.worker = worker
        self.workers = max(1, workers)
        self._n: dict[str, int] = {s.name: 0 for s in sources}
        self._cum: dict[str, list[float]] = {}
        for s in sources:
            if s.pick == "zipf":
                total, cum = 0.0, []
                for rank in range(1, len(self.rows[s.name]) + 1):
                    total += 1.0 / (rank**s.zipf_s)
                    cum.append(total)
                self._cum[s.name] = cum

    def check_columns(self, refs: Sequence[tuple[str, str]]) -> None:
        for source, column in refs:
            rows = self.rows.get(source)
            if rows is None:
                raise ScenarioError(f"unknown data source {source!r}", "data")
            if column not in rows[0]:
                raise ScenarioError(f"data source {source!r} has no column {column!r}", "data")

    def new_context(self, rng: random.Random) -> Callable[[str, str], str]:
        """A lookup for one request: every column of a source comes from one row."""
        chosen: dict[str, dict[str, str]] = {}

        def lookup(source: str, column: str) -> str:
            row = chosen.get(source)
            if row is None:
                row = chosen[source] = self._pick(source, rng)
            try:
                return row[column]
            except KeyError:
                raise DataColumnError(f"data source {source!r} has no column {column!r}") from None

        return lookup

    def _pick(self, name: str, rng: random.Random) -> dict[str, str]:
        rows = self.rows[name]
        source = self.sources[name]
        if source.pick == "random":
            return rows[rng.randrange(len(rows))]
        if source.pick == "zipf":
            cum = self._cum[name]
            x = rng.random() * cum[-1]
            lo, hi = 0, len(cum) - 1
            while lo < hi:
                mid = (lo + hi) // 2
                if cum[mid] < x:
                    lo = mid + 1
                else:
                    hi = mid
            return rows[lo]
        n = self._n[name]
        self._n[name] = n + 1
        return rows[(self.worker + n * self.workers) % len(rows)]


def data_refs(text: str) -> list[tuple[str, str]]:
    """The ``(source, column)`` pairs a string refers to with ``{data:source.column}``."""
    out = []
    for token in re.findall(r"\{([^{}]*)\}", text):
        m = _DATA_REF.match(token.strip())
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def render_data(text: str, lookup: Callable[[str, str], str] | None) -> str:
    """Replace ``{data:source.column}`` in ``text`` using ``lookup``."""
    if lookup is None or "{data:" not in text:
        return text

    def sub(m: re.Match[str]) -> str:
        ref = _DATA_REF.match(m.group(1).strip())
        return lookup(ref.group(1), ref.group(2)) if ref else m.group(0)

    return re.sub(r"\{(data:[^{}]*)\}", sub, text)


def render_value(value: Any, lookup: Callable[[str, str], str] | None) -> Any:
    """:func:`render_data` through nested JSON values (strings only)."""
    if lookup is None:
        return value
    if isinstance(value, str):
        return render_data(value, lookup)
    if isinstance(value, list):
        return [render_value(v, lookup) for v in value]
    if isinstance(value, Mapping):
        return {k: render_value(v, lookup) for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------- auth
@dataclass(frozen=True)
class AuthSpec:
    provider: str  # "command" | "request" | "python"
    command: tuple[str, ...] = ()
    request: dict[str, Any] = field(default_factory=dict)
    callable: str | None = None
    extract: str | None = None  # dotted JSON path, e.g. "data.access_token"
    expires_extract: str | None = None  # dotted JSON path of a lifetime in seconds
    ttl_s: float | None = None
    header: str = "Authorization"
    prefix: str = "Bearer "
    refresh_before_s: float = 30.0
    timeout_s: float = 30.0
    #: One token per identity (the request can use ``{identity:field}``), not one for all.
    per_identity: bool = False
    max_concurrent_refresh: int = 4
    #: Stop the run when this share of the responses is 401 for three seconds; 0 turns it off.
    fail_on_401_ratio: float = 0.5

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"provider": self.provider, "header": self.header}
        if self.command:
            out["command"] = list(self.command)
        if self.request:
            out["request"] = dict(self.request)
        if self.callable:
            out["callable"] = self.callable
        out["timeout_s"] = self.timeout_s
        for key in ("extract", "expires_extract", "ttl_s"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        out["prefix"] = self.prefix
        out["refresh_before_s"] = self.refresh_before_s
        if self.per_identity or self.max_concurrent_refresh != 4 or self.fail_on_401_ratio != 0.5:
            out["per_identity"] = self.per_identity
            out["max_concurrent_refresh"] = self.max_concurrent_refresh
            out["fail_on_401_ratio"] = self.fail_on_401_ratio
        return out


_AUTH_KEYS = {
    "provider",
    "command",
    "request",
    "callable",
    "extract",
    "expires_extract",
    "ttl_s",
    "header",
    "prefix",
    "refresh_before_s",
    "timeout_s",
    "per_identity",
    "max_concurrent_refresh",
    "fail_on_401_ratio",
}


def parse_auth(raw: Any) -> AuthSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ScenarioError("must be a table/object", "auth")
    _unknown(raw, _AUTH_KEYS, "auth")
    provider = raw.get("provider")
    if provider not in ("command", "request", "python"):
        raise ScenarioError(
            f"must be command, request or python (got {provider!r})", "auth.provider"
        )
    command: tuple[str, ...] = ()
    request: dict[str, Any] = {}
    target: str | None = None
    if provider == "command":
        cmd = raw.get("command")
        if (
            not isinstance(cmd, (list, tuple))
            or not cmd
            or any(not isinstance(c, str) or not c for c in cmd)
        ):
            raise ScenarioError(
                "must be a list of program and arguments (no shell)", "auth.command"
            )
        command = tuple(cmd)
    elif provider == "request":
        req = raw.get("request")
        if not isinstance(req, Mapping):
            raise ScenarioError("must be a table with method and path", "auth.request")
        _unknown(req, {"method", "path", "headers", "json", "body", "base_url"}, "auth.request")
        path = req.get("path")
        base = req.get("base_url")
        if base is not None:
            from .scenario import validate_base_url

            base = validate_base_url(base, "auth.request.base_url")
        if not isinstance(path, str) or not (path.startswith("/") or base):
            raise ScenarioError("must be a path starting with '/'", "auth.request.path")
        method = str(req.get("method", "POST")).upper()
        if method not in ("GET", "POST", "PUT", "PATCH"):
            raise ScenarioError(f"unsupported method {method!r}", "auth.request.method")
        request = {**dict(req), "method": method}
    else:
        target = raw.get("callable")
        if not isinstance(target, str) or not re.fullmatch(r"[\w.]+:[\w.]+", target):
            raise ScenarioError("must look like 'package.module:function'", "auth.callable")
    ttl = raw.get("ttl_s")
    ttl_s = parse_duration(ttl, "auth.ttl_s") if ttl is not None else None
    before = raw.get("refresh_before_s", 30.0)
    refresh_before = parse_duration(before, "auth.refresh_before_s") if before else 0.0
    timeout = parse_duration(raw.get("timeout_s", 30.0), "auth.timeout_s")
    header = raw.get("header", "Authorization")
    if not isinstance(header, str) or not _HEADER.match(header):
        raise ScenarioError(f"invalid header name {header!r}", "auth.header")
    prefix = raw.get("prefix", "Bearer ")
    if not isinstance(prefix, str) or "\n" in prefix or "\r" in prefix:
        raise ScenarioError("must be a string", "auth.prefix")
    for key in ("extract", "expires_extract"):
        v = raw.get(key)
        if v is not None and (not isinstance(v, str) or not re.fullmatch(r"[\w.\[\]-]+", v)):
            raise ScenarioError("must be a dotted path such as 'data.token'", f"auth.{key}")
    per_identity = raw.get("per_identity", False)
    if not isinstance(per_identity, bool):
        raise ScenarioError("must be true or false", "auth.per_identity")
    concurrent = raw.get("max_concurrent_refresh", 4)
    if isinstance(concurrent, bool) or not isinstance(concurrent, int) or not 1 <= concurrent <= 64:
        raise ScenarioError("must be an integer from 1 to 64", "auth.max_concurrent_refresh")
    ratio = raw.get("fail_on_401_ratio", 0.5)
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1:
        raise ScenarioError("must be a number from 0 to 1", "auth.fail_on_401_ratio")
    return AuthSpec(
        provider=provider,
        command=command,
        request=request,
        callable=target,
        extract=raw.get("extract"),
        expires_extract=raw.get("expires_extract"),
        ttl_s=ttl_s,
        header=header,
        prefix=prefix,
        refresh_before_s=refresh_before,
        timeout_s=timeout,
        per_identity=per_identity,
        max_concurrent_refresh=concurrent,
        fail_on_401_ratio=float(ratio),
    )


def _render_identity_json(value: Any, identity: Identity | None) -> Any:
    if isinstance(value, str):
        return render_identity(value, identity)
    if isinstance(value, list):
        return [_render_identity_json(v, identity) for v in value]
    if isinstance(value, Mapping):
        return {k: _render_identity_json(v, identity) for k, v in value.items()}
    return value


def _jwt_lifetime(token: str) -> float | None:
    """Seconds until a JWT's ``exp`` claim, read without checking the signature."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, binascii.Error):
        return None
    exp = payload.get("exp") if isinstance(payload, dict) else None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return None
    return float(exp) - time.time()


class TokenPool:
    """One token per identity: fetched the first time the identity sends, refreshed before it
    expires, and never shared between identities. Token values are never logged."""

    def __init__(self, spec: AuthSpec, base_url: str | None, identities: Sequence[Identity]):
        self.spec = spec
        self.base_url = base_url
        self._identities = {i.name: i for i in identities}
        self._managers: dict[str, TokenManager] = {}
        self._gate: asyncio.Semaphore | None = None

    def _manager(self, identity: Identity) -> TokenManager:
        manager = self._managers.get(identity.name)
        if manager is None:
            manager = self._managers[identity.name] = TokenManager(self.spec, self.base_url)
        return manager

    def _gate_for_refresh(self) -> asyncio.Semaphore:
        if self._gate is None:
            self._gate = asyncio.Semaphore(self.spec.max_concurrent_refresh)
        return self._gate

    async def header(self, identity: Identity) -> tuple[str, str] | None:
        """The identity's current header; fetched first when it has none or it has expired."""
        manager = self._manager(identity)
        if manager.expired():
            async with self._gate_for_refresh():
                await manager.refresh_if_expired(identity)
        return manager.header()

    async def refresh_due(self) -> None:
        """Refresh every identity whose token is due. Raises :class:`AuthError` on a failure."""
        for name, manager in list(self._managers.items()):
            wait = manager.due_in()
            if wait is not None and wait <= 0 and manager.used_recently():
                async with self._gate_for_refresh():
                    try:
                        await manager.refresh_if_due(self._identities[name])
                    except AuthError as exc:
                        raise AuthError(f"identity {name}: {exc}") from None


def _dig(obj: Any, path: str) -> Any:
    for part in re.findall(r"[^.\[\]]+", path):
        if isinstance(obj, Mapping):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


class TokenManager:
    """Fetches the token and keeps it fresh. The token is never logged or put in a message."""

    def __init__(self, spec: AuthSpec, base_url: str | None = None) -> None:
        self.spec = spec
        self.base_url = base_url
        self.value: str | None = None
        self.expires_at: float | None = None  # monotonic
        self.lifetime: float | None = None  # seconds the current token was given
        self.issued_at: float | None = None  # monotonic time it was fetched
        self.last_used: float | None = None
        self._refresh_lock = asyncio.Lock()

    def header(self) -> tuple[str, str] | None:
        if self.value is None:
            return None
        self.last_used = time.monotonic()
        return self.spec.header, f"{self.spec.prefix}{self.value}"

    def expired(self) -> bool:
        return self.value is None or (
            self.expires_at is not None and time.monotonic() >= self.expires_at
        )

    def used_recently(self) -> bool:
        return (
            self.last_used is not None
            and self.lifetime is not None
            and time.monotonic() - self.last_used < self.lifetime
        )

    async def refresh_if_expired(self, identity: Identity | None = None) -> None:
        if self.expired():
            async with self._refresh_lock:
                if self.expired():
                    await self.refresh(identity)

    async def refresh_if_due(self, identity: Identity | None = None) -> None:
        async with self._refresh_lock:
            wait = self.due_in()
            if wait is not None and wait <= 0:
                await self.refresh(identity)

    def due_in(self) -> float | None:
        """Seconds until the next refresh is needed (``None``: the token does not expire).

        A lifetime shorter than ``refresh_before_s`` cannot be refreshed that early, so the
        refresh is due at half the lifetime, and never more than once a second."""
        if self.expires_at is None:
            return None
        now = time.monotonic()
        if self.lifetime is not None and self.lifetime <= self.spec.refresh_before_s:
            issued = self.issued_at if self.issued_at is not None else now
            return max(0.0, issued + max(1.0, self.lifetime / 2) - now)
        return max(0.0, self.expires_at - self.spec.refresh_before_s - now)

    async def refresh(self, identity: Identity | None = None) -> None:
        spec = self.spec
        started = time.monotonic()
        try:
            if spec.provider == "command":
                raw = await self._run_command(identity)
            elif spec.provider == "request":
                raw = await self._call_request(identity)
            else:
                raw = await asyncio.wait_for(self._call_python(identity), spec.timeout_s)
        except AuthError:
            raise
        except Exception as exc:  # never include the message: it may quote the credential
            raise AuthError(f"{spec.provider} provider failed: {type(exc).__name__}") from None
        token, lifetime = self._parse(raw, infer_jwt=False)
        ttl = lifetime if lifetime is not None else spec.ttl_s
        now = time.monotonic()
        if ttl is None:
            ttl = _jwt_lifetime(token)
            started = now
        expires_at = started + ttl if ttl is not None else None
        if expires_at is not None and expires_at <= now:
            raise AuthError("the provider returned an expired token")
        self.value = token
        self.issued_at = started
        self.lifetime = ttl
        self.expires_at = expires_at

    def _parse(self, raw: Any, *, infer_jwt: bool = True) -> tuple[str, float | None]:
        spec = self.spec
        lifetime: float | None = None
        if isinstance(raw, tuple):  # python provider: (token, ttl_s)
            raw, lifetime = raw[0], (float(raw[1]) if len(raw) > 1 and raw[1] else None)
        if isinstance(raw, str) and spec.extract:
            try:
                raw = json.loads(raw)
            except ValueError:
                raise AuthError("the token response is not JSON") from None
        if spec.extract:
            token = _dig(raw, spec.extract)
            if spec.expires_extract:
                found = _dig(raw, spec.expires_extract)
                if isinstance(found, (int, float)) and not isinstance(found, bool) and found > 0:
                    lifetime = float(found)
        else:
            token = raw
        if not isinstance(token, str) or not token.strip() or "\n" in token.strip():
            raise AuthError("the provider returned no usable token")
        if lifetime is not None and not math.isfinite(lifetime):
            lifetime = None
        token = token.strip()
        if infer_jwt and lifetime is None:  # a JWT says when it expires
            lifetime = _jwt_lifetime(token)
        return token, lifetime

    async def _run_command(self, identity: Identity | None = None) -> str:
        env = None
        if identity is not None:  # the command learns which identity it is fetching for
            env = {**os.environ, "REDLINE_IDENTITY": identity.name}
            for key, value in identity.fields.items():
                env[f"REDLINE_IDENTITY_{key.upper()}"] = value
        proc = await asyncio.create_subprocess_exec(
            *self.spec.command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self.spec.timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            raise AuthError("the command timed out") from None
        if proc.returncode != 0:
            raise AuthError(f"the command exited with status {proc.returncode}")
        return out.decode("utf-8", "replace").strip()

    async def _call_request(self, identity: Identity | None = None) -> Any:
        import httpx

        req = dict(self.spec.request)
        base = req.get("base_url") or self.base_url
        headers = {k: render_identity(v, identity) for k, v in (req.get("headers") or {}).items()}
        kwargs: dict[str, Any] = {"headers": headers}
        if "json" in req:
            kwargs["json"] = _render_identity_json(req["json"], identity)
        elif req.get("body") is not None:
            kwargs["content"] = render_identity(str(req["body"]), identity).encode()
        path = render_identity(req["path"], identity)
        async with httpx.AsyncClient(base_url=base, timeout=self.spec.timeout_s) as client:
            response = await client.request(req["method"], path, **kwargs)
        if response.status_code >= 400:
            raise AuthError(f"the token endpoint answered HTTP {response.status_code}")
        return response.text

    async def _call_python(self, identity: Identity | None = None) -> Any:
        module, _, attr = str(self.spec.callable).partition(":")
        fn = getattr(importlib.import_module(module), attr)
        args = ()
        if identity is not None:
            payload = {**identity.fields, "name": identity.name}
            try:
                inspect.signature(fn).bind(payload)
            except (TypeError, ValueError):
                pass  # zero-argument providers remain supported
            else:
                args = (payload,)
        if asyncio.iscoroutinefunction(fn):
            return await fn(*args)
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

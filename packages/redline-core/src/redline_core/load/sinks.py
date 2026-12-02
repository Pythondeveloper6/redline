"""Where a run's results go.

The engine talks to a :class:`RunSink`: ``start(meta)`` once, ``step(run_id, step)`` after
every completed step, ``finish(run_id, status, summary)`` once at the end (also after a
failure or a stop). Implementations:

* :class:`StoreSink` – the Redline store (``save_run`` / ``save_run_step`` /
  ``finish_run``, ``CONTRACT.md`` section 11), so the run shows up in the UI.
* :class:`JsonSink` – one JSON document, rewritten after every step.
* :class:`MemorySink` – keeps everything in memory (tests, embedding).

Sink errors are logged and never stop a run.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..redact import MASK
from .analysis import StepResult

__all__ = [
    "HttpSink",
    "JsonSink",
    "MemorySink",
    "MultiSink",
    "RegisterError",
    "RunMeta",
    "RunSink",
    "StoreSink",
    "redact_config",
    "store_supports_runs",
]

log = logging.getLogger("redline.load")

STORE_RUN_METHODS = ("save_run", "save_run_step", "finish_run")


_PLACEHOLDER = re.compile(r"\{identity:[A-Za-z_][A-Za-z0-9_]{0,63}\}")


def _masked_template(value: Any) -> Any:
    """A value of the token request with every literal part masked and every
    ``{identity:field}`` placeholder kept (it names where the value comes from)."""
    if isinstance(value, Mapping):
        return {k: _masked_template(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_masked_template(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if not isinstance(value, str):
        return MASK
    out: list[str] = []
    pos = 0
    for m in _PLACEHOLDER.finditer(value):
        if m.start() > pos:
            out.append(MASK)
        out.append(m.group(0))
        pos = m.end()
    if pos < len(value):
        out.append(MASK)
    return "".join(out)


def redact_config(config: Mapping[str, Any], redactor: Any = None) -> dict[str, Any]:
    """A run config (a scenario dict) safe to store and serve: header values whose name is
    in ``redact_headers`` or matches ``redact_keys`` (scenario and per-request headers),
    secret keys of JSON/form bodies, and secrets in ``base_url``/``path``/``name`` are
    masked.

    Only the background process gets the raw values (``<id>.scenario.json``, mode 0600,
    deleted when the run ends).
    """
    from ..redact import Redactor

    r = redactor if redactor is not None else Redactor()
    out = dict(config)

    def headers(value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        masked = r.headers(value)
        return {k: MASK if r.is_secret_key(k) else v for k, v in masked.items()}

    if "headers" in out:
        out["headers"] = headers(out["headers"])
    if isinstance(out.get("base_url"), str):
        out["base_url"] = r.url(out["base_url"])

    def request(item: Any) -> Any:
        if not isinstance(item, Mapping):
            return item
        item = dict(item)
        if "headers" in item:
            item["headers"] = headers(item["headers"])
        if isinstance(item.get("path"), str):
            item["path"] = r.url(item["path"])
        if isinstance(item.get("name"), str):  # defaults to "METHOD path"
            item["name"] = r.text(item["name"])
        if "json" in item:
            item["json"] = r.mapping(item["json"])
        if isinstance(item.get("body"), str):
            hdrs = item.get("headers")
            hdrs = hdrs if isinstance(hdrs, Mapping) else {}
            ctype = next((v for k, v in hdrs.items() if k.lower() == "content-type"), None)
            item["body"] = r.body(item["body"], ctype)[0]
        return item

    def identity(item: Any) -> Any:
        if not isinstance(item, Mapping):
            return item
        item = dict(item)
        if "headers" in item:
            item["headers"] = headers(item["headers"])
        for key in ("cookies", "fields"):  # values are secrets as far as a store is concerned
            if isinstance(item.get(key), Mapping):
                item[key] = dict.fromkeys(item[key], MASK)
        return item

    if isinstance(out.get("identities"), (list, tuple)):
        out["identities"] = [identity(item) for item in out["identities"]]
    requests = out.get("requests")
    if isinstance(requests, (list, tuple)):
        out["requests"] = [request(item) for item in requests]
    flows = out.get("flows")
    if isinstance(flows, (list, tuple)):
        out["flows"] = [
            {**f, "steps": [request(s) for s in f.get("steps", ())]}
            if isinstance(f, Mapping)
            else f
            for f in flows
        ]
    for table in (out.get("auth"),):
        request = table.get("request") if isinstance(table, Mapping) else None
        if isinstance(request, Mapping):
            for key in ("path", "base_url"):  # a token or userinfo can sit in the URL
                if isinstance(request.get(key), str):
                    request = {**request, key: r.url(request[key])}
            table = {**table, "request": request}
            out["auth"] = table
    for req in [
        *(out.get("requests") or ()),
        *(s for f in out.get("flows") or () for s in f.get("steps", ())),
    ]:
        if isinstance(req, dict) and isinstance(req.get("messages"), list):
            req["messages"] = [
                r.text(m) if isinstance(m, str) else r.mapping(m) if isinstance(m, Mapping) else m
                for m in req["messages"]
            ]
    identities = out.get("identities")
    if isinstance(identities, (list, tuple)):
        # identity headers and cookies are credentials by nature: keep only the names
        out["identities"] = [
            {
                **{k: v for k, v in i.items() if k not in ("headers", "cookies")},
                **{
                    key: dict.fromkeys(i[key], MASK)
                    for key in ("headers", "cookies")
                    if isinstance(i.get(key), Mapping)
                },
            }
            if isinstance(i, Mapping)
            else i
            for i in identities
        ]
    auth = out.get("auth")
    if isinstance(auth, Mapping):
        auth = dict(auth)
        command = auth.get("command")
        if isinstance(command, (list, tuple)) and command:
            auth["command"] = [command[0], *([MASK] if len(command) > 1 else [])]
        request = auth.get("request")
        if isinstance(request, Mapping):
            request = dict(request)
            # every literal value of the token request is a credential as far as a store is
            # concerned, whatever its name; only {identity:field} placeholders stay visible
            if "headers" in request and isinstance(request["headers"], Mapping):
                request["headers"] = {k: _masked_template(v) for k, v in request["headers"].items()}
            if "json" in request:
                request["json"] = _masked_template(request["json"])
            if request.get("body") is not None:
                request["body"] = _masked_template(request["body"])
            auth["request"] = request
        out["auth"] = auth
    return out


@dataclass
class RunMeta:
    id: str
    name: str
    created_at: float
    config: dict[str, Any] = field(default_factory=dict)
    status: str = "running"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at,
            "finished_at": None,
            "status": self.status,
            "config": self.config,
            "summary": None,
        }


@runtime_checkable
class RunSink(Protocol):
    def start(self, meta: RunMeta) -> None: ...

    def step(self, run_id: str, step: StepResult) -> None: ...

    def finish(self, run_id: str, status: str, summary: dict[str, Any]) -> None: ...


class MemorySink:
    """Keeps the run in memory: ``meta``, ``steps``, ``status``, ``summary``."""

    def __init__(self) -> None:
        self.meta: RunMeta | None = None
        self.steps: list[StepResult] = []
        self.status: str | None = None
        self.summary: dict[str, Any] | None = None

    def start(self, meta: RunMeta) -> None:
        self.meta = meta

    def step(self, run_id: str, step: StepResult) -> None:
        self.steps.append(step)

    def finish(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        self.status = status
        self.summary = summary


class JsonSink:
    """Writes ``{run, steps, status, summary}`` to ``path`` (atomically) after every event.

    Steps carry their histograms base64-encoded (``hist``, ``service_hist``) so the file can
    be re-analysed or imported later.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = os.fspath(path)
        self._doc: dict[str, Any] = {}

    def start(self, meta: RunMeta) -> None:
        self._doc = {"run": meta.to_dict(), "steps": [], "status": "running", "summary": None}
        self._write()

    def step(self, run_id: str, step: StepResult) -> None:
        self._doc.setdefault("steps", []).append(step.to_dict(include_hist=True))
        self._write()

    def finish(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        import time

        self._doc["status"] = status
        self._doc["summary"] = summary
        run = self._doc.setdefault("run", {"id": run_id})
        run["status"] = status
        run["finished_at"] = time.time()
        run["summary"] = summary
        self._write()

    def _write(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".redline-run-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._doc, fh, indent=2, default=str)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def store_supports_runs(store: Any) -> bool:
    """True when ``store`` has the run methods of ``CONTRACT.md`` section 11."""
    return all(callable(getattr(store, name, None)) for name in STORE_RUN_METHODS)


class StoreSink:
    """Writes the run into a Redline store.

    It writes the store's own row types (:mod:`redline_core.runs`): a
    :class:`~redline_core.runs.Run`
    on start, one :class:`~redline_core.runs.RunStep` per finished step, then
    ``store.finish_run(run_id, status, summary)`` with ``status`` one of ``done``, ``stopped``,
    ``failed`` and the summary of :func:`~redline_core.load.analysis.analyze`.
    """

    def __init__(self, store: Any, *, close: bool = False) -> None:
        if not store_supports_runs(store):
            raise TypeError(
                f"{type(store).__name__} does not implement save_run/save_run_step/finish_run"
            )
        self.store = store
        self._close = close

    def start(self, meta: RunMeta) -> None:
        from ..runs import Run

        row = meta.to_dict()
        self.store.save_run(
            Run(
                id=row["id"],
                name=row.get("name") or "",
                status="running",
                config=row.get("config") or {},
                created_at=row["created_at"],
            )
        )

    def step(self, run_id: str, step: StepResult) -> None:
        self.store.save_run_step(run_id, self.step_row(step))

    def save_metrics(self, run_id: str, step: int, values: dict[str, float], ts: float) -> None:
        self.store.save_run_metrics(run_id, step, values, pid=0, ts=ts)

    def resource_report(self, run_id: str, knee_step: int | None) -> dict[str, Any] | None:
        """Per-step resource metrics the application sampled, and the limiting resource."""
        from ..run_metrics import aggregate, limiting_resource

        samples = getattr(self.store, "run_metric_samples", None)
        if not callable(samples):
            return None
        per_step = aggregate(samples(run_id))
        if not per_step:
            return None
        return {"steps": per_step, "limiting_resource": limiting_resource(per_step, knee_step)}

    def has_run_trace(self, run_id: str) -> bool:
        """Whether a trace tagged with this run is in the store (the recording probe)."""
        from ..storage.base import Filters

        page = self.store.list(Filters(tag=("run_id", run_id)), limit=1)
        return bool(page.items)

    def finish(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        try:
            self.store.finish_run(run_id, status, summary)
        finally:
            if self._close:
                self.store.close()

    @staticmethod
    def step_row(step: StepResult) -> Any:
        from ..runs import RunStep

        return RunStep(
            step=step.step,
            target_rps=step.target_rps,
            started_at=step.started_at,
            ended_at=step.ended_at,
            achieved_rps=round(step.achieved_rps, 3),
            sent=step.sent,
            ok=step.ok,
            errors=step.errors,
            dropped=step.dropped,
            hist=step.hist.copy(),
            error_breakdown=dict(step.error_breakdown),
        )


class MultiSink:
    """Fans out to several sinks; one failing sink is logged and does not affect others."""

    def __init__(self, sinks: Iterable[RunSink]) -> None:
        self.sinks = [s for s in sinks if s is not None]

    def _each(self, method: str, *args: Any) -> None:
        for sink in self.sinks:
            try:
                getattr(sink, method)(*args)
            except Exception:  # never let a sink kill the run
                log.exception("redline load: %s.%s failed", type(sink).__name__, method)

    def start(self, meta: RunMeta) -> None:
        self._each("start", meta)

    def save_metrics(self, run_id: str, step: int, values: dict[str, float], ts: float) -> None:
        for sink in self.sinks:
            if callable(getattr(sink, "save_metrics", None)):
                try:
                    sink.save_metrics(run_id, step, values, ts)
                except Exception:
                    log.exception("redline load: %s.save_metrics failed", type(sink).__name__)

    def resource_report(self, run_id: str, knee_step: int | None) -> dict[str, Any] | None:
        """The resource samples of the run. One sink's report is returned as it is; several
        (one run registered with several applications) are merged step by step and the
        limiting resource is worked out again from the merged samples. Sinks that cannot hold
        metrics are skipped."""
        from ..run_metrics import limiting_resource
        from .merge import merge_resource_steps

        reports: list[dict[str, Any]] = []
        for sink in self.sinks:
            method = getattr(sink, "resource_report", None)
            if not callable(method):
                continue
            try:
                report = method(run_id, knee_step)
            except Exception:
                log.exception("redline load: %s.resource_report failed", type(sink).__name__)
                continue
            if report:
                reports.append(report)
        if not reports:
            return None
        if len(reports) == 1:
            return reports[0]
        steps = merge_resource_steps([r.get("steps") or [] for r in reports])
        return {"steps": steps, "limiting_resource": limiting_resource(steps, knee_step)}

    def _trace_sinks(self) -> list[Any]:
        return [s for s in self.sinks if callable(getattr(s, "has_run_trace", None))]

    def missing_applications(self, run_id: str) -> list[str]:
        """The labels of the registered applications that hold no trace tagged with the run.
        Used after a failed recording probe, to say which application did not record it."""
        missing = []
        for sink in self._trace_sinks():
            try:
                found = bool(sink.has_run_trace(run_id))
            except Exception:  # an application that cannot be asked has not recorded it
                found = False
            if not found:
                missing.append(str(getattr(sink, "label", type(sink).__name__)))
        return missing

    def has_run_trace(self, run_id: str) -> bool:
        """Whether every registered application recorded a trace tagged with the run."""
        return bool(self._trace_sinks()) and not self.missing_applications(run_id)

    def bottlenecks(self, run_id: str) -> dict[str, Any] | None:
        """One bottleneck table for the run, merged over the applications that have one."""
        from .merge import merge_bottlenecks

        parts = []
        for sink in self.sinks:
            method = getattr(sink, "bottlenecks", None)
            if not callable(method):
                continue
            try:
                payload = method(run_id)
            except Exception:
                log.exception("redline load: %s.bottlenecks failed", type(sink).__name__)
                continue
            if payload:
                parts.append((str(getattr(sink, "label", type(sink).__name__)), payload))
        return merge_bottlenecks(parts) if parts else None

    def step(self, run_id: str, step: StepResult) -> None:
        self._each("step", run_id, step)

    def finish(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        self._each("finish", run_id, status, summary)


def _mask_userinfo(url: str) -> str:
    from ..storage.postgres import mask_url

    return mask_url(url)


class RegisterError(RuntimeError):
    """The application refused or could not be reached for a remote run registration."""


class HttpSink:
    """Registers the run with the application over HTTP instead of writing a store.

    For a generator on another host (or an application in a container) with no shared
    store. The application must run with ``accept_remote_runs`` on; ``base`` is where its
    Redline UI is mounted (``https://app.example/_redline``) and ``token`` is the Redline
    access token. The token goes only in the ``Authorization`` header and is never logged.
    """

    def __init__(
        self,
        base: str,
        token: str | None = None,
        *,
        client: Any = None,
        timeout: float = 10.0,
    ) -> None:
        self.base = base.rstrip("/")
        self._shown = _mask_userinfo(self.base)
        self._token = token
        if client is None:
            import httpx

            client = httpx.Client(timeout=timeout)
        self._client = client
        self.clock_offset_ms: float | None = None

    @property
    def label(self) -> str:
        """The application's Redline mount, with any password removed (for messages)."""
        return self._shown

    def _call(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        missing_ok: bool = False,
    ) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            response = self._client.request(
                method, f"{self.base}/{path}", json=body, headers=headers
            )
        except Exception as exc:
            raise RegisterError(
                f"cannot reach the application at {self._shown}: {type(exc).__name__}"
            ) from None
        if missing_ok and response.status_code == 404:
            return None
        if response.status_code >= 400:
            code = ""
            try:
                code = response.json().get("error", {}).get("code", "")
            except Exception:
                pass
            hint = {
                "remote_runs_disabled": " (turn on the accept_remote_runs setting)",
                "read_only": " (the application is read-only)",
                "feature_disabled": " (the load feature is switched off)",
            }.get(code, "")
            raise RegisterError(
                f"the application answered HTTP {response.status_code} {code}".rstrip() + hint
            )
        return response

    def preflight(self) -> None:
        """Fail early: the application is reachable and accepts this token."""
        started = time.time()
        response = self._call("GET", "api/meta")
        ended = time.time()
        try:
            meta = response.json()
        except Exception:
            meta = None
        if not isinstance(meta, Mapping) or "version" not in meta:
            raise RegisterError(
                f"{self._shown} does not look like a Redline mount (api/meta has no version)"
            )

        stamp = meta.get("server_epoch")
        if type(stamp) in (float, int) and math.isfinite(stamp) and 0 <= ended - started <= 0.1:
            self.clock_offset_ms = (stamp - (started + ended) / 2) * 1000
        else:
            self.clock_offset_ms = None

    def has_run_trace(self, run_id: str) -> bool:
        """Whether the application holds a trace tagged with this run (the recording probe)."""
        from urllib.parse import quote

        response = self._call("GET", f"api/traces?tag=run_id:{quote(run_id, safe='')}&limit=1")
        data = response.json()
        return bool(isinstance(data, Mapping) and data.get("items"))

    def bottlenecks(self, run_id: str) -> dict[str, Any] | None:
        """This application's bottleneck table for the run (``None`` when it has none)."""
        data = self._call("GET", f"api/runs/{run_id}/bottlenecks", missing_ok=True)
        if data is None:
            return None
        payload = data.json()
        return payload if isinstance(payload, Mapping) else None

    def save_metrics(self, run_id: str, step: int, values: dict[str, float], ts: float) -> None:
        self._call("POST", f"api/runs/{run_id}/metrics", {"step": step, "values": values, "ts": ts})

    def resource_report(self, run_id: str, knee_step: int | None) -> dict[str, Any] | None:
        data = self._call("GET", f"api/runs/{run_id}/metrics").json()
        if not isinstance(data, Mapping) or not data.get("steps"):
            return None
        return {"steps": data["steps"], "limiting_resource": data.get("limiting_resource")}

    def start(self, meta: RunMeta) -> None:
        row = meta.to_dict()
        config = dict(meta.config)
        if self.clock_offset_ms is not None:
            config["clock_offset_ms"] = self.clock_offset_ms
        self._call(
            "POST",
            "api/runs/register",
            {
                "id": row["id"],
                "name": row.get("name") or "",
                "created_at": row["created_at"],
                "config": config,
            },
        )

    def step(self, run_id: str, step: StepResult) -> None:
        import base64

        row = StoreSink.step_row(step)
        self._call(
            "POST",
            f"api/runs/{run_id}/steps",
            {
                "step": row.step,
                "target_rps": row.target_rps,
                "started_at": row.started_at,
                "ended_at": row.ended_at,
                "achieved_rps": row.achieved_rps,
                "sent": row.sent,
                "ok": row.ok,
                "errors": row.errors,
                "dropped": row.dropped,
                "hist": base64.b64encode(row.hist.to_bytes()).decode("ascii"),
                "error_breakdown": row.error_breakdown,
            },
        )

    def finish(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        try:
            self._call("POST", f"api/runs/{run_id}/finish", {"status": status, "summary": summary})
        finally:
            self.close()

    def close(self) -> None:
        """Release the HTTP client (``finish`` does this for a registered run)."""
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

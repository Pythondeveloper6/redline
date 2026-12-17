"""The recorded data model: :class:`Trace` → :class:`Span` tree, plus :class:`Issue`.

One HTTP request becomes one :class:`Trace`. Everything that happened while serving it
(SQL queries, cache calls, outbound HTTP, template renders, user ``span()`` blocks) is a
flat list of :class:`Span` objects whose ``parent_id`` links rebuild the tree::

    Trace  GET /orders/42/  200  83.1 ms
    ├─ Span view      shop.views.order_detail
    │  ├─ Span sql    SELECT … FROM shop_order WHERE id = ?
    │  └─ Span sql    SELECT … FROM shop_orderitem WHERE order_id = ?   (×24 → N+1)
    └─ Span template  shop/order_detail.html

Every class round-trips through JSON with ``to_dict()`` / ``from_dict()``; the dict shape
is the wire format in ``CONTRACT.md`` §1–2 and is what the UI reads. Times are floats:
``start_ms`` is milliseconds since the trace started, ``duration_ms`` is milliseconds and
``started_at`` is a Unix timestamp in seconds.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Any, Literal, cast

__all__ = [
    "FRAMEWORKS",
    "ISSUE_KINDS",
    "SEVERITIES",
    "SPAN_KINDS",
    "Callsite",
    "Frame",
    "Framework",
    "Issue",
    "IssueKind",
    "LogRecord",
    "Severity",
    "Span",
    "SpanKind",
    "Suggestion",
    "Trace",
    "new_id",
]

SpanKind = Literal[
    "sql",
    "cache",
    "http_out",
    "template",
    "middleware",
    "view",
    "custom",
    "serializer",
    "resolver",
    "transaction",
    "blocking",
    "pool_wait",
    "llm_call",
]
IssueKind = Literal[
    "fresh_connection_failure",
    "connection_churn",
    "connection_failure",
    "application_error",
    "sql_error",
    "placeholder_in_comment",
    "dml_rowcount_unknown",
    "session_state_leak",
    "schema_drift",
    "n_plus_one",
    "duplicate_query",
    "slow_query",
    "too_many_queries",
    "blocking_in_async",
    "large_result",
    "unbounded_query",
    "inefficient_count",
    "slow_serializer",
    "long_transaction",
    "external_in_transaction",
    "slow_external",
    "duplicate_external",
    "retry_storm",
    "sql_retry_storm",
    "repeated_writes",
    "deep_offset",
    "database_round_trips",
    "connection_pool_wait",
    "duplicate_llm_call",
    "serial_llm_calls",
    "llm_in_transaction",
    "llm_call_loop",
    "uncached_large_prompt",
    "large_response",
    "repeated_scan",
    "large_cache_entry",
    "many_orm_instances",
    "json_decode_hotspot",
    "slow_cache_decode",
    "unattributed_time",
    "high_memory_allocation",
]
Severity = Literal["info", "warning", "critical"]
Framework = Literal["django", "fastapi", "flask", "litestar", "other"]
Confidence = Literal["high", "medium", "low"]

SPAN_KINDS: tuple[str, ...] = (
    "sql",
    "cache",
    "http_out",
    "template",
    "middleware",
    "view",
    "custom",
    "serializer",
    "resolver",
    "transaction",
    "blocking",
    "pool_wait",
    "llm_call",
)
ISSUE_KINDS: tuple[str, ...] = (
    "fresh_connection_failure",
    "connection_churn",
    "connection_failure",
    "application_error",
    "sql_error",
    "placeholder_in_comment",
    "dml_rowcount_unknown",
    "session_state_leak",
    "schema_drift",
    "n_plus_one",
    "duplicate_query",
    "slow_query",
    "too_many_queries",
    "blocking_in_async",
    "large_result",
    "unbounded_query",
    "inefficient_count",
    "slow_serializer",
    "long_transaction",
    "external_in_transaction",
    "slow_external",
    "duplicate_external",
    "retry_storm",
    "sql_retry_storm",
    "repeated_writes",
    "deep_offset",
    "database_round_trips",
    "connection_pool_wait",
    "duplicate_llm_call",
    "serial_llm_calls",
    "llm_in_transaction",
    "llm_call_loop",
    "uncached_large_prompt",
    "large_response",
    "repeated_scan",
    "large_cache_entry",
    "many_orm_instances",
    "json_decode_hotspot",
    "slow_cache_decode",
    "unattributed_time",
    "high_memory_allocation",
)
SEVERITIES: tuple[str, ...] = ("info", "warning", "critical")
FRAMEWORKS: tuple[str, ...] = ("django", "fastapi", "flask", "litestar", "other")


_ID_POOL_BYTES = 4096  # 256 ids per os.urandom() call
_id_lock = threading.Lock()
_id_pool = b""
_id_pos = 0


def new_id() -> str:
    """A fresh 32-character hex id (random, in ``uuid4().hex`` format), used for traces
    and spans.

    The random bytes come from :func:`os.urandom` like ``uuid4()``, but are read in
    batches: one syscall per id was a measurable share of the per-request cost.
    """
    global _id_pool, _id_pos
    with _id_lock:
        pos = _id_pos
        if pos >= len(_id_pool):
            _id_pool = os.urandom(_ID_POOL_BYTES)
            pos = 0
        _id_pos = pos + 16
        raw = bytearray(_id_pool[pos : pos + 16])
    raw[6] = (raw[6] & 0x0F) | 0x40  # version 4
    raw[8] = (raw[8] & 0x3F) | 0x80  # RFC 4122 variant
    return raw.hex()


def _reset_ids() -> None:  # pragma: no cover - runs in forked children
    """A forked child must not hand out the ids left in its parent's pool."""
    global _id_lock, _id_pool, _id_pos
    _id_lock = threading.Lock()
    _id_pool = b""
    _id_pos = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_ids)


@dataclass(frozen=True)
class Frame:
    """One project stack frame."""

    file: str
    line: int
    function: str

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "function": self.function}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Frame:
        return cls(file=str(data["file"]), line=int(data["line"]), function=str(data["function"]))


@dataclass(frozen=True)
class Callsite:
    """The project frame that triggered a span, with up to 12 project frames of context.

    ``file`` is relative to the project root when possible; ``stack`` is innermost last
    and its last element is the callsite itself.
    """

    file: str
    line: int
    function: str
    code: str | None = None
    stack: tuple[Frame, ...] = ()

    @property
    def location(self) -> str:
        """``file:line``, the key detectors group by."""
        return f"{self.file}:{self.line}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": self.line,
            "function": self.function,
            "code": self.code,
            "stack": [f.to_dict() for f in self.stack],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Callsite | None:
        if not data:
            return None
        return cls(
            file=str(data["file"]),
            line=int(data["line"]),
            function=str(data.get("function", "")),
            code=data.get("code"),
            stack=tuple(Frame.from_dict(f) for f in data.get("stack") or ()),
        )


@dataclass
class Span:
    """One timed operation inside a trace.

    ``data`` is kind-specific (see ``CONTRACT.md`` §1); for ``sql`` spans it carries
    ``sql``, ``params``, ``fingerprint``, ``db_alias``, ``vendor``, ``rows``, ``many`` and
    ``explainable``.
    """

    id: str
    parent_id: str | None
    kind: SpanKind
    name: str
    start_ms: float
    duration_ms: float
    callsite: Callsite | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent_id": self.parent_id,
            "kind": self.kind,
            "name": self.name,
            "start_ms": self.start_ms,
            "duration_ms": self.duration_ms,
            "callsite": self.callsite.to_dict() if self.callsite else None,
            "data": self.data,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Span:
        return cls(
            id=str(data["id"]),
            parent_id=data.get("parent_id"),
            kind=cast(SpanKind, data["kind"]),
            name=str(data.get("name", "")),
            start_ms=float(data.get("start_ms", 0.0)),
            duration_ms=float(data.get("duration_ms", 0.0)),
            callsite=Callsite.from_dict(data.get("callsite")),
            data=dict(data.get("data") or {}),
        )


@dataclass
class Suggestion:
    """A proposed fix for an :class:`Issue`, produced by a ``FixSuggester``."""

    summary: str
    code: str | None = None
    diff: str | None = None
    confidence: Confidence = "medium"
    docs_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "code": self.code,
            "diff": self.diff,
            "confidence": self.confidence,
            "docs_url": self.docs_url,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Suggestion | None:
        if not data:
            return None
        return cls(
            summary=str(data["summary"]),
            code=data.get("code"),
            diff=data.get("diff"),
            confidence=cast(Confidence, data.get("confidence", "medium")),
            docs_url=data.get("docs_url"),
        )


@dataclass
class Issue:
    """A problem a detector found in one trace.

    ``id`` is stable for the same problem across requests (see
    :func:`redline_core.detect.issue_id`), which is how the Issues page deduplicates.
    """

    id: str
    kind: IssueKind
    severity: Severity
    title: str
    detail: str
    span_ids: list[str] = field(default_factory=list)
    fingerprint: str | None = None
    callsite: Callsite | None = None
    count: int = 0
    total_ms: float = 0.0
    suggestion: Suggestion | None = None
    #: Kind-specific facts (rows, resolver path, host, ...); JSON-safe.
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "span_ids": list(self.span_ids),
            "fingerprint": self.fingerprint,
            "callsite": self.callsite.to_dict() if self.callsite else None,
            "count": self.count,
            "total_ms": self.total_ms,
            "suggestion": self.suggestion.to_dict() if self.suggestion else None,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Issue:
        return cls(
            id=str(data["id"]),
            kind=cast(IssueKind, data["kind"]),
            severity=cast(Severity, data["severity"]),
            title=str(data.get("title", "")),
            detail=str(data.get("detail", "")),
            span_ids=[str(s) for s in data.get("span_ids") or ()],
            fingerprint=data.get("fingerprint"),
            callsite=Callsite.from_dict(data.get("callsite")),
            count=int(data.get("count", 0)),
            total_ms=float(data.get("total_ms", 0.0)),
            suggestion=Suggestion.from_dict(data.get("suggestion")),
            extra=dict(data.get("extra") or {}),
        )


@dataclass
class LogRecord:
    """One log line emitted while a request was being served."""

    t_ms: float
    level: str
    logger: str
    message: str
    callsite: Callsite | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "t_ms": self.t_ms,
            "level": self.level,
            "logger": self.logger,
            "message": self.message,
            "callsite": self.callsite.to_dict() if self.callsite else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LogRecord:
        return cls(
            t_ms=float(data.get("t_ms", 0.0)),
            level=str(data.get("level", "INFO")),
            logger=str(data.get("logger", "")),
            message=str(data.get("message", "")),
            callsite=Callsite.from_dict(data.get("callsite")),
        )


def _empty_request() -> dict[str, Any]:
    return {"headers": {}, "query": {}, "body": None, "body_truncated": False, "client": None}


def _empty_response() -> dict[str, Any]:
    return {"headers": {}, "body": None, "body_truncated": False, "size": None}


@dataclass
class Trace:
    """One recorded request."""

    id: str
    framework: Framework
    method: str
    path: str
    route: str | None = None
    view: str | None = None
    status: int = 0
    started_at: float = 0.0
    duration_ms: float = 0.0
    query_count: int = 0
    query_ms: float = 0.0
    request: dict[str, Any] = field(default_factory=_empty_request)
    response: dict[str, Any] = field(default_factory=_empty_response)
    spans: list[Span] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    tags: dict[str, str] = field(default_factory=dict)
    profile: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    #: Set when the request produced more spans than ``max_spans_per_trace``:
    #: ``{"dropped_spans": int, "max_spans": int}``. Counters (``query_count``,
    #: ``query_ms``) and the N+1 / slow-query issues still cover every span.
    truncated: dict[str, Any] | None = None
    #: Log lines emitted during the request (``Settings.capture_logs``), at most
    #: ``max_logs_per_trace``; the rest are counted in ``logs_dropped``.
    logs: list[LogRecord] = field(default_factory=list)
    logs_dropped: int = 0
    #: The release (git sha, version...) the app was running; ``Settings.release``.
    release: str | None = None

    runtime: dict[str, str] = field(default_factory=dict)

    # derived ---------------------------------------------------------------
    @property
    def has_profile(self) -> bool:
        return self.profile is not None

    @property
    def issue_kinds(self) -> list[str]:
        """Distinct issue kinds, in first-seen order."""
        return list(dict.fromkeys(i.kind for i in self.issues))

    def span(self, span_id: str) -> Span | None:
        """The span with ``span_id``, or ``None``."""
        for s in self.spans:
            if s.id == span_id:
                return s
        return None

    def sql_spans(self) -> list[Span]:
        return [s for s in self.spans if s.kind == "sql"]

    # serialisation ---------------------------------------------------------
    def to_dict(self, *, include_profile: bool = True) -> dict[str, Any]:
        """The full wire representation.

        With ``include_profile=False`` the (potentially large) speedscope document is
        omitted and replaced by ``has_profile`` – the shape of ``GET api/traces/{id}``.
        """
        data: dict[str, Any] = {
            "id": self.id,
            "framework": self.framework,
            "method": self.method,
            "path": self.path,
            "route": self.route,
            "view": self.view,
            "status": self.status,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "query_count": self.query_count,
            "query_ms": self.query_ms,
            "request": self.request,
            "response": self.response,
            "spans": [s.to_dict() for s in self.spans],
            "issues": [i.to_dict() for i in self.issues],
            "tags": dict(self.tags),
            "error": self.error,
            "truncated": self.truncated,
            "logs": [r.to_dict() for r in self.logs],
            "logs_dropped": self.logs_dropped,
            "release": self.release,
            "runtime": dict(self.runtime),
        }
        if include_profile:
            data["profile"] = self.profile
        else:
            data["has_profile"] = self.has_profile
        return data

    def summary(self) -> dict[str, Any]:
        """The ``TraceSummary`` shape used by the request list."""
        return {
            "id": self.id,
            "method": self.method,
            "path": self.path,
            "route": self.route,
            "view": self.view,
            "status": self.status,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "query_count": self.query_count,
            "query_ms": self.query_ms,
            "issue_count": len(self.issues),
            "issue_kinds": self.issue_kinds,
            "has_profile": self.has_profile,
            "tags": dict(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Trace:
        request = _empty_request()
        request.update(data.get("request") or {})
        response = _empty_response()
        response.update(data.get("response") or {})
        return cls(
            id=str(data["id"]),
            framework=cast(Framework, data.get("framework", "other")),
            method=str(data.get("method", "")),
            path=str(data.get("path", "")),
            route=data.get("route"),
            view=data.get("view"),
            status=int(data.get("status", 0)),
            started_at=float(data.get("started_at", 0.0)),
            duration_ms=float(data.get("duration_ms", 0.0)),
            query_count=int(data.get("query_count", 0)),
            query_ms=float(data.get("query_ms", 0.0)),
            request=request,
            response=response,
            runtime=dict(data.get("runtime") or {}),
            spans=[Span.from_dict(s) for s in data.get("spans") or ()],
            issues=[Issue.from_dict(i) for i in data.get("issues") or ()],
            tags={str(k): str(v) for k, v in (data.get("tags") or {}).items()},
            profile=data.get("profile"),
            error=data.get("error"),
            truncated=data.get("truncated"),
            logs=[LogRecord.from_dict(r) for r in data.get("logs") or ()],
            logs_dropped=int(data.get("logs_dropped") or 0),
            release=data.get("release"),
        )

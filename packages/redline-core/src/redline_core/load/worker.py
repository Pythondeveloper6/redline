"""The worker process: an asyncio loop with one ``httpx.AsyncClient``.

Started by :mod:`redline_core.load.engine` through the ``spawn`` multiprocessing context.
Protocol with the parent (every message is a dict on the shared result queue):

``ready``      the client is built; the worker now waits for the parent's ``go`` event and
               reads the shared start timestamp (epoch seconds).
``tick``       about once a second: per-step deltas since the previous tick
               (``sent``/``ok``/``errors``/``dropped``, error breakdown, latency and
               service-time histograms as ``Histogram.to_bytes()``).
``step_done``  every arrival of the step has been scheduled and all of its requests have
               finished; carries ``until`` (seconds of the step actually run) and
               ``partial`` (the step was cut short by a stop).
``exit``       clean end. ``error`` carries a message when the worker failed.

Open model: arrival times come from the step plan only (see
:func:`~redline_core.load.profile.arrival_offsets`), never from responses. Each request is
timed from its *scheduled* time, so waiting for a connection, a busy event loop or a slow
server all show up in the latency (coordinated-omission correction); the service time
(from the moment a connection slot was acquired) is kept in a second histogram. More
than ``max_inflight`` requests in flight → the arrival is counted ``dropped``.

SIGINT is ignored here: Ctrl-C is handled by the parent, which stops the workers through
the shared stop event so partial results are kept.
"""

from __future__ import annotations

import asyncio
import json as jsonlib
import logging
import os
import random
import signal
import time
import traceback
from collections import Counter
from http.cookies import CookieError, SimpleCookie
from typing import Any

from ..histogram import Histogram
from .flows import (
    EmptyError,
    ExtractError,
    check_expect,
    run_extract,
)
from .profile import arrival_offsets
from .request_builder import build_request, replace_header
from .scenario import DEFAULT_MAX_SESSIONS
from .variation import (
    AuthError,
    DataFeed,
    DataSource,
    IdentityPicker,
    TokenManager,
    TokenPool,
    identity_tag,
    load_identities,
    parse_auth,
)

__all__ = ["worker_main"]

FLUSH_EVERY_S = 1.0
STOP_POLL_S = 0.05
#: Message protocol of a tick: 2 means step latency and counts are per request (a flow's
#: steps each add one sample). Version 1 (no ``v`` key) counted whole journeys per arrival.
PROTOCOL = 2


class _Acc:
    __slots__ = (
        "arrivals",
        "arrivals_done",
        "breakdown",
        "dropped",
        "errors",
        "f_max_open",
        "hist",
        "identities",
        "ok",
        "s_count",
        "s_events",
        "s_max_open",
        "s_ttlb",
        "sent",
        "svc",
        "ttfb",
        "w_connect",
        "w_count",
        "w_latency",
        "w_max_open",
        "w_messages",
    )

    def __init__(self) -> None:
        #: Arrivals scheduled and finished (a flow is one arrival); ``sent``, ``ok`` and
        #: ``errors`` count requests, so a flow of three steps adds three to each.
        self.arrivals = 0
        self.arrivals_done = 0
        self.sent = 0
        self.ok = 0
        self.errors = 0
        self.dropped = 0
        self.breakdown: Counter[str] = Counter()
        self.identities: Counter[str] = Counter()
        self.hist = Histogram()
        self.svc = Histogram()
        self.ttfb = Histogram()  # time to first byte (every request)
        # held streams (server-sent events, chunked responses)
        self.s_count = self.s_events = self.s_max_open = 0
        self.s_ttlb = Histogram()  # time to last byte: when the hold ended
        # websockets
        self.w_count = self.w_messages = self.w_max_open = 0
        self.f_max_open = 0  # sessions (flows) in flight at once
        self.w_connect = Histogram()
        self.w_latency = Histogram()

    def extras(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.s_count or self.s_max_open:
            out["streams"] = {
                "count": self.s_count,
                "events": self.s_events,
                "max_open": self.s_max_open,
                "ttlb": self.s_ttlb.to_bytes(),
            }
        if self.f_max_open:
            out["sessions"] = {"max_open": self.f_max_open}
        if self.w_count or self.w_max_open:
            out["websockets"] = {
                "count": self.w_count,
                "messages": self.w_messages,
                "max_open": self.w_max_open,
                "connect": self.w_connect.to_bytes(),
                "latency": self.w_latency.to_bytes() if self.w_latency.count else b"",
            }
        return out

    def to_msg(self) -> dict[str, Any]:
        return {
            "v": PROTOCOL,
            "ttfb": self.ttfb.to_bytes() if self.ttfb.count else b"",
            "extra": self.extras(),
            "identities": dict(self.identities),
            "arrivals": self.arrivals,
            "arrivals_done": self.arrivals_done,
            "sent": self.sent,
            "ok": self.ok,
            "errors": self.errors,
            "dropped": self.dropped,
            "breakdown": dict(self.breakdown),
            "hist": self.hist.to_bytes() if self.hist.count else b"",
            "svc": self.svc.to_bytes() if self.svc.count else b"",
        }


#: Limits on one arrival's cookie jar (``cookies = "per_user"``).
JAR_MAX_COOKIES = 50
JAR_MAX_VALUE = 4_096


def _jar_from_header(value: str | None) -> dict[str, str]:
    """``a=1; b=2`` (a ``Cookie`` header written by an identity) as a jar."""
    jar: dict[str, str] = {}
    for part in (value or "").split(";"):
        name, sep, cookie_value = part.strip().partition("=")
        if sep and name:
            jar[name] = cookie_value
    return jar


def _absorb_set_cookies(jar: dict[str, str], set_cookies: list[str]) -> None:
    """Keep the name and value of each ``Set-Cookie``; ``Max-Age=0`` (or a negative one)
    deletes. Path and Domain are ignored: a run has one base URL."""
    for line in set_cookies:
        parsed = SimpleCookie()
        try:
            parsed.load(line)
        except CookieError:
            continue
        for name, morsel in parsed.items():
            max_age = morsel["max-age"]
            if max_age and max_age.lstrip("-").isdigit() and int(max_age) <= 0:
                jar.pop(name, None)
            elif len(morsel.value) <= JAR_MAX_VALUE and (name in jar or len(jar) < JAR_MAX_COOKIES):
                jar[name] = morsel.value


class _Ctx:
    """The per-arrival state shared by every request of a flow."""

    __slots__ = (
        "client",
        "headers",
        "identity",
        "jar",
        "lookup",
        "observed_end",
        "run_value",
        "step",
        "variables",
    )

    def __init__(self) -> None:
        self.step = 0
        self.client: Any = None  # a session's own connection; ``None`` = the shared pool
        #: The cookies this arrival holds (``cookies = "per_user"``); empty otherwise.
        self.jar: dict[str, str] = {}
        self.identity: Any = None  # the identity this arrival runs as, if any
        #: perf_counter time to take as the end of the latency (first byte of a held stream,
        #: the websocket handshake) instead of the end of the request; ``None`` = the end.
        self.observed_end: float | None = None
        self.headers: dict[str, str] = {}
        self.lookup: Any = None
        self.run_value = ""
        self.variables: dict[str, str] = {}


class _StepAcc:
    __slots__ = ("count", "errors", "hist")

    def __init__(self) -> None:
        self.count = 0
        self.errors = 0
        self.hist = Histogram()


class _FlowAcc:
    """Per-flow numbers since the last flush: flows run, failed, their latency and each step."""

    def __init__(self, steps: int) -> None:
        self.count = 0
        self.errors = 0
        self.breakdown: Counter[str] = Counter()
        self.hist = Histogram()
        self.active_hist = Histogram()
        self.steps = [_StepAcc() for _ in range(steps)]

    def to_msg(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "errors": self.errors,
            "breakdown": dict(self.breakdown),
            "hist": self.hist.to_bytes() if self.hist.count else b"",
            "active_hist": self.active_hist.to_bytes() if self.active_hist.count else b"",
            "steps": [
                {
                    "count": s.count,
                    "errors": s.errors,
                    "hist": s.hist.to_bytes() if s.hist.count else b"",
                }
                for s in self.steps
            ],
        }


def worker_main(cfg: dict[str, Any], out_q: Any, go: Any, start_at: Any, stop: Any) -> None:
    """Process entry point (must stay importable at module level for ``spawn``)."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    k = cfg["worker"]
    try:
        try:
            import httpx  # noqa: F401
        except ImportError:
            raise RuntimeError(
                "the load tester needs httpx: pip install 'redline-core[load]'"
            ) from None
        asyncio.run(_Worker(cfg, out_q, stop).run(go, start_at))
    except BaseException as exc:
        out_q.put(
            {
                "type": "error",
                "worker": k,
                "message": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            }
        )
        out_q.close()
        out_q.join_thread()
        raise SystemExit(1) from None
    out_q.put({"type": "exit", "worker": k})
    out_q.close()
    out_q.join_thread()


class _Worker:
    def __init__(self, cfg: dict[str, Any], out_q: Any, stop: Any) -> None:
        self.cfg = cfg
        self.k: int = cfg["worker"]
        self.n: int = cfg["workers"]
        self.q = out_q
        self.stop_event = stop
        self.stopping = False
        #: ``per_user``: each arrival has its own cookie jar; ``none``: only declared cookies.
        self.cookies: str = cfg.get("cookies", "per_user")
        seed = cfg.get("seed")
        self.rng = random.Random(None if seed is None else seed * 1_000 + self.k)
        self.items: list[tuple[str, dict[str, Any]]] = [
            ("req", r) for r in cfg["requests"] if r["weight"] > 0
        ] + [("flow", f) for f in cfg.get("flows") or () if f["weight"] > 0]
        self.weights = [spec["weight"] for _, spec in self.items]
        self.flow_window: dict[str, _FlowAcc] = {}
        self._last_wall = time.perf_counter()
        self._last_cpu = time.process_time()
        self.open_streams = 0
        self.open_ws = 0
        self.open_sessions = 0
        self.headers = dict(cfg.get("headers") or {})
        self.run_header = cfg["run_id"]
        #: ``rec=`` for X-Redline-Run; the default ``sampled`` is left out of the header
        mode = cfg.get("recording", "sampled")
        self.recording_part = f";rec={mode}" if mode in ("full", "off") else ""
        self.window: dict[int, _Acc] = {}
        self.inflight_by_step: Counter[int] = Counter()
        self.inflight = 0  # plain requests on this worker, against max_inflight
        self.sessions = 0  # flows open on this worker, against max_sessions
        self.max_sessions = int(cfg.get("max_sessions") or DEFAULT_MAX_SESSIONS)
        self.closed: dict[int, tuple[float, bool]] = {}
        self.done_sent: set[int] = set()
        self.current_step = 0  # the step the scheduler is in: a flow's later requests count there
        self.tasks: set[asyncio.Task[None]] = set()
        self.t0 = 0.0
        self.crash_after = cfg.get("_crash_after_s")
        # what varies between requests (all optional; see load/variation.py)
        identities = load_identities(
            cfg.get("identities") or (), cfg.get("identities_file"), cfg.get("base_dir")
        )
        self.picker = (
            IdentityPicker(
                identities,
                cfg.get("identity_mode", "round_robin"),
                self.k,
                self.n,
                cfg.get("sticky_scope", "worker"),
            )
            if identities
            else None
        )
        sources = [DataSource(**d) for d in cfg.get("data") or ()]
        self.feed = (
            DataFeed(sources, self.k, self.n, rows=cfg.get("data_rows")) if sources else None
        )
        spec = parse_auth(cfg.get("auth"))
        self.auth_spec = spec
        # one token for everyone, or one per identity (``per_identity = true``)
        self.tokens = (
            TokenManager(spec, cfg.get("base_url")) if spec and not spec.per_identity else None
        )
        self.pool = (
            TokenPool(spec, cfg.get("base_url"), identities) if spec and spec.per_identity else None
        )
        #: Responses seen, and 401 responses among them (for the credentials guard).
        self.completed = 0
        self.rejected = 0
        self.auth_error: str | None = None

    # ------------------------------------------------------------------ plumbing
    def _acc(self, step: int) -> _Acc:
        acc = self.window.get(step)
        if acc is None:
            acc = self.window[step] = _Acc()
        return acc

    def flush(self) -> None:
        if not self.window and not self.flow_window:
            return
        steps = {n: acc.to_msg() for n, acc in self.window.items()}
        flows = {name: acc.to_msg() for name, acc in self.flow_window.items()}
        self.window = {}
        self.flow_window = {}
        now_wall, now_cpu = time.perf_counter(), time.process_time()
        wall = now_wall - self._last_wall
        msg: dict[str, Any] = {
            "type": "tick",
            "v": PROTOCOL,
            "worker": self.k,
            "t": now_wall - self.t0,
            "steps": steps,
        }
        if wall >= 0.2:  # a CPU share over a tiny window is noise
            msg["cpu_pct"] = round((now_cpu - self._last_cpu) / wall * 100.0, 1)
            self._last_wall, self._last_cpu = now_wall, now_cpu
        if flows:
            msg["flows"] = flows
        self.q.put(msg)

    def _maybe_done(self, step: int) -> None:
        if step in self.done_sent or step not in self.closed:
            return
        if self.inflight_by_step[step] > 0:
            return
        self.flush()
        until, partial = self.closed[step]
        self.done_sent.add(step)
        self.q.put(
            {
                "type": "step_done",
                "worker": self.k,
                "step": step,
                "until": until,
                "partial": partial,
            }
        )

    def _parent_gone(self) -> bool:
        """The process that spawned this worker died (it was killed): stop sending."""
        parent = self.cfg.get("parent_pid")
        if not parent:
            return False
        if os.name == "nt":  # pragma: no cover - there the pid does not change
            from .control import _pid_alive

            return not _pid_alive(int(parent))
        return os.getppid() != parent

    async def _watch(self) -> None:
        while not self.stopping:
            if self.stop_event.is_set() or self._parent_gone():
                self.stopping = True
                return
            await asyncio.sleep(STOP_POLL_S)

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_EVERY_S)
            self.flush()

    async def _sleep_until(self, at: float) -> None:
        while not self.stopping:
            delay = at - time.perf_counter()
            if delay <= 0:
                return
            await asyncio.sleep(min(delay, STOP_POLL_S))

    def _new_client(self, **kwargs: Any) -> Any:
        """An ``httpx.AsyncClient`` that keeps no cookies of its own. A response hook drops
        the cookies a response set before any other coroutine can send a request, so a
        virtual user never sends a cookie that another one received. Cookies live only in
        the arrival's jar (``_Ctx.jar``), and only with ``cookies = "per_user"``."""
        import httpx

        clients: list[Any] = []

        async def forget(_response: Any) -> None:
            for client in clients:
                client.cookies.clear()

        client = httpx.AsyncClient(event_hooks={"response": [forget]}, **kwargs)
        clients.append(client)
        return client

    # ------------------------------------------------------------------ main
    async def run(self, go: Any, start_at: Any) -> None:
        import httpx

        cfg = self.cfg
        conns = int(cfg["connections"])
        limits = httpx.Limits(max_connections=conns, max_keepalive_connections=conns)
        timeout = httpx.Timeout(float(cfg["timeout_s"]))
        self.sem = asyncio.Semaphore(min(conns, int(cfg["max_inflight"])))
        async with self._new_client(
            base_url=cfg["base_url"],
            limits=limits,
            timeout=timeout,
            http2=False,
            follow_redirects=False,
            headers={"User-Agent": "redline-load"},
        ) as client:
            self.client = client
            if self.tokens is not None:  # a first token before any load; failure fails the run
                try:
                    await self.tokens.refresh()
                except Exception as exc:
                    raise RuntimeError(f"could not get an auth token: {exc}") from None
                if self.tokens.expires_at is None:
                    logging.getLogger(__name__).warning(
                        "token lifetime unknown; it will not be refreshed"
                    )
            self.q.put({"type": "ready", "worker": self.k, "pid": os.getpid()})
            loop = asyncio.get_running_loop()
            while not go.is_set():
                if self.stop_event.is_set() or self._parent_gone():
                    return
                await loop.run_in_executor(None, go.wait, 0.1)
            # shared epoch start → this process's perf_counter timeline
            self.t0 = time.perf_counter() + (start_at.value - time.time())
            watcher = asyncio.create_task(self._watch())
            flusher = asyncio.create_task(self._flusher())
            refresher = (
                asyncio.create_task(self._refresh_token()) if self.tokens or self.pool else None
            )
            guard = (
                asyncio.create_task(self._auth_guard())
                if self.auth_spec and self.auth_spec.fail_on_401_ratio > 0
                else None
            )
            try:
                await self._schedule()
                await self._drain(float(cfg["timeout_s"]) + 2.0)
            finally:
                watcher.cancel()
                flusher.cancel()
                for task in (refresher, guard):
                    if task is not None:
                        task.cancel()
                self.flush()
            if self.auth_error:
                raise RuntimeError(self.auth_error)

    async def _refresh_token(self) -> None:
        """Refresh tokens before they expire, off the request path. Two failures in a row for
        one token stop the run."""
        while not self.stopping:
            await asyncio.sleep(0.5)
            for attempt in (1, 2):
                try:
                    if self.pool is not None:
                        await self.pool.refresh_due()
                    elif self.tokens is not None:
                        await self.tokens.refresh_if_due()
                    break
                except Exception as exc:
                    if attempt == 2:
                        reason = str(exc) if isinstance(exc, AuthError) else type(exc).__name__
                        self.auth_error = f"token refresh failed: {reason}"
                        self.stopping = True
                        return
                    await asyncio.sleep(2.0)

    async def _auth_guard(self) -> None:
        """Stop the run when most responses are 401 for three seconds in a row: the
        credentials are not accepted, so the run would only measure refusals."""
        spec = self.auth_spec
        assert spec is not None
        bad = 0
        last_done = last_rejected = 0
        while not self.stopping:
            await asyncio.sleep(1.0)
            done = self.completed - last_done
            rejected = self.rejected - last_rejected
            last_done, last_rejected = self.completed, self.rejected
            bad = bad + 1 if done and rejected > spec.fail_on_401_ratio * done else 0
            if bad >= 3:
                self.auth_error = (
                    "credentials rejected (HTTP 401): most responses were refused; check the "
                    "scenario's credentials"
                )
                self.stopping = True
                return

    async def _auth_header(self, ctx: _Ctx) -> tuple[str, str] | None:
        """The token header for this arrival, read now (not when the arrival started)."""
        if self.pool is not None:
            if ctx.identity is None:
                return None
            try:
                return await asyncio.wait_for(
                    self.pool.header(ctx.identity), self.pool.spec.timeout_s
                )
            except asyncio.TimeoutError:
                raise AuthError("the identity's token was not ready in time") from None
        if self.tokens is not None:
            await self.tokens.refresh_if_expired()
            return self.tokens.header()
        return None

    async def _schedule(self) -> None:
        if self.cfg.get("user_steps"):  # a users run: the users are the input, not a rate
            await self._schedule_users()
            return
        cfg = self.cfg
        poisson = bool(cfg.get("poisson"))
        max_inflight = int(cfg["max_inflight"])
        for index, rate, start_s, duration_s in cfg["steps"]:
            if self.stopping:
                break
            step_t0 = self.t0 + start_s
            await self._sleep_until(step_t0)
            if self.stopping:
                break
            self.current_step = index
            for off in arrival_offsets(
                rate, duration_s, worker=self.k, workers=self.n, poisson=poisson, rng=self.rng
            ):
                at = step_t0 + off
                await self._sleep_until(at)
                if self.stopping:
                    break
                if self.crash_after is not None and at - self.t0 >= self.crash_after:
                    os._exit(3)  # test hook: simulate a hard crash
                acc = self._acc(index)
                item = (
                    self.items[0]
                    if len(self.items) == 1
                    else self.rng.choices(self.items, self.weights)[0]
                )
                if item[0] == "req":
                    if self.inflight >= max_inflight:
                        acc.dropped += 1
                        continue
                    self.inflight += 1
                    acc.sent += 1  # a flow counts its requests as it runs them
                elif self.sessions >= self.max_sessions:
                    acc.dropped += 1  # a thinking session holds a session, not a request slot
                    continue
                else:
                    self.sessions += 1
                acc.arrivals += 1
                self.inflight_by_step[index] += 1
                task = asyncio.create_task(self._one(at, index, item))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            await self._sleep_until(step_t0 + duration_s)
            now = time.perf_counter()
            partial = self.stopping and now < step_t0 + duration_s - 1e-3
            until = max(0.0, min(duration_s, now - step_t0)) if partial else duration_s
            self.closed[index] = (until, partial)
            self._maybe_done(index)

    async def _schedule_users(self) -> None:
        """Closed model: each stage keeps its users open. This worker holds its share of
        them (``users // workers``, the remainder on the first workers); each user runs one
        session after another until the stage ends, so a slow server or long think time never
        opens more or fewer users. A stage ends when its users have finished their sessions."""
        n = self.n
        stages = self.cfg["user_steps"]
        for offset, (index, users, start_s, duration_s) in enumerate(stages):
            if self.stopping:
                break
            step_t0 = self.t0 + start_s
            await self._sleep_until(step_t0)
            if self.stopping:
                break
            self.current_step = index
            share = users // n + (1 if self.k < users % n else 0)
            if share > self.max_sessions:
                raise RuntimeError(
                    f"{share} users on one worker exceed max_sessions ({self.max_sessions}): "
                    "raise max_sessions or the number of workers"
                )
            end = step_t0 + duration_s
            session_end = end if offset < len(stages) - 1 else None
            loops = [
                asyncio.create_task(self._user_loop(index, end, session_end)) for _ in range(share)
            ]
            await self._sleep_until(end)
            now = time.perf_counter()
            partial = self.stopping and now < end - 1e-3
            until = max(0.0, min(duration_s, now - step_t0)) if partial else duration_s
            self.closed[index] = (until, partial)
            await asyncio.gather(*loops, return_exceptions=True)  # sessions in progress finish
            self._maybe_done(index)

    async def _user_loop(self, index: int, end: float, session_end: float | None) -> None:
        """One virtual user: a session after another until ``end`` (a stop ends it sooner)."""
        while not self.stopping:
            now = time.perf_counter()
            if now >= end:
                return
            item = (
                self.items[0]
                if len(self.items) == 1
                else self.rng.choices(self.items, self.weights)[0]
            )
            acc = self._acc(index)
            if item[0] == "req":
                self.inflight += 1
                acc.sent += 1  # a flow counts its requests as it runs them
            else:
                self.sessions += 1
            acc.arrivals += 1
            self.inflight_by_step[index] += 1
            await self._one(now, index, item, session_end)

    async def _drain(self, grace_s: float) -> None:
        if self.tasks:
            _, pending = await asyncio.wait(set(self.tasks), timeout=grace_s)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for step in list(self.closed):
            self._maybe_done(step)

    def _new_ctx(self, step: int) -> _Ctx:
        """What one arrival shares across all its requests: the identity, the data row
        and the variables a flow extracts."""
        ctx = _Ctx()
        ctx.step = step
        ctx.lookup = self.feed.new_context(self.rng) if self.feed is not None else None
        ctx.headers = dict(self.headers)
        ctx.run_value = f"{self.run_header};step={step}"
        if self.picker is not None:
            identity = self.picker.pick(self.rng)
            ctx.identity = identity
            ctx.headers.update(identity.request_headers())
            ctx.run_value += f";identity={identity_tag(identity.name)}"
            self._acc(step).identities[identity.name] += 1
        if self.cookies == "per_user":  # an identity's Cookie header seeds the jar
            ctx.jar = _jar_from_header(ctx.headers.pop("Cookie", None))
        return ctx

    def _stamp_send(self, headers: dict[str, str]) -> None:
        # Normalize remote workers' wall clocks to the controller's registration clock.
        if "parent_pid" not in self.cfg and "agent_clock_offset" not in self.cfg:
            return
        sent = int((time.time() - self.cfg.get("agent_clock_offset", 0.0)) * 1000)
        headers["X-Redline-Run"] += f";sent={sent}"

    async def _send(
        self, req: dict[str, Any], ctx: _Ctx, flow_tag: str = ""
    ) -> tuple[str | None, float | None]:
        """Send one request. Returns ``(failure, sent_at)``: ``failure`` is ``None`` for a
        success, else the error class (a status code, an exception name, ``assertion``,
        ``extract`` or ``empty``)."""
        sent_at: float | None = None
        try:
            method, path, headers, content = build_request(
                req, ctx.headers, ctx.lookup, ctx.variables, self.rng
            )
            replace_header(headers, "X-Redline-Run", ctx.run_value + self.recording_part + flow_tag)
            if ctx.jar:
                replace_header(headers, "Cookie", "; ".join(f"{k}={v}" for k, v in ctx.jar.items()))
            kwargs = {"headers": headers, "content": content}
            kind = req.get("type") or "http"
            if kind in {"websocket", "stream"}:
                if pair := await self._auth_header(ctx):
                    replace_header(headers, *pair)
            if kind == "websocket":
                return await self._websocket(req, ctx, headers, path)
            if kind == "stream":
                return await self._stream(req, ctx, path, kwargs)
            async with self.sem:
                if pair := await self._auth_header(ctx):
                    replace_header(headers, *pair)
                self._stamp_send(headers)
                sent_at = time.perf_counter()
                async with (ctx.client or self.client).stream(method, path, **kwargs) as response:
                    first_byte = time.perf_counter()
                    await response.aread()
                end = time.perf_counter()
            self._acc(ctx.step).ttfb.record((first_byte - sent_at) * 1000.0)
            elapsed_ms = (end - sent_at) * 1000.0
        except asyncio.CancelledError:
            raise
        except ExtractError:
            return "extract", sent_at
        except AuthError:
            return "auth", sent_at
        except Exception as exc:
            return type(exc).__name__, sent_at
        if self.cookies == "per_user":
            _absorb_set_cookies(ctx.jar, response.headers.get_list("set-cookie"))
        if self._unexpected_status(req, response.status_code):
            return str(response.status_code), sent_at
        rules = req.get("expect") or ()
        if rules and check_expect(rules, response.headers, response.content) is not None:
            return "assertion", sent_at
        if req.get("max_ms") and elapsed_ms > req["max_ms"]:
            return "assertion", sent_at
        specs = req.get("extract")
        if specs:
            try:
                ctx.variables.update(
                    run_extract(specs, response.headers, response.content, self.rng)
                )
            except EmptyError:
                return "empty", sent_at
            except ExtractError:
                return "extract", sent_at
        return None, sent_at

    def _unexpected_status(self, req: dict[str, Any], status: int) -> bool:
        expect = req.get("expect_status")
        unexpected = status not in expect if expect else status >= 400
        self.completed += 1
        if unexpected and status == 401:
            self.rejected += 1
        return unexpected

    async def _stream(
        self, req: dict[str, Any], ctx: _Ctx, path: str, kwargs: dict[str, Any]
    ) -> tuple[str | None, float | None]:
        """Hold a server-sent-events or chunked response open for ``hold_s`` and count events.

        The latency recorded for the request is the time to the first byte; the hold is not
        latency. It takes no slot of the request semaphore (the connection pool of the
        client still bounds how many streams can be open: raise ``connections``)."""
        acc = self._acc(ctx.step)
        hold = float(req["hold_s"])
        events = 0
        sent_at = time.perf_counter()
        self.open_streams += 1
        acc.s_max_open = max(acc.s_max_open, self.open_streams)
        failure: str | None = None
        first = end = sent_at
        try:
            self._stamp_send(kwargs["headers"])
            async with (ctx.client or self.client).stream(
                req["method"], path, **kwargs
            ) as response:
                first = time.perf_counter()
                if self.cookies == "per_user":
                    _absorb_set_cookies(ctx.jar, response.headers.get_list("set-cookie"))
                if self._unexpected_status(req, response.status_code):
                    return str(response.status_code), sent_at
                sse = "text/event-stream" in response.headers.get("content-type", "")

                async def consume() -> None:
                    nonlocal events
                    buf = b""
                    async for chunk in response.aiter_bytes():
                        if not sse:
                            events += 1
                            continue
                        buf = (buf + chunk)[-65_536:]
                        while b"\n\n" in buf:
                            buf = buf.split(b"\n\n", 1)[1]
                            events += 1

                try:
                    await asyncio.wait_for(consume(), timeout=hold)
                except asyncio.TimeoutError:
                    pass  # held for the whole time: that is the point
                end = time.perf_counter()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = type(exc).__name__
        finally:
            self.open_streams -= 1
        if failure is not None:
            return failure, sent_at
        acc = self._acc(ctx.step)  # looked up again: a flush may have swapped it out
        acc.ttfb.record((first - sent_at) * 1000.0)
        acc.s_ttlb.record((end - sent_at) * 1000.0)
        acc.s_count += 1
        acc.s_events += events
        ctx.observed_end = first
        return None, sent_at

    async def _websocket(
        self, req: dict[str, Any], ctx: _Ctx, headers: dict[str, str], path: str
    ) -> tuple[str | None, float | None]:
        """Connect, send the scripted messages (timing each reply) and hold the connection."""
        try:
            import websockets
        except ImportError:
            return "websockets_missing", None
        acc = self._acc(ctx.step)
        base = (
            str(self.cfg["base_url"])
            .replace("http://", "ws://", 1)
            .replace("https://", "wss://", 1)
        )
        timeout = float(req.get("reply_timeout_s") or self.cfg["timeout_s"])
        hold = float(req.get("hold_s") or 0.0)
        sent_at = time.perf_counter()
        counted_open = False
        latencies: list[float] = []
        connected = sent_at
        try:
            kwargs: dict[str, Any] = {"open_timeout": float(self.cfg["timeout_s"])}
            header_arg = "additional_headers"
            try:
                import inspect

                if header_arg not in inspect.signature(websockets.connect).parameters:
                    header_arg = "extra_headers"
            except (TypeError, ValueError):
                pass
            self._stamp_send(headers)
            kwargs[header_arg] = headers
            async with websockets.connect(base + path, **kwargs) as ws:
                connected = time.perf_counter()
                self.open_ws += 1
                counted_open = True
                self._acc(ctx.step).w_max_open = max(self._acc(ctx.step).w_max_open, self.open_ws)
                for message in req.get("messages") or ():
                    t = time.perf_counter()
                    await ws.send(message if isinstance(message, str) else jsonlib.dumps(message))
                    await asyncio.wait_for(ws.recv(), timeout=timeout)
                    latencies.append((time.perf_counter() - t) * 1000.0)
                deadline = connected + hold
                while not self.stopping and time.perf_counter() < deadline:
                    await asyncio.sleep(min(0.2, max(0.0, deadline - time.perf_counter())))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return type(exc).__name__, sent_at
        finally:
            if counted_open:
                self.open_ws -= 1
        acc = self._acc(ctx.step)
        acc.w_count += 1
        acc.w_messages += len(latencies)
        acc.w_connect.record((connected - sent_at) * 1000.0)
        for ms in latencies:
            acc.w_latency.record(ms)
        acc.ttfb.record((connected - sent_at) * 1000.0)
        ctx.observed_end = connected
        return None, sent_at

    async def _one(
        self,
        scheduled: float,
        step: int,
        item: tuple[str, dict[str, Any]],
        session_end: float | None = None,
    ) -> None:
        kind, spec = item
        sent_at: float | None = None
        failure: str | None = None
        ctx: _Ctx | None = None
        try:
            ctx = self._new_ctx(step)
            if kind == "req":
                failure, sent_at = await self._send(spec, ctx)
            else:
                failure, sent_at = await self._flow(scheduled, spec, ctx, session_end)
        except asyncio.CancelledError:
            failure = "Cancelled"
            raise
        except Exception as exc:  # never leave the in-flight count behind
            failure = type(exc).__name__
        finally:
            end = time.perf_counter()
            if kind == "req" and ctx is not None and ctx.observed_end is not None:
                end = ctx.observed_end  # a held stream or websocket: latency ends at the first byte
            acc = self._acc(step)
            acc.arrivals_done += 1
            if kind == "req":  # a flow's requests are recorded one by one in _flow
                acc.hist.record((end - scheduled) * 1000.0)
                if sent_at is not None:
                    acc.svc.record((end - sent_at) * 1000.0)
                if failure is None:
                    acc.ok += 1
                else:
                    acc.errors += 1
                    acc.breakdown[failure or "Error"] += 1
            if kind == "req":
                self.inflight -= 1
            else:
                self.sessions -= 1
            self.inflight_by_step[step] -= 1
            self._maybe_done(step)

    async def _flow(
        self,
        scheduled: float,
        flow: dict[str, Any],
        ctx: _Ctx,
        session_end: float | None = None,
    ) -> tuple[str | None, float | None]:
        """Run a flow's steps in order; the first failure ends it and counts once.

        One arrival is one session: it waits ``think_s`` between steps (a user reading the
        page), may hold a connection of its own, and counts as one concurrent session while
        it lasts."""
        import httpx

        name, n_steps = flow["name"], len(flow["steps"])
        think = flow.get("think_s")
        waited = 0.0
        first_sent: float | None = None
        failure: str | None = None
        own: Any = None
        self.open_sessions += 1
        home = ctx.step
        acc = self._acc(home)
        acc.f_max_open = max(acc.f_max_open, self.open_sessions)
        try:
            if flow.get("own_connection"):
                own = ctx.client = self._new_client(
                    base_url=self.cfg["base_url"],
                    limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
                    timeout=httpx.Timeout(float(self.cfg["timeout_s"])),
                    follow_redirects=False,
                    headers={"User-Agent": "redline-load"},
                )
            for index, req in enumerate(flow["steps"]):
                origin = scheduled if index == 0 else time.perf_counter()
                if index and think:
                    pause = self.rng.uniform(think[0], think[1])
                    until = origin + pause
                    await self._think(min(until, session_end) if session_end is not None else until)
                    waited += time.perf_counter() - origin
                    origin = until
                    if self.stopping:
                        break  # a stop during a pause: the remaining steps are not sent
                if index and session_end is not None and time.perf_counter() >= session_end:
                    return failure, first_sent  # the next stage should not wait for a user's pause
                tag = f";flow={identity_tag(flow['name'])};fstep={index + 1}"
                step = self._send_step(ctx, home)
                started = time.perf_counter()
                ctx.observed_end = None
                try:
                    failure, sent_at = await self._send(req, ctx, tag)
                    ended = ctx.observed_end or time.perf_counter()
                    # a request's latency runs from its own start (the first step from the
                    # arrival's schedule), never through think time
                    self._count_flow_request(step, origin, ended, sent_at, failure)
                finally:
                    if step != home:
                        self.inflight_by_step[step] -= 1
                        self._maybe_done(step)
                if first_sent is None:
                    first_sent = sent_at
                # looked up each time: a flush between steps swaps the accumulator out
                stats = self._flow_acc(name, n_steps)
                step_stats = stats.steps[index]
                step_stats.count += 1
                if sent_at is not None:
                    step_stats.hist.record((ended - started) * 1000.0)
                if failure is not None:
                    step_stats.errors += 1
                    stats.breakdown[failure] += 1
                    break
        finally:
            self.open_sessions -= 1
            if own is not None:
                await own.aclose()
        stats = self._flow_acc(name, n_steps)
        stats.count += 1
        elapsed = time.perf_counter() - scheduled
        stats.hist.record(elapsed * 1000.0)
        stats.active_hist.record(max(0.0, elapsed - waited) * 1000.0)
        if failure is not None:
            stats.errors += 1
        return failure, first_sent

    def _send_step(self, ctx: _Ctx, home: int) -> int:
        """Move a flow's next request to the step being sent now (its header and numbers
        follow), held open until it ends. A step already reported done keeps the arrival's."""
        step = self.current_step
        if step <= home or step in self.done_sent:
            step = home
        else:
            self.inflight_by_step[step] += 1
        if step != ctx.step:
            head, _, tail = ctx.run_value.partition(f";step={ctx.step}")
            ctx.run_value = f"{head};step={step}{tail}"
            ctx.step = step
        return step

    def _count_flow_request(
        self,
        step: int,
        origin: float,
        end: float,
        sent_at: float | None,
        failure: str | None,
    ) -> None:
        """One request of a flow, into the step's request numbers."""
        acc = self._acc(step)
        acc.sent += 1
        if sent_at is not None:
            acc.hist.record((end - origin) * 1000.0)
            acc.svc.record((end - sent_at) * 1000.0)
        if failure is None:
            acc.ok += 1
        else:
            acc.errors += 1
            acc.breakdown[failure] += 1

    async def _think(self, deadline: float) -> None:
        """Sleep like a user between steps; a stop cuts it short."""
        while not self.stopping:
            left = deadline - time.perf_counter()
            if left <= 0:
                return
            await asyncio.sleep(min(left, STOP_POLL_S))

    def _flow_acc(self, name: str, steps: int) -> _FlowAcc:
        acc = self.flow_window.get(name)
        if acc is None:
            acc = self.flow_window[name] = _FlowAcc(steps)
        return acc

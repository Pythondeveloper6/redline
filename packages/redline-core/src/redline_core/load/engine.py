"""The parent side of a load run: spawn workers, align them, aggregate, decide.

Process model
    ``N`` worker processes (``multiprocessing`` *spawn* context; default
    ``min(os.cpu_count(), 8)``, never more than the peak target rate) each run one asyncio
    loop with one ``httpx.AsyncClient`` (:mod:`redline_core.load.worker`). Each worker sends
    ``1/N`` of every step's target rate.

Clocking
    The step plan is computed once, up front, and shipped to every worker. When all
    workers report ``ready`` the parent publishes one shared start timestamp (wall-clock
    epoch, ~0.25 s in the future) and sets the ``go`` event. Each worker converts that
    epoch to its own ``time.perf_counter`` timeline once and then follows the plan with
    monotonic arithmetic only, so step boundaries are aligned across processes (to within
    clock-read jitter) without any per-step messaging; fixed-interval arrivals are
    phase-shifted per worker so their union is exactly one request every ``1/rate``.
    The parent never drives step changes – it only ever *stops* the workers (shared stop
    event): ``stop_on``, ``stop_event``, Ctrl-C or a failure.

Aggregation
    Workers stream per-second deltas (counters + :class:`~redline_core.histogram.Histogram`
    bytes) keyed by step. A request belongs to the step it was *sent* in (the same
    ``step=<n>`` it carried in ``X-Redline-Run``), even when it completes later; an arrival
    counts in the step it was scheduled in, so a flow's later requests may count in a later
    step. A step is final once every worker sent ``step_done`` for it (or exited); it is then
    handed to the sink and checked against ``stop_on``.

Statuses: ``done`` (completed, also when ``stop_on`` ended it early – see
``summary["stopped_reason"]``), ``stopped`` (Ctrl-C / ``stop_event``; partial results are
kept) and ``failed`` (a worker crashed or could not start; ``summary["message"]``).
"""

from __future__ import annotations

import importlib.util
import math
import multiprocessing as mp
import os
import queue as queue_mod
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..histogram import Histogram
from .analysis import StepResult, analyze
from .profile import Profile, StepPlan, parse_profile
from .scenario import MetricSource, Scenario, ScenarioError, load_scenario, validate_base_url
from .sinks import MultiSink, RunMeta, RunSink, redact_config

__all__ = ["RunResult", "default_workers", "run"]

READY_TIMEOUT_S = 60.0
START_DELAY_S = 0.25
EXIT_GRACE_S = 5.0
#: ``recording`` of :func:`run`: the ``rec=`` part of ``X-Redline-Run`` (see there)
RECORDING_MODES = ("full", "sampled", "off")

EventCallback = Callable[[str, Any], None]


def default_workers() -> int:
    return max(1, min(os.cpu_count() or 1, 8))


@dataclass
class RunResult:
    run_id: str
    name: str
    status: str  # done | stopped | failed
    config: dict[str, Any]
    created_at: float
    finished_at: float
    steps: list[StepResult] = field(default_factory=list)
    seconds: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    message: str | None = None

    @property
    def knee_step(self) -> int | None:
        return self.summary.get("knee_step")

    @property
    def max_ok_rps(self) -> float | None:
        return self.summary.get("max_ok_rps")

    def to_dict(self, *, include_hist: bool = False) -> dict[str, Any]:
        return {
            "id": self.run_id,
            "name": self.name,
            "status": self.status,
            "config": self.config,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "steps": [s.to_dict(include_hist=include_hist) for s in self.steps],
            "seconds": self.seconds,
            "summary": self.summary,
            "message": self.message,
        }


class _StepAgg:
    def __init__(self, plan: StepPlan, flows: bool = False) -> None:
        self.plan = plan
        #: the scenario has flows: a message of an older protocol is not merged (see ``add``)
        self.flows = flows
        #: a message of an older protocol arrived (for a scenario with flows)
        self.legacy = False
        self.sent = self.ok = self.errors = self.dropped = 0
        self.arrivals = self.arrivals_done = 0
        self.breakdown: Counter[str] = Counter()
        self.hist = Histogram()
        self.svc = Histogram()
        self.ttfb = Histogram()
        self.streams: dict[str, Any] = {}
        self.websockets: dict[str, Any] = {}
        self.sessions: dict[str, Any] = {}
        #: kind -> worker -> highest number open at once
        self.peaks: dict[str, dict[int, int]] = {}
        self.done: dict[int, tuple[float, bool]] = {}  # worker -> (until, partial)
        self.final = False

    def completed_any(self) -> bool:
        return bool(self.ok or self.errors)

    def add(self, m: Mapping[str, Any], worker: int = -1) -> None:
        from .worker import PROTOCOL

        if self.flows and int(m.get("v", 1)) < PROTOCOL:
            # per-arrival numbers of an older worker: a journey is not a request, so they are
            # not mixed in (the run is failed; the controller also refuses such agents)
            self.legacy = True
            return
        # plain requests mean the same per arrival and per request: older counts merge as is
        self.arrivals += m.get("arrivals", m["sent"])
        self.arrivals_done += m.get("arrivals_done", m["ok"] + m["errors"])
        self.sent += m["sent"]
        self.ok += m["ok"]
        self.errors += m["errors"]
        self.dropped += m["dropped"]
        self.breakdown.update(m["breakdown"])
        if m["hist"]:
            self.hist.merge(Histogram.from_bytes(m["hist"]))
        if m["svc"]:
            self.svc.merge(Histogram.from_bytes(m["svc"]))
        if m.get("ttfb"):
            self.ttfb.merge(Histogram.from_bytes(m["ttfb"]))
        extra = m.get("extra") or {}
        if "streams" in extra:
            _merge_extra(self.streams, extra["streams"], ("ttlb",), self.peaks, "streams", worker)
        if "sessions" in extra:
            _merge_extra(self.sessions, extra["sessions"], (), self.peaks, "sessions", worker)
        if "websockets" in extra:
            _merge_extra(
                self.websockets,
                extra["websockets"],
                ("connect", "latency"),
                self.peaks,
                "websockets",
                worker,
            )


def _plain(extra: Mapping[str, Any]) -> dict[str, Any]:
    """Stream/websocket numbers for a step result: histograms become p50/p95 pairs."""
    out: dict[str, Any] = {}
    for key, value in extra.items():
        if isinstance(value, Histogram):
            out[f"{key}_p50_ms"] = round(value.percentile(50), 3)
            out[f"{key}_p95_ms"] = round(value.percentile(95), 3)
        else:
            out[key] = value
    return out


def _merge_extra(
    into: dict[str, Any],
    part: Mapping[str, Any],
    hists: tuple[str, ...],
    peaks: dict[str, dict[int, int]],
    kind: str,
    worker: int,
) -> None:
    """Add one worker's stream/websocket numbers to a step's: counts add, histograms merge,
    and ``max_open`` is the sum of each worker's own peak (an upper bound that is tight at
    steady state, when the workers are balanced)."""
    for key, value in part.items():
        if key in hists:
            if value:
                h = into.setdefault(key, Histogram())
                h.merge(Histogram.from_bytes(value))
        elif key == "max_open":
            by_worker = peaks.setdefault(kind, {})
            by_worker[worker] = max(by_worker.get(worker, 0), int(value))
            into[key] = sum(by_worker.values())
        else:
            into[key] = into.get(key, 0) + value


class _Window:
    """Per-second live numbers (merged across steps and workers)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.sent = self.ok = self.errors = self.dropped = 0
        self.hist = Histogram()

    def add(self, m: Mapping[str, Any]) -> None:
        self.sent += m["sent"]
        self.ok += m["ok"]
        self.errors += m["errors"]
        self.dropped += m["dropped"]
        if m["hist"]:
            self.hist.merge(Histogram.from_bytes(m["hist"]))


def _coerce_profile(profile: Profile | Mapping[str, Any] | None, scenario: Scenario) -> Profile:
    if profile is None:
        return scenario.profile
    if isinstance(profile, Profile):
        return profile
    return parse_profile(profile, "profile")


def run(
    scenario: Scenario | Mapping[str, Any] | str | os.PathLike[str],
    profile: Profile | Mapping[str, Any] | None = None,
    sink: RunSink | Iterable[RunSink] | None = None,
    stop_event: Any = None,
    *,
    base_url: str | None = None,
    workers: int | None = None,
    run_id: str | None = None,
    name: str | None = None,
    on_event: EventCallback | None = None,
    probe: Callable[[], Any] | None = None,
    agents: Sequence[str] | None = None,
    agent_token: str | None = None,
    agent_verify: bool | str = True,
    recording: str = "sampled",
) -> RunResult:
    """Run a load test and return its :class:`RunResult` (blocking).

    ``recording`` is sent to every worker as the ``rec=`` part of ``X-Redline-Run``:
    ``sampled`` (the default: the application's ``run_sample_rate`` and
    ``run_sample_max_per_s``), ``full`` (keep every request, no cap; measures the recorder
    at full load) or ``off`` (the application records nothing for this run).

    ``stop_event`` is anything with ``is_set()`` (``threading.Event``, a multiprocessing
    event, :class:`~redline_core.load.control.StopFile`); setting it stops the run
    gracefully with status ``stopped``. ``on_event(kind, data)`` receives live events:
    ``("start", RunMeta)``, ``("second", dict)``, ``("step", StepResult)``,
    ``("stopping", reason)``. ``probe`` is called once after the run is registered and
    before any load; when it raises, the run ends ``failed`` with its message. ``agents`` are
    the URLs of ``redline load agent`` services (with their ``agent_token``) that run workers
    on other hosts; without ``workers`` the controller itself then runs none.

    Workers are started with the *spawn* method, so a script calling this must guard its
    entry point with ``if __name__ == "__main__":``.
    """
    if recording not in RECORDING_MODES:
        raise ScenarioError(f"must be one of {', '.join(RECORDING_MODES)} (got {recording!r})")
    sc = load_scenario(scenario)
    if base_url is not None:
        sc = sc.replace(base_url=validate_base_url(base_url, "--base-url"))
    if not sc.base_url:
        raise ScenarioError("is required (in the scenario or via --base-url)", "base_url")
    prof = _coerce_profile(profile, sc)
    sc = sc.replace(profile=prof)
    if importlib.util.find_spec("httpx") is None:
        raise RuntimeError("the load tester needs httpx: pip install 'redline-core[load]'")

    _preflight(sc)
    plans = prof.plan()
    remote_plan: list[tuple[Any, int]] = []
    if agents:
        from .agent import RemoteAgent, protocol_problem

        if not agent_token:
            raise ScenarioError("agents need a token (--agent-token-file or REDLINE_AGENT_TOKEN)")
        for url in agents:
            handle = RemoteAgent(url, agent_token, verify=agent_verify)
            info = handle.info()  # reachable, token accepted, clock offset measured
            if problem := protocol_problem(info, flows=bool(sc.flows)):
                raise ScenarioError(f"agent {url}: {problem}")
            remote_plan.append((handle, min(handle.cpus, 8)))
        local = workers if workers is not None else (sc.workers or 0)
    else:
        local = workers or sc.workers or default_workers()
    cap = max(1, math.ceil(prof.max_rps))
    total = local + sum(c for _, c in remote_plan)
    while total > cap:  # never more workers than requests per second: trim the largest group
        sizes = [local, *(c for _, c in remote_plan)]
        biggest = max(range(len(sizes)), key=lambda i: sizes[i])
        if sizes[biggest] <= (0 if biggest == 0 else 1):
            break
        if biggest == 0:
            local -= 1
        else:
            remote_plan[biggest - 1] = (remote_plan[biggest - 1][0], sizes[biggest] - 1)
        total -= 1
    n_workers = max(1, total)
    run_id = run_id or uuid.uuid4().hex
    run_name = name or sc.name
    config = redact_config(sc.to_dict())  # what sinks/results keep: never raw secrets
    config["workers"] = n_workers
    created_at = time.time()
    meta = RunMeta(id=run_id, name=run_name, created_at=created_at, config=config)

    sinks = MultiSink([sink] if isinstance(sink, RunSink) else (sink or []))
    emit = on_event or (lambda kind, data: None)
    sinks.start(meta)
    emit("start", meta)

    if probe is not None:
        try:
            probe()
        except Exception as exc:  # a failed probe ends the run before any load is sent
            message = str(exc)
            summary = analyze([])
            _attach_recording(summary, recording)
            summary["message"] = message
            sinks.finish(run_id, "failed", summary)
            return RunResult(
                run_id=run_id,
                name=run_name,
                status="failed",
                config=config,
                created_at=created_at,
                finished_at=time.time(),
                steps=[],
                seconds=[],
                summary=summary,
                message=message,
            )

    engine = _Engine(
        sc,
        plans,
        n_workers,
        run_id,
        stop_event,
        sinks,
        emit,
        local_n=local,
        remote=remote_plan,
        recording=recording,
    )
    status, message = engine.execute()
    steps = engine.finished_steps
    summary = analyze(steps, engine.seconds, {p.index: p.start_s for p in plans})
    #: runs of this build measure step latency per request; older stored runs have no key
    summary["latency_unit"] = "request"
    _attach_resources(summary, sc, steps, sinks, run_id, engine.metric_source_errors)
    _attach_recording(summary, recording)
    if engine.flow_stats:
        by_name = {f.name: f for f in sc.flows}
        summary["flows"] = {
            name: stats.to_dict(by_name[name])
            for name, stats in engine.flow_stats.items()
            if stats.count
        }
    if engine.identity_counts:
        summary["identities"] = _identity_summary(engine.identity_counts)
    if engine.stopped_reason:
        summary["stopped_reason"] = engine.stopped_reason
    if message:
        summary["message"] = message
    sinks.finish(run_id, status, summary)
    return RunResult(
        run_id=run_id,
        name=run_name,
        status=status,
        config=config,
        created_at=created_at,
        finished_at=time.time(),
        steps=steps,
        seconds=engine.seconds,
        summary=summary,
        message=message,
    )


def _attach_recording(summary: dict[str, Any], mode: str) -> None:
    from ..run_metrics import merge_recording

    records = [step["recording"] for step in summary.get("resources", []) if "recording" in step]
    summary["recording"] = {
        "mode": mode,
        "measured_steps": len(records),
        **merge_recording(records),
    }


def _attach_resources(
    summary: dict[str, Any],
    sc: Scenario,
    steps: list[StepResult],
    sinks: MultiSink,
    run_id: str,
    live_errors: set[str],
) -> None:
    """Pull in the metric sources' numbers, then add what the application sampled about
    itself (CPU, memory, GC, pool) and the likely limiting resource to the summary."""
    from .. import run_metrics
    from ..run_metrics import run_sources

    failed = run_sources(
        [source for source in sc.metric_sources if isinstance(source, str)],
        steps,
        lambda step, values, ts: sinks.save_metrics(run_id, step, values, ts),
    )
    if failed or live_errors:
        summary["metric_source_errors"] = sorted(set(failed) | live_errors)
    if steps and any(callable(getattr(s, "resource_report", None)) for s in sinks.sinks):
        # the application writes its counters once per interval: wait for the write that
        # holds the run's last requests, or the summary misses up to a second of them
        time.sleep(run_metrics.INTERVAL_S + 0.25)
    try:
        report = sinks.resource_report(run_id, summary.get("knee_step"))
    except Exception:  # metrics are an extra: never fail the run for them
        report = None
    if report:
        summary["resources"] = report["steps"]
        if report.get("limiting_resource"):
            summary["limiting_resource"] = report["limiting_resource"]


def _request_cfg(r: Any) -> dict[str, Any]:
    """One request as the plain dict a worker process receives."""
    return {
        "method": r.method,
        "path": r.path,
        "weight": r.weight,
        "headers": dict(r.headers),
        "json": r.json,
        "has_json": r.has_json,
        "body": r.body,
        "expect_status": list(r.expect_status) if r.expect_status else None,
        "expect": [dict(rule) for rule in r.expect],
        "max_ms": r.max_ms,
        "extract": {k: dict(v) for k, v in r.extract.items()},
        "type": r.type,
        "hold_s": r.hold_s,
        "messages": list(r.messages),
        "reply_timeout_s": r.reply_timeout_s,
    }


class _FlowStats:
    """Run-wide numbers of one flow, merged from the workers' ticks."""

    def __init__(self, steps: int) -> None:
        self.count = self.errors = 0
        self.breakdown: Counter[str] = Counter()
        self.hist = Histogram()
        self.active_hist = Histogram()
        self.steps = [[0, 0, Histogram()] for _ in range(steps)]  # count, errors, hist

    def add(self, m: Mapping[str, Any]) -> None:
        self.count += m["count"]
        self.errors += m["errors"]
        self.breakdown.update(m["breakdown"])
        if m["hist"]:
            self.hist.merge(Histogram.from_bytes(m["hist"]))
        if m.get("active_hist"):
            self.active_hist.merge(Histogram.from_bytes(m["active_hist"]))
        for mine, theirs in zip(self.steps, m["steps"], strict=False):
            mine[0] += theirs["count"]
            mine[1] += theirs["errors"]
            if theirs["hist"]:
                mine[2].merge(Histogram.from_bytes(theirs["hist"]))

    def to_dict(self, flow: Any) -> dict[str, Any]:
        h = self.hist
        result = {
            "count": self.count,
            "errors": self.errors,
            "error_rate": round(self.errors / self.count, 4) if self.count else 0.0,
            "p50_ms": round(h.percentile(50), 3),
            "p95_ms": round(h.percentile(95), 3),
            "p99_ms": round(h.percentile(99), 3),
            "error_breakdown": dict(self.breakdown),
            "steps": [
                {
                    "step": i + 1,
                    "name": flow.steps[i].name,
                    "count": c,
                    "errors": err,
                    "p50_ms": round(hist.percentile(50), 3),
                    "p95_ms": round(hist.percentile(95), 3),
                }
                for i, (c, err, hist) in enumerate(self.steps)
            ],
        }
        if self.active_hist.count == self.count:
            result["active_p50_ms"] = round(self.active_hist.percentile(50), 3)
            result["active_p95_ms"] = round(self.active_hist.percentile(95), 3)
        return result


def _identity_summary(counts: Counter[str]) -> dict[str, Any]:
    """Requests per identity (names only, never header or cookie values)."""
    out: dict[str, Any] = {"count": len(counts), "requests": sum(counts.values())}
    if len(counts) <= 200:
        out["by_name"] = dict(sorted(counts.items()))
    else:
        values = sorted(counts.values())
        out["min"], out["max"] = values[0], values[-1]
    return out


def _preflight(sc: Scenario) -> None:
    """Resolve identities and data files in the parent, so a missing file, environment
    variable or column fails the run before any worker starts."""
    from .scenario import _strings_of
    from .variation import DataFeed, data_refs, load_identities

    if sc.identities or sc.identities_file:
        load_identities(sc.identities, sc.identities_file, sc.base_dir)
    if sc.data:
        feed = DataFeed(sc.data, 0, 1)
        for r in [*sc.requests, *(s for f in sc.flows for s in f.steps)]:
            refs = data_refs(r.path)
            for _, text in _strings_of(
                {"headers": r.headers, "json": r.json if r.has_json else None, "body": r.body}
            ):
                refs += data_refs(text)
            feed.check_columns(refs)


class _Engine:
    def __init__(
        self,
        sc: Scenario,
        plans: list[StepPlan],
        n_workers: int,
        run_id: str,
        stop_event: Any,
        sinks: MultiSink,
        emit: EventCallback,
        *,
        local_n: int | None = None,
        remote: Sequence[tuple[Any, int]] = (),
        recording: str = "sampled",
    ) -> None:
        self.recording = recording
        self.local_n = n_workers if local_n is None else local_n
        #: ``[(agent, [global worker numbers])]``: local workers come first
        self.remote: list[tuple[Any, list[int]]] = []
        first = self.local_n
        for handle, count in remote:
            self.remote.append((handle, list(range(first, first + count))))
            first += count
        self.pumps: list[threading.Thread] = []
        self.gen_cpu: dict[int, float] = {}
        self.sc = sc
        self.plans = plans
        self.n = n_workers
        self.run_id = run_id
        self.external_stop = stop_event
        self.sinks = sinks
        self.emit = emit
        self.aggs = {p.index: _StepAgg(p, flows=bool(sc.flows)) for p in plans}
        self.finished_steps: list[StepResult] = []
        self.seconds: list[dict[str, Any]] = []
        self.window = _Window()
        self.stopped_reason: str | None = None
        self.identity_counts: Counter[str] = Counter()
        self.flow_stats = {f.name: _FlowStats(len(f.steps)) for f in sc.flows}
        self.start_epoch = 0.0
        self.metric_source_errors: set[str] = set()
        self._metric_stop = threading.Event()
        self._metric_samples: queue_mod.SimpleQueue = queue_mod.SimpleQueue()
        self.exited: set[int] = set()
        self.errors: dict[int, str] = {}

    def _worker_cfg(self, k: int) -> dict[str, Any]:
        sc = self.sc
        return {
            "worker": k,
            "workers": self.n,
            "run_id": self.run_id,
            "recording": self.recording,
            "parent_pid": os.getpid(),
            "base_url": sc.base_url,
            "headers": dict(sc.headers),
            "timeout_s": sc.timeout_s,
            "connections": sc.connections,
            "max_inflight": sc.max_inflight,
            "poisson": sc.profile.poisson,
            "seed": sc.seed,
            "requests": [_request_cfg(r) for r in sc.requests],
            "flows": [
                {
                    "name": f.name,
                    "weight": f.weight,
                    "steps": [_request_cfg(s) for s in f.steps],
                    "think_s": list(f.think_s) if f.think_s else None,
                    "own_connection": f.own_connection,
                }
                for f in sc.flows
            ],
            "steps": [(p.index, p.target_rps, p.start_s, p.duration_s) for p in self.plans],
            # a users run: (index, users, start, duration) per stage; workers hold their share
            **(
                {
                    "user_steps": [
                        (p.index, p.target_users, p.start_s, p.duration_s) for p in self.plans
                    ]
                }
                if any(p.target_users for p in self.plans)
                else {}
            ),
            "_crash_after_s": sc.extra.get("_crash_after_s"),
            "identities": [dict(i) for i in sc.identities],
            "identities_file": sc.identities_file,
            "identity_mode": sc.identity_mode,
            "sticky_scope": sc.sticky_scope,
            "max_sessions": sc.max_sessions,
            "cookies": sc.cookies,
            "data": [d.to_dict() for d in sc.data],
            "auth": sc.auth.to_dict() if sc.auth else None,
            "base_dir": sc.base_dir,
        }

    def _start_live_metrics(self) -> None:
        from ..run_metrics import sample_live_source

        for source in self.sc.metric_sources:
            if isinstance(source, MetricSource):
                threading.Thread(
                    target=sample_live_source,
                    args=(
                        source.callable,
                        source.interval_s,
                        self.plans,
                        self.start_epoch,
                        self._metric_stop,
                        self._publish_metric,
                    ),
                    daemon=True,
                    name="redline-live-metrics",
                ).start()

    def _publish_metric(self, spec, sample) -> None:
        self._metric_samples.put((spec, sample))

    def _save_live_metrics(self) -> None:
        while True:
            try:
                spec, sample = self._metric_samples.get_nowait()
            except queue_mod.Empty:
                return
            if sample is None:
                self.metric_source_errors.add(spec)
            else:
                step, values, ts = sample
                self.sinks.save_metrics(self.run_id, step, values, ts)

    # ------------------------------------------------------------------ lifecycle
    def execute(self) -> tuple[str, str | None]:
        from .worker import worker_main

        ctx = mp.get_context("spawn")
        self.q = ctx.Queue()
        self.go = ctx.Event()
        self.stop = ctx.Event()
        self.start_at = ctx.Value("d", 0.0)
        self.procs = [
            ctx.Process(
                target=worker_main,
                args=(self._worker_cfg(k), self.q, self.go, self.start_at, self.stop),
                name=f"redline-load-{k}",
                daemon=True,
            )
            for k in range(self.local_n)
        ]
        status, message = "done", None
        interrupted = 0
        try:
            for p in self.procs:
                p.start()
            try:
                failure = self._prepare_agents()
                status, message = ("failed", failure) if failure else self._wait_ready()
                if status == "done":
                    delay = START_DELAY_S + (1.5 if self.remote else 0.0)
                    self.start_epoch = time.time() + delay
                    self.start_at.value = self.start_epoch
                    for handle, _ in self.remote:
                        handle.start(self.start_epoch)
                    self.go.set()
                    self._start_live_metrics()
                    status, message = self._loop()
            except KeyboardInterrupt:
                interrupted += 1
                status = "stopped"
                self._request_stop("interrupted (Ctrl-C)")
                status, message = self._loop(status="stopped")
        except KeyboardInterrupt:  # second Ctrl-C: give up waiting
            status = "stopped"
            interrupted += 1
        finally:
            self._metric_stop.set()
            self._save_live_metrics()
            self._shutdown(force=interrupted > 1 or status == "failed")
        self._finalize_remaining()
        return status, message

    def _remote_cfg(self, k: int) -> dict[str, Any]:
        """A worker's config for an agent: identities and data rows inline (the agent reads no
        files), no parent pid, and no token command or callable."""
        from .variation import load_data_rows, load_identities

        sc = self.sc
        if sc.auth is not None and sc.auth.provider != "request":
            raise ScenarioError(
                "an agent cannot run a token command or callable; use auth.provider = 'request'",
                "auth",
            )
        cfg = self._worker_cfg(k)
        cfg.pop("parent_pid", None)
        cfg.pop("_crash_after_s", None)
        cfg["base_dir"] = None
        if sc.identities or sc.identities_file:
            cfg["identities"] = [
                {
                    "name": i.name,
                    "headers": dict(i.headers),
                    "cookies": dict(i.cookies),
                    "fields": dict(i.fields),  # the token request reads them ({identity:field})
                }
                for i in load_identities(sc.identities, sc.identities_file, sc.base_dir)
            ]
            cfg["identities_file"] = None
        if sc.data:
            cfg["data_rows"] = {d.name: load_data_rows(d) for d in sc.data}
        return cfg

    def _prepare_agents(self) -> str | None:
        """Send each agent its workers (in parallel), then start streaming their events."""
        if not self.remote:
            return None
        results: dict[int, str | None] = {}

        def prepare(i: int, handle: Any, idxs: list[int]) -> None:
            try:
                handle.prepare(self.run_id, [self._remote_cfg(k) for k in idxs])
                results[i] = None
            except Exception as exc:
                results[i] = f"{type(exc).__name__}: {exc}"

        threads = [
            threading.Thread(target=prepare, args=(i, h, idxs), daemon=True)
            for i, (h, idxs) in enumerate(self.remote)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        failed = [r for r in results.values() if r]
        if failed:
            for handle, _ in self.remote:
                handle.stop()
            return failed[0]
        for handle, idxs in self.remote:
            for k in idxs:
                self.q.put({"type": "ready", "worker": k, "pid": 0})
            pump = threading.Thread(
                target=self._pump_agent, args=(handle, idxs), name="redline-agent-pump", daemon=True
            )
            pump.start()
            self.pumps.append(pump)
        return None

    def _pump_agent(self, handle: Any, idxs: list[int]) -> None:
        """Feed an agent's worker messages into the engine's queue until it is finished."""
        from .agent import decode_event

        after, failures = 0, 0
        while True:
            try:
                batch = handle.events(after, 2.0)
                failures = 0
            except Exception as exc:
                failures += 1
                if failures >= 3:
                    self.q.put(
                        {"type": "error", "worker": idxs[0], "message": f"agent lost: {exc}",
                         "traceback": ""}
                    )  # fmt: skip
                    return
                time.sleep(0.5)
                continue
            for event in batch["events"]:
                self.q.put(decode_event(event))
            after = batch["next"]
            if batch["finished"]:
                return

    def _stop_agents(self) -> None:
        for handle, _ in self.remote:
            threading.Thread(target=handle.stop, daemon=True).start()

    def _wait_ready(self) -> tuple[str, str | None]:
        ready: set[int] = set()
        deadline = time.monotonic() + READY_TIMEOUT_S
        while len(ready) < self.n:
            if self._external_stop_set():
                self._request_stop("stopped before start")
                return "stopped", None
            try:
                msg = self.q.get(timeout=0.1)
            except queue_mod.Empty:
                msg = None
            if msg is not None:
                if msg["type"] == "ready":
                    ready.add(msg["worker"])
                elif msg["type"] == "error":
                    return "failed", f"worker {msg['worker']} failed: {msg['message']}"
            dead = self._dead_workers()
            if dead:
                return "failed", dead
            if time.monotonic() > deadline:
                return "failed", f"workers did not start within {READY_TIMEOUT_S:.0f}s"
        return "done", None

    def _external_stop_set(self) -> bool:
        ev = self.external_stop
        try:
            return bool(ev is not None and ev.is_set())
        except Exception:  # pragma: no cover - a broken stop object never kills the run
            return False

    def _request_stop(self, reason: str) -> None:
        if not self.stop.is_set():
            self.stopped_reason = self.stopped_reason or reason
            self.stop.set()
            self._stop_agents()
            self.emit("stopping", reason)

    def _dead_workers(self) -> str | None:
        for k, p in enumerate(self.procs):
            if k in self.exited or p.is_alive():
                continue
            # it may have exited cleanly with its "exit" still in the queue
            if p.exitcode == 0:
                continue
            if k in self.errors:
                return f"worker {k} failed: {self.errors[k]}"
            return f"worker {k} exited unexpectedly (exit code {p.exitcode})"
        return None

    def _loop(self, status: str = "done") -> tuple[str, str | None]:
        next_second = time.monotonic() + 1.0
        message: str | None = None
        dead_since: float | None = None
        while len(self.exited) < self.n:
            self._save_live_metrics()
            if status == "done" and self._external_stop_set():
                status = "stopped"
                self._request_stop("stop requested")
            try:
                msg = self.q.get(timeout=0.1)
            except queue_mod.Empty:
                msg = None
            if msg is not None:
                failure = self._handle(msg)
                if failure:
                    self._request_stop("worker failure")
                    return "failed", failure
            now = time.monotonic()
            if now >= next_second:
                self._emit_second()
                next_second = now + 1.0
            dead = self._dead_workers()
            if dead:
                # give the queue a moment to deliver a crashed worker's last message
                dead_since = dead_since or now
                if now - dead_since > 0.5:
                    self._request_stop("worker failure")
                    return "failed", dead
            # a worker that ended cleanly but whose "exit" got lost
            for k, p in enumerate(self.procs):
                if k not in self.exited and not p.is_alive() and p.exitcode == 0:
                    if dead_since is None:
                        dead_since = now
                    elif now - dead_since > 1.0:
                        self.exited.add(k)
            self._finalize_ready()
        self._emit_second()
        return status, message

    def _handle(self, msg: Mapping[str, Any]) -> str | None:
        kind = msg["type"]
        k = msg.get("worker", -1)
        if kind == "tick":
            cpu = msg.get("cpu_pct")
            for step in msg["steps"]:
                if isinstance(cpu, (int, float)):
                    self.gen_cpu[step] = max(self.gen_cpu.get(step, 0.0), float(cpu))
            for step, m in msg["steps"].items():
                agg = self.aggs.get(step)
                if agg is not None:
                    agg.add(m, k)
                    if agg.legacy:
                        return (
                            f"worker {k} is of an older build (protocol 1): a scenario with "
                            "flows needs protocol 2 on every agent"
                        )
                self.window.add(m)
                if m.get("identities"):
                    self.identity_counts.update(m["identities"])
            for name, fm in (msg.get("flows") or {}).items():
                stats = self.flow_stats.get(name)
                if stats is not None:
                    stats.add(fm)
        elif kind == "step_done":
            agg = self.aggs.get(msg["step"])
            if agg is not None:
                agg.done[k] = (msg["until"], msg["partial"])
        elif kind == "exit":
            self.exited.add(k)
        elif kind == "error":
            self.errors[k] = msg["message"]
            return f"worker {k} failed: {msg['message']}"
        self._finalize_ready()
        return None

    # ------------------------------------------------------------------ steps
    def _finalize_ready(self) -> None:
        for plan in self.plans:
            agg = self.aggs[plan.index]
            if agg.final:
                continue
            if not all(k in agg.done or k in self.exited for k in range(self.n)):
                return  # steps are finalized in order
            self._finalize(agg)

    def _finalize_remaining(self) -> None:
        for plan in self.plans:
            agg = self.aggs[plan.index]
            if not agg.final:
                self._finalize(agg)

    def _finalize(self, agg: _StepAgg) -> None:
        agg.final = True
        started = bool(agg.done) or agg.sent or agg.dropped or agg.completed_any()
        if not started:
            return
        plan = agg.plan
        partial = any(p for _, p in agg.done.values()) or len(agg.done) < self.n
        until = max((u for u, _ in agg.done.values()), default=0.0)
        if not agg.done:
            until = plan.duration_s
        duration = until if partial else plan.duration_s
        result = StepResult(
            step=plan.index,
            target_rps=plan.target_rps,
            started_at=self.start_epoch + plan.start_s,
            ended_at=self.start_epoch + plan.start_s + duration,
            duration_s=duration,
            sent=agg.sent,
            arrivals=agg.arrivals,
            arrivals_done=agg.arrivals_done,
            target_users=plan.target_users,
            ok=agg.ok,
            errors=agg.errors,
            dropped=agg.dropped,
            error_breakdown=dict(agg.breakdown),
            hist=agg.hist,
            service_hist=agg.svc,
            partial=partial,
            ttfb_hist=agg.ttfb,
            streams=_plain(agg.streams),
            websockets=_plain(agg.websockets),
            sessions=_plain(agg.sessions),
            generator_cpu_pct=self.gen_cpu.get(plan.index),
        )
        if result.sent == 0 and result.dropped == 0 and partial:
            return
        self.finished_steps.append(result)
        self.sinks.step(self.run_id, result)
        self.emit("step", result)
        if not partial and not self.stop.is_set():
            reason = self.sc.profile.stop_on.breached(result.error_rate, result.p(95))
            if reason:
                self._request_stop(f"stop_on at step {result.step}: {reason}")

    def _emit_second(self) -> None:
        w = self.window
        if not (w.sent or w.ok or w.errors or w.dropped):
            return
        elapsed = time.time() - self.start_epoch
        current = None
        for plan in self.plans:
            if plan.start_s <= elapsed:
                current = plan
        sec = {
            "t": round(elapsed, 3),
            "step": current.index if current else None,
            "target_rps": current.target_rps if current else None,
            "sent": w.sent,
            "ok": w.ok,
            "errors": w.errors,
            "dropped": w.dropped,
            "p50_ms": round(w.hist.percentile(50), 3) if w.hist.count else 0.0,
            "p95_ms": round(w.hist.percentile(95), 3) if w.hist.count else 0.0,
        }
        self.seconds.append(sec)
        self.emit("second", sec)
        w.reset()

    # ------------------------------------------------------------------ teardown
    def _shutdown(self, *, force: bool) -> None:
        self.stop.set()
        self.go.set()  # release workers still waiting to start
        if self.remote:
            self._stop_agents()
            for pump in self.pumps:  # their last ticks and exits are still on the way
                pump.join(timeout=1.0 if force else 8.0)
            for handle, _ in self.remote:
                handle.close()
        deadline = time.monotonic() + (0.5 if force else self.sc.timeout_s + EXIT_GRACE_S)
        # keep draining so workers never block on a full pipe while exiting
        while any(p.is_alive() for p in self.procs) and time.monotonic() < deadline:
            try:
                msg = self.q.get(timeout=0.05)
            except (queue_mod.Empty, OSError, EOFError):
                continue
            except KeyboardInterrupt:
                force = True
                deadline = min(deadline, time.monotonic() + 0.5)
                continue
            try:
                self._handle(msg)
            except Exception:  # pragma: no cover
                pass
        for p in self.procs:
            if p.is_alive():
                p.terminate()
        for p in self.procs:
            p.join(timeout=2.0)
            if p.is_alive():  # pragma: no cover
                p.kill()
                p.join(timeout=1.0)
        # late messages (final ticks) still in the queue
        while True:
            try:
                msg = self.q.get(timeout=0.05)
            except (queue_mod.Empty, OSError, EOFError):
                break
            self._handle(msg)
        self.q.close()
        self.q.cancel_join_thread()

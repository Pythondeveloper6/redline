"""Resource metrics sampled by the application during a run, and the limiting resource."""

from __future__ import annotations

import time

import pytest

from redline_core import run_metrics as rm
from redline_core.api import RedlineAPI
from redline_core.conf import Settings
from redline_core.recorder import Recorder
from redline_core.runs import Run
from redline_core.storage import SQLiteStore


@pytest.fixture
def store(tmp_path):
    s = SQLiteStore(str(tmp_path / "m.db"), background=False)
    yield s
    s.close()


def sample(step, **values):
    return {"step": step, "ts": time.time(), "pid": 1, **values}


# ---------------------------------------------------------------- storage
def test_samples_round_trip_and_follow_the_run(store):
    store.save_run(Run(id="r1", name="x", status="running"))
    store.save_run_metrics(
        "r1", 1, {"cpu_pct": 40.5, "rss_mb": 120, "bad": "x", "nan": float("nan")}, pid=7
    )
    store.save_run_metrics("r1", 2, {"cpu_pct": 90}, pid=7)
    got = store.run_metric_samples("r1")
    assert [(s["step"], s["pid"]) for s in got] == [(1, 7), (2, 7)]
    assert got[0]["cpu_pct"] == 40.5 and "bad" not in got[0] and "nan" not in got[0]
    store.save_run_metrics("r1", 1, {"only_text": "x"})  # nothing numeric: nothing stored
    assert len(store.run_metric_samples("r1")) == 2
    store.delete_run("r1")
    assert store.run_metric_samples("r1") == []


def test_samples_per_run_are_capped(store):
    store.MAX_METRIC_SAMPLES = 5
    for i in range(12):
        store.save_run_metrics("r2", 1, {"cpu_pct": i}, ts=1000.0 + i)
    kept = store.run_metric_samples("r2")
    assert len(kept) == 5 and kept[-1]["cpu_pct"] == 11


# ---------------------------------------------------------------- analysis
def test_aggregate_per_step():
    out = rm.aggregate([sample(1, cpu_pct=10), sample(1, cpu_pct=30), sample(2, cpu_pct=80)])
    assert [s["step"] for s in out] == [1, 2]
    assert out[0]["metrics"]["cpu_pct"] == {"avg": 20.0, "max": 30.0}
    assert out[0]["samples"] == 2 and out[0]["workers"] == 1


def steps(*rows):
    return rm.aggregate([sample(i + 1, **r) for i, r in enumerate(rows)])


def test_a_pool_of_five_with_waiting_requests_is_the_limit():
    per_step = steps(
        {"pool_capacity": 5, "pool_checked_out": 1, "pool_wait_ms": 0.0, "cpu_pct": 20},
        {"pool_capacity": 5, "pool_checked_out": 5, "pool_wait_ms": 40.0, "cpu_pct": 30},
    )
    verdict = rm.limiting_resource(per_step, 2)
    assert verdict["resource"] == "pool" and verdict["step"] == 2
    assert "connection pool exhausted (5/5 checked out)" in verdict["detail"]
    assert "wait time 40x" in verdict["detail"]


def test_cpu_and_gc_and_unknown():
    cpu = steps({"cpu_pct": 20}, {"cpu_pct": 96})
    assert rm.limiting_resource(cpu, 2)["resource"] == "cpu"
    gc_heavy = steps({"cpu_pct": 20}, {"cpu_pct": 50, "gc_pause_ms": 180})
    assert rm.limiting_resource(gc_heavy, 2)["resource"] == "gc"
    calm = steps({"cpu_pct": 20}, {"cpu_pct": 30})
    assert rm.limiting_resource(calm, 2)["resource"] == "unknown"
    assert rm.limiting_resource([], None) is None


def test_a_pool_that_is_full_but_not_waited_on_is_not_blamed():
    per_step = steps({"pool_capacity": 5, "pool_checked_out": 5, "pool_wait_ms": 0.5})
    assert rm.limiting_resource(per_step, 1)["resource"] == "unknown"


def test_memory_growth_is_a_note_not_the_limit():
    per_step = steps({"rss_mb": 100, "cpu_pct": 10}, {"rss_mb": 180, "cpu_pct": 20})
    verdict = rm.limiting_resource(per_step, 2)
    assert verdict["resource"] == "unknown" and "memory grew from 100 to 180 MB" in verdict["note"]


# ---------------------------------------------------------------- sampler
def test_the_sampler_only_samples_a_registered_running_run(store):
    store.save_run(Run(id="live", name="x", status="running"))
    sampler = rm.RunMetricsSampler(store, interval=0.05)
    sampler.note("made-up", "1")  # not in the store: ignored
    sampler.note("live", "probe")  # the recording probe is not a step
    assert sampler._thread is None
    sampler.note("live", "2")
    deadline = time.time() + 5
    while time.time() < deadline and not store.run_metric_samples("live"):
        time.sleep(0.05)
    got = store.run_metric_samples("live")
    assert got and got[0]["step"] == 2 and "cpu_pct" in got[0] and got[0]["threads"] >= 1
    assert store.run_metric_samples("made-up") == []


def test_the_recorder_starts_sampling_for_tagged_requests(store):
    store.save_run(Run(id="rec", name="x", status="running"))
    rec = Recorder(Settings(), store)
    sampler = rm.sampler_for(store)
    sampler.interval = 0.05
    with rec.recording(method="GET", path="/a", headers={"X-Redline-Run": "rec;step=3"}):
        pass
    deadline = time.time() + 5
    while time.time() < deadline and not store.run_metric_samples("rec"):
        time.sleep(0.05)
    assert store.run_metric_samples("rec")[0]["step"] == 3


def test_run_metrics_can_be_switched_off(store):
    store.save_run(Run(id="off", name="x", status="running"))
    rec = Recorder(Settings(run_metrics=False), store)
    with rec.recording(method="GET", path="/a", headers={"X-Redline-Run": "off;step=1"}):
        pass
    time.sleep(0.3)
    assert store.run_metric_samples("off") == []


# ---------------------------------------------------------------- API and sources
def test_api_reports_steps_and_the_limiting_resource(store):
    store.save_run(Run(id="a1", name="x", status="done", summary={"knee_step": 2}))
    store.save_run_metrics(
        "a1", 1, {"pool_capacity": 5, "pool_checked_out": 1, "pool_wait_ms": 0.0}
    )
    store.save_run_metrics(
        "a1", 2, {"pool_capacity": 5, "pool_checked_out": 5, "pool_wait_ms": 30.0}
    )
    status, payload = RedlineAPI(store, Settings()).dispatch("GET", "api/runs/a1/metrics")
    assert status == 200 and len(payload["steps"]) == 2
    assert payload["limiting_resource"]["resource"] == "pool"
    assert RedlineAPI(store, Settings()).dispatch("GET", "api/runs/none/metrics")[0] == 404


def test_remote_generators_can_add_metric_source_numbers(tmp_path):
    store = SQLiteStore(str(tmp_path / "r.db"), background=False)
    api = RedlineAPI(store, Settings(accept_remote_runs=True))
    body = {"id": "rr", "name": "x", "created_at": 1.0, "config": {}}
    assert api.dispatch("POST", "api/runs/register", body=body)[0] == 201
    status, payload = api.dispatch(
        "POST", "api/runs/rr/metrics", body={"step": 1, "values": {"db_cpu_pct": 71.5}}
    )
    assert status == 200 and payload["stored"] == 1
    assert store.run_metric_samples("rr")[0]["db_cpu_pct"] == 71.5
    bad = api.dispatch("POST", "api/runs/rr/metrics", body={"step": 1, "values": {"x": "no"}})
    assert bad[0] == 400
    store.close()


def test_metric_sources_run_per_step_and_failures_do_not_stop_the_run():
    from redline_core.load.analysis import StepResult

    saved = []
    calls = []

    import sys
    import types

    module = types.ModuleType("fake_metric_source")

    def good(start, end):
        calls.append((start, end))
        return {"db_cpu_pct": 55.0}

    def bad(start, end):
        raise RuntimeError("monitor down")

    module.good, module.bad = good, bad
    sys.modules["fake_metric_source"] = module
    steps_ = [StepResult(step=i, target_rps=5, started_at=i * 10.0, ended_at=i * 10.0 + 9,
                         duration_s=9) for i in (1, 2)]  # fmt: skip
    failed = rm.run_sources(
        ["fake_metric_source:good", "fake_metric_source:bad", "nope.missing:fn"],
        steps_,
        lambda step, values, ts: saved.append((step, values, ts)),
    )
    assert [s[0] for s in saved] == [1, 2] and saved[0][1] == {"db_cpu_pct": 55.0}
    assert calls == [(10.0, 19.0), (20.0, 29.0)]
    assert sorted(failed) == ["fake_metric_source:bad", "nope.missing:fn"]
    del sys.modules["fake_metric_source"]


def test_a_run_summary_carries_the_resources_and_the_limit(store, monkeypatch):
    import sys
    from types import SimpleNamespace

    from redline_core.load import engine
    from redline_core.load.scenario import parse_scenario
    from redline_core.load.sinks import StoreSink
    from tests.load.conftest import _start  # the small local HTTP server of the load tests

    def live(start, end):
        assert start < end <= time.time()
        return {"db_active_sessions": 7}

    monkeypatch.setitem(sys.modules, "test_live_metrics", SimpleNamespace(read=live))
    server, _, url = _start(threaded=True)
    try:
        sc = parse_scenario(
            {
                "name": "m",
                "base_url": url,
                "requests": [{"path": "/a"}],
                "metric_sources": [
                    {"callable": "test_live_metrics:read", "mode": "live", "interval_s": 0.25},
                ],
            }
        )
        sink = StoreSink(store)
        for step, checked, wait in ((1, 1, 0.0), (2, 5, 35.0)):
            store.save_run_metrics(
                "fixed-id",
                step,
                {"pool_capacity": 5, "pool_checked_out": checked, "pool_wait_ms": wait},
            )
        result = engine.run(
            sc,
            profile={"stages": [{"rps": 5, "duration_s": 2}, {"rps": 10, "duration_s": 2}]},
            sink=sink,
            workers=1,
            run_id="fixed-id",
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.summary["limiting_resource"]["resource"] == "pool"
    assert [s["step"] for s in result.summary["resources"]] == [1, 2]
    assert all(s["metrics"]["db_active_sessions"]["avg"] == 7 for s in result.summary["resources"])


# ---------------------------------------------------------------- busy server workers
def worker(step, ts, pid, **values):
    return {"step": step, "ts": ts, "pid": pid, **values}


def busy_seconds(step, seconds, pids, busy, *, cpu=20.0, capacity=2):
    """One sample per process per second for ``seconds`` seconds, each holding ``busy``."""
    return [
        worker(
            step,
            1000.0 + second + pid * 0.001,
            pid,
            cpu_pct=cpu,
            inflight=busy,
            inflight_max=busy,
            server_concurrency=capacity,
        )
        for second in range(seconds)
        for pid in pids
    ]


def test_request_counter_counts_requests_in_progress():
    base = rm._take_inflight()[0]
    rm.request_started()
    rm.request_started()
    assert rm._take_inflight()[0] == base + 2
    rm.request_finished()
    rm.request_finished()
    assert rm._take_inflight()[0] == base


def test_the_sampler_records_in_flight_requests_and_capacity(store):
    store.save_run(Run(id="busy", name="x", status="running"))
    sampler = rm.RunMetricsSampler(store, interval=0.05)
    sampler.note("busy", "1", capacity=8)
    deadline = time.time() + 5
    while time.time() < deadline and not store.run_metric_samples("busy"):
        time.sleep(0.05)
    got = store.run_metric_samples("busy")
    assert got and got[0]["server_concurrency"] == 8
    assert "inflight_max" in got[0] and "inflight" in got[0]


def test_all_workers_busy_is_the_limit():
    rows = busy_seconds(1, 4, [1, 2], 0, cpu=10.0)
    rows += busy_seconds(2, 4, [1, 2], 1, cpu=12.0)  # one busy per process: 2 of 2 in total
    rows += busy_seconds(3, 4, [1, 2], 1, cpu=14.0)
    verdict = rm.limiting_resource(rm.aggregate(rows), 3)
    assert verdict["resource"] == "workers" and verdict["step"] == 3
    assert "server workers saturated" in verdict["detail"]
    assert "at capacity for 4 of 4 seconds" in verdict["detail"]


def test_workers_are_summed_across_processes_per_second():
    # one busy request in each of two processes is two busy workers on the server
    per_step = rm.aggregate(busy_seconds(1, 3, [1, 2], 1, cpu=10.0, capacity=2))
    assert rm.limiting_resource(per_step, 1)["resource"] == "workers"
    # the same single busy request, in one process only: below capacity
    solo = rm.aggregate(busy_seconds(1, 3, [1], 1, cpu=10.0, capacity=2))
    assert rm.limiting_resource(solo, 1)["resource"] == "unknown"


def test_workers_need_most_seconds_of_the_step_not_one_spike():
    rows = busy_seconds(1, 4, [1], 0, cpu=10.0)
    rows.append(worker(1, 1000.0, 1, cpu_pct=10.0, inflight_max=2, server_concurrency=2))
    assert rm.limiting_resource(rm.aggregate(rows), 1)["resource"] == "unknown"


def test_cpu_still_names_cpu_when_workers_are_not_saturated():
    rows = busy_seconds(1, 4, [1], 0, cpu=20.0) + busy_seconds(2, 4, [1], 1, cpu=96.0)
    assert rm.limiting_resource(rm.aggregate(rows), 2)["resource"] == "cpu"


def test_unknown_lists_what_was_not_measured():
    rows = busy_seconds(1, 3, [1], 0, cpu=10.0, capacity=None)
    verdict = rm.limiting_resource(rm.aggregate(rows), 1)
    assert verdict["resource"] == "unknown"
    assert verdict["not_measured"] == ["workers", "queue", "database"]
    measured = rm.limiting_resource(rm.aggregate(busy_seconds(1, 3, [1], 0)), 1)
    assert measured["not_measured"] == ["queue", "database"]


def test_server_concurrency_must_be_a_positive_integer_or_none():
    from redline_core.conf import SettingsError, _validate

    _validate(Settings(server_concurrency=8))
    _validate(Settings(server_concurrency=None))
    for bad in (0, -1, "8", 2.5, True):
        with pytest.raises(SettingsError):
            _validate(Settings(server_concurrency=bad))


def test_resources_merge_across_sinks():
    from redline_core.load.sinks import MultiSink

    class Reports:
        def __init__(self, steps):
            self.steps = steps

        def resource_report(self, run_id, knee_step):
            return {"steps": self.steps, "limiting_resource": None}

    def one_step(avg, peak):
        return [{"step": 1, "metrics": {"cpu_pct": {"avg": avg, "max": peak}}}]

    merged = MultiSink([Reports(one_step(60.0, 70.0)), Reports(one_step(90.0, 99.0))])
    report = merged.resource_report("g", 1)
    # the mean of the applications' averages, and the highest peak of any of them
    assert report["steps"][0]["metrics"]["cpu_pct"] == {"avg": 75.0, "max": 99.0}


def test_merged_worker_verdict_uses_inflight_and_capacity_from_the_same_app():
    from redline_core.load.merge import merge_resource_steps

    idle = rm.aggregate([sample(1, inflight_max=1, server_concurrency=8)])
    busy = rm.aggregate([sample(1, inflight_max=2, server_concurrency=2)])
    for applications in ([idle, busy], [busy, idle]):
        merged = merge_resource_steps(applications)
        verdict = rm.limiting_resource(merged, 1)
        assert verdict["resource"] == "workers"
        assert "2 of 2 busy" in verdict["detail"]


def test_summary_reports_kept_dropped_and_recorder_cost():
    samples = [
        sample(1, rec_seen=50, rec_kept=50, rec_dropped=0, rec_ms=25.0),
        sample(1, rec_seen=50, rec_kept=10, rec_dropped=2, rec_ms=25.0),
        sample(2, rec_seen=0, rec_kept=0, rec_dropped=0, rec_ms=0.0, cpu_pct=10.0),
    ]
    one, two = rm.aggregate(samples)
    assert one["recording"] == {
        "seen": 100,
        "kept": 60,
        "dropped": 2,
        "ms_per_request": pytest.approx(0.5),
        "ratio": pytest.approx(100 / 60),
    }
    assert two["recording"]["kept"] == 0 and two["recording"]["ratio"] is None
    assert "rec_seen" not in one["metrics"] and "cpu_pct" in two["metrics"]


@pytest.mark.parametrize(
    ("baseline", "current", "resource"),
    [
        ({"queue_ms_avg": 10}, {"queue_ms_avg": 50}, "queue"),
        ({"queue_ms_avg": 11}, {"queue_ms_avg": 50}, "unknown"),
        ({"queue_ms_avg": 1}, {"queue_ms_avg": 49}, "unknown"),
        ({}, {"queue_ms_avg": 80}, "unknown"),
        ({"db_wait_ms": 10}, {"db_wait_ms": 50}, "database"),
        ({}, {"db_active_sessions": 3}, "unknown"),
    ],
)
def test_external_resource_metrics_need_evidence(baseline, current, resource):
    steps = rm.aggregate([sample(1, **baseline), sample(2, **current)])
    verdict = rm.limiting_resource(steps, 2)
    assert verdict["resource"] == resource
    if resource == "unknown":
        assert ("queue" in verdict["not_measured"]) == ("queue_ms_avg" not in baseline)
        assert "database" in verdict["not_measured"]


def test_metric_source_timeout_does_not_wait_for_callback(monkeypatch):
    import sys
    from threading import Event
    from types import SimpleNamespace

    release = Event()
    returned = Event()

    def slow(start, end):
        release.wait(1)
        returned.set()
        return {"late": 1}

    def following(start, end):
        return {"ran_before_slow_returned": int(not returned.is_set())}

    monkeypatch.setitem(sys.modules, "test_sources", SimpleNamespace(slow=slow, next=following))
    saved = []
    try:
        failed = rm.run_sources(
            ["test_sources:slow", "test_sources:next"],
            [SimpleNamespace(step=1, started_at=1, ended_at=2)],
            lambda step, values, ts: saved.append(values),
            timeout_s=0.05,
        )
        assert failed == ["test_sources:slow"]
        assert saved == [{"ran_before_slow_returned": 1}]
    finally:
        release.set()


@pytest.mark.parametrize(
    ("blocked", "expected"), [([0, 1, 0, 1], "database"), ([0, 1, 0], "unknown")]
)
def test_database_blocking_requires_half_the_sampled_seconds(blocked, expected):
    rows = [
        worker(1, 1000.0 + second, 1, db_blocked_sessions=count)
        for second, count in enumerate(blocked)
    ]
    verdict = rm.limiting_resource(rm.aggregate(rows), 1)
    assert verdict["resource"] == expected
    if expected == "unknown":
        assert "database" not in verdict["not_measured"]


def test_proxy_queue_samples_only_registered_runs_and_tracks_average_and_peak(store):
    store.save_run(Run(id="queue", name="x", status="running"))
    sampler = rm.RunMetricsSampler(store, interval=0.05)
    sampler.note("queue", "1", queue_ms=10)
    sampler.note("queue", "1", queue_ms=30)
    sampler.note("unknown", "1", queue_ms=500)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not store.run_metric_samples("queue"):
        time.sleep(0.01)
    first = store.run_metric_samples("queue")[0]
    assert (first["queue_ms_avg"], first["queue_ms_max"]) == (20, 30)
    assert not store.run_metric_samples("unknown")


@pytest.mark.parametrize(("stamp", "offset"), [("t=1700000000.025", 75), ("t=1700000000025", 75)])
def test_recorded_run_uses_proxy_request_timestamp(store, monkeypatch, stamp, offset):
    from types import SimpleNamespace

    store.save_run(Run(id="known", name="x", status="running"))
    calls = []
    sampler = SimpleNamespace(note=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(rm, "sampler_for", lambda _: sampler)
    recorder = Recorder(Settings(access="local"), store=store)
    for run_id in ("unknown", "known"):
        builder = recorder.start_trace(
            method="GET",
            path="/",
            headers={"X-Redline-Run": f"{run_id};step=1", "X-Request-Start": stamp},
        )
        builder.started_at = 1700000000.1
        recorder.finish_trace(builder, status=200)
    assert len(calls) == 1
    assert calls[0][0] == ("known", "1")
    assert calls[0][1]["queue_ms"] == pytest.approx(offset, abs=0.001)


def test_generator_timestamp_requires_calibration_and_proxy_takes_precedence(store, monkeypatch):
    store.save_run(Run(id="plain", name="x", status="running"))
    store.save_run(Run(id="calibrated", name="x", status="running", config={"clock_offset_ms": 25}))
    sampler = rm.RunMetricsSampler(store)
    samples = []
    monkeypatch.setattr(sampler, "note", lambda *args, **kwargs: samples.append(kwargs["queue_ms"]))
    monkeypatch.setattr(rm, "sampler_for", lambda _: sampler)
    recorder = Recorder(Settings(access="local"), store=store)
    for run_id, proxy in (
        ("plain", None),
        ("calibrated", None),
        ("calibrated", "t=1700000000.090"),
    ):
        headers = {"X-Redline-Run": f"{run_id};step=1;sent=1700000000025"}
        if proxy:
            headers["X-Request-Start"] = proxy
        builder = recorder.start_trace(method="GET", path="/", headers=headers)
        builder.started_at = 1700000000.1
        recorder.finish_trace(builder, status=200)
    assert samples[0] is None
    assert samples[1:] == pytest.approx([50, 10], abs=0.001)


def test_worker_saturation_is_detected_through_a_real_load_run(store):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from redline_core.load import run
    from redline_core.load.sinks import StoreSink

    recorder = Recorder(Settings(access="local", server_concurrency=2), store=store)

    class CalibratedStoreSink(StoreSink):
        def start(self, meta):
            # The generator and application use the same machine clock in this test.
            super().start(replace(meta, config={**meta.config, "clock_offset_ms": 0}))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            builder = recorder.start_trace(method="GET", path=self.path, headers=dict(self.headers))
            time.sleep(0.2)
            recorder.finish_trace(builder, status=200)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    class TwoWorkerServer(ThreadingHTTPServer):
        def process_request(self, request, client_address):
            pool.submit(self.process_request_thread, request, client_address)

    with (
        ThreadPoolExecutor(max_workers=2) as pool,
        TwoWorkerServer(("127.0.0.1", 0), Handler) as server,
    ):
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = run(
                {
                    "name": "two workers",
                    "base_url": f"http://127.0.0.1:{server.server_port}",
                    "requests": [{"path": "/"}],
                    "profile": {
                        "stages": [{"rps": 5, "duration_s": 2}, {"rps": 15, "duration_s": 4}]
                    },
                },
                sink=CalibratedStoreSink(store),
                workers=1,
            )
        finally:
            server.shutdown()
            thread.join()

    assert result.status == "done"
    verdict = rm.limiting_resource(result.summary["resources"], 2)
    assert verdict["resource"] == "workers"
    first, saturated = result.summary["resources"]
    assert saturated["metrics"]["queue_ms_avg"]["avg"] >= 50
    assert saturated["metrics"]["queue_ms_avg"]["avg"] > first["metrics"]["queue_ms_avg"]["avg"]


def test_run_recording_summary_combines_multiple_applications():
    from redline_core.load.engine import _attach_recording
    from redline_core.load.merge import merge_resource_steps

    first = sample(1, rec_seen=2, rec_kept=1, rec_dropped=0, rec_ms=1)
    second = sample(1, rec_seen=8, rec_kept=4, rec_dropped=1, rec_ms=19)
    summary = {"resources": merge_resource_steps([rm.aggregate([first]), rm.aggregate([second])])}
    _attach_recording(summary, "sampled")
    assert summary["recording"] == {
        "mode": "sampled",
        "measured_steps": 1,
        "seen": 10,
        "kept": 5,
        "dropped": 1,
        "ms_per_request": 2,
        "ratio": 2,
    }
    no_store = {}
    _attach_recording(no_store, "off")
    assert no_store["recording"]["measured_steps"] == 0
    assert no_store["recording"]["seen"] is None


def test_recorder_metrics_stay_with_the_run_and_step(store):
    for run_id in ("first", "second"):
        store.save_run(Run(id=run_id, name="x", status="running"))
    sampler = rm.RunMetricsSampler(store, interval=0.05)
    sampler.note("first", "1")
    sampler.note_recording("first", "1", kept=True, ms=1)
    sampler.note("first", "2")
    sampler.note_recording("first", "2", kept=False, ms=2)
    sampler.note("second", "1")
    sampler.note_recording("second", "1", kept=True, ms=3)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        first = rm.aggregate(store.run_metric_samples("first"))
        second = rm.aggregate(store.run_metric_samples("second"))
        if sum("recording" in step for step in first + second) == 3:
            break
        time.sleep(0.01)
    assert [(s["recording"]["kept"], s["recording"]["ms_per_request"]) for s in first] == [
        (1, 1),
        (0, 2),
    ]
    assert second[0]["recording"]["seen"] == 1
    assert second[0]["recording"]["ms_per_request"] == 3


def test_queue_rejections_are_attributed_to_their_run_and_step(store, monkeypatch):
    from queue import Full

    class QueueWithOneFullStep:
        def put_nowait(self, trace):
            if trace.tags.get("step") == "2":
                raise Full

    for run_id in ("first", "second"):
        store.save_run(Run(id=run_id, name="x", status="running"))
    sampler = rm.RunMetricsSampler(store, interval=0.05)
    monkeypatch.setattr(rm, "sampler_for", lambda _: sampler)
    monkeypatch.setattr(store, "background", True)
    monkeypatch.setattr(store, "_ensure_writer", QueueWithOneFullStep)
    recorder = Recorder(Settings(sample_rate=0.0, run_sample_max_per_s=0), store)
    for run_id, step in (("first", 1), ("first", 2), ("second", 1)):
        with recorder.recording(
            method="GET", path="/", headers={"X-Redline-Run": f"{run_id};step={step}"}
        ):
            pass
    deadline = time.monotonic() + 3
    measured = {}
    while time.monotonic() < deadline:
        measured = {
            (run_id, step["step"]): step["recording"]
            for run_id in ("first", "second")
            for step in rm.aggregate(store.run_metric_samples(run_id))
            if "recording" in step
        }
        if len(measured) == 3:
            break
        time.sleep(0.01)
    assert {key: (v["kept"], v["dropped"]) for key, v in measured.items()} == {
        ("first", 1): (1, 0),
        ("first", 2): (0, 1),
        ("second", 1): (1, 0),
    }


def test_recording_block_counts_the_last_second_of_the_run(store, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from redline_core.load import run
    from redline_core.load.sinks import StoreSink
    from redline_core.storage.base import Filters

    settings = Settings(
        access="local", sample_rate=0.0, always_keep_slower_than_ms=1e9, run_sample_max_per_s=5
    )
    recorder = Recorder(settings, store=store)
    # the app writes its counters once per interval; the run ends before its first write
    monkeypatch.setattr(rm, "INTERVAL_S", 2.0)
    rm.sampler_for(store).interval = 2.0

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            builder = recorder.start_trace(method="GET", path=self.path, headers=dict(self.headers))
            recorder.finish_trace(builder, status=200)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = run(
                {
                    "name": "tail",
                    "base_url": f"http://127.0.0.1:{server.server_port}",
                    "requests": [{"path": "/"}],
                    "profile": {"stages": [{"rps": 40, "duration_s": 1}]},
                },
                sink=StoreSink(store),
                workers=1,
            )
        finally:
            server.shutdown()
            thread.join()

    recording = result.summary["recording"]
    stored = store.list(Filters(tag=("run_id", result.run_id)), limit=1000).items
    assert recording["seen"] == result.steps[0].sent == 40
    assert recording["kept"] == len([t for t in stored if t["tags"].get("step") == "1"])

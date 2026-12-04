"""A registered load run keeps its tagged requests even when sampling would drop them."""

from __future__ import annotations

import time

import pytest

from redline_core.conf import Settings
from redline_core.recorder import Recorder
from redline_core.runs import Run
from redline_core.sampling import Sampler
from redline_core.storage import SQLiteStore


@pytest.fixture
def store(tmp_path):
    s = SQLiteStore(str(tmp_path / "r.db"), background=False)
    yield s
    s.close()


def _call(rec, header, path="/orders"):
    with rec.recording(method="GET", path=path, headers=header):
        pass
    return rec.last_trace


def test_sampler_keeps_a_run_call_provisionally():
    s = Sampler(Settings(sample_rate=0.0, always_keep_slower_than_ms=1e9))
    assert s.keep(rolled=False, status=200, duration_ms=1.0) is None
    assert s.keep(rolled=False, status=200, duration_ms=1.0, run=True) == "run"
    assert s.keep(rolled=True, status=200, duration_ms=1.0, run=True) == "rate"


def test_low_sample_rate_still_keeps_traces_of_a_running_run(store):
    rec = Recorder(Settings(sample_rate=0.0, always_keep_slower_than_ms=1e9), store)
    store.save_run(Run(id="live", name="x", status="running", created_at=time.time()))
    plain = _call(rec, {})
    assert store.get(plain.id) is None  # sampled out
    tagged = _call(rec, {"X-Redline-Run": "live;step=1"})
    stored = store.get(tagged.id)
    assert stored is not None
    assert stored.tags["run_id"] == "live" and stored.tags["sampled_by"] == "run"


def test_a_made_up_run_id_forces_nothing_into_the_store(store):
    rec = Recorder(Settings(sample_rate=0.0, always_keep_slower_than_ms=1e9), store)
    forged = _call(rec, {"X-Redline-Run": "made-up;step=1"})
    # an id the store does not know is not even kept provisionally (no queue, no writer work)
    assert forged.tags.get("sampled_by") != "run"
    assert store.get(forged.id) is None


def test_a_finished_run_no_longer_keeps_traces(store):
    rec = Recorder(Settings(sample_rate=0.0, always_keep_slower_than_ms=1e9), store)
    store.save_run(Run(id="old", name="x", status="running", created_at=time.time()))
    store.finish_run("old", "done", {})
    store._conn.execute("UPDATE runs SET finished_at = ?", (time.time() - 120,))
    store._runs_cache = None
    late = _call(rec, {"X-Redline-Run": "old;step=1"})
    assert store.get(late.id) is None


def test_sampled_in_traces_of_unknown_runs_are_stored_without_the_run_tags(store):
    rec = Recorder(Settings(), store)
    t = _call(rec, {"X-Redline-Run": "nope;step=2"})
    stored = store.get(t.id)
    assert stored is not None and "run_id" not in stored.tags and "step" not in stored.tags


def test_a_made_up_run_id_attaches_no_run_tags_to_a_stored_trace(store):
    rec = Recorder(Settings(), store)
    header = "nope;step=2;rec=full;identity=admin;flow=checkout;page=p1;fstep=3;sent=1"
    t = _call(rec, {"X-Redline-Run": header})
    stored = store.get(t.id)
    assert stored is not None
    assert not {"rec", "identity", "flow", "page", "fstep"} & set(stored.tags)


# ---------------------------------------------------------------- cap, rate and modes
class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_cap_limits_kept_traces_per_second():
    clock = _Clock()
    s = Sampler(
        Settings(sample_rate=0.0, always_keep_slower_than_ms=1e9, run_sample_max_per_s=5),
        clock=clock,
    )
    first = [s.keep(rolled=False, status=200, duration_ms=1.0, run=True) for _ in range(20)]
    assert first.count("run") == 5
    clock.t += 1.0
    second = [s.keep(rolled=False, status=200, duration_ms=1.0, run=True) for _ in range(20)]
    assert second.count("run") == 5


def test_slow_and_failed_requests_bypass_the_cap():
    s = Sampler(Settings(run_sample_max_per_s=1, always_keep_slower_than_ms=100), clock=_Clock())
    assert s.keep(rolled=False, status=200, duration_ms=1.0, run=True) == "run"
    assert s.keep(rolled=False, status=200, duration_ms=1.0, run=True) is None
    assert s.keep(rolled=False, status=500, duration_ms=1.0, run=True) == "error"
    assert s.keep(rolled=False, status=200, duration_ms=500.0, run=True) == "slow"


def test_run_sample_rate_thins_tagged_requests():
    rolls = iter([0.1, 0.9])
    s = Sampler(Settings(run_sample_rate=0.5, run_sample_max_per_s=0), rng=lambda: next(rolls))
    assert s.keep(rolled=False, status=200, duration_ms=1.0, run=True) == "run"
    assert s.keep(rolled=False, status=200, duration_ms=1.0, run=True) is None


def test_probe_request_is_kept_past_the_cap():
    s = Sampler(Settings(run_sample_max_per_s=1), clock=_Clock())
    assert s.keep(rolled=False, status=200, duration_ms=1.0, run=True) == "run"
    assert s.keep(rolled=False, status=200, duration_ms=1.0, run=True, run_probe=True) == "run"


def test_rec_full_ignores_the_cap(store):
    rec = Recorder(
        Settings(run_sample_max_per_s=1, sample_rate=0.0, always_keep_slower_than_ms=1e9), store
    )
    store.save_run(Run(id="live", name="x", status="running", created_at=time.time()))
    kept = [_call(rec, {"X-Redline-Run": "live;step=1;rec=full"}) for _ in range(10)]
    assert all(store.get(t.id) is not None for t in kept)


def test_rec_off_skips_a_known_run_request(store):
    rec = Recorder(Settings(), store)
    store.save_run(Run(id="live", name="x", status="running", created_at=time.time()))
    _call(rec, {"X-Redline-Run": "live;step=1;rec=off"})
    assert store.count() == 0  # nothing captured, nothing stored


def test_rec_off_is_ignored_for_an_unknown_run(store):
    rec = Recorder(Settings(), store)
    t = _call(rec, {"X-Redline-Run": "nope;step=1;rec=off"})
    assert store.get(t.id) is not None  # an unknown run cannot switch capture off


def test_bottleneck_counts_are_scaled_to_the_offered_load(store):
    rec = Recorder(
        Settings(sample_rate=0.0, run_sample_max_per_s=0, always_keep_slower_than_ms=1e9),
        store,
    )
    store.save_run(Run(id="scale", name="x", status="running", created_at=time.time()))
    for _ in range(50):
        _call(rec, {"X-Redline-Run": "scale;step=1"}, path="/orders")
    # the app saw 200 requests of which 50 were kept: counts must come back near 200
    store.save_run_metrics("scale", 1, {"rec_seen": 200, "rec_kept": 50, "rec_dropped": 0}, pid=1)
    items = store.run_bottlenecks("scale").items
    route = next(i for i in items if i["kind"] == "route")
    count = route["per_step"][0]["count"]
    assert abs(count - 200) <= 20
    assert route["per_step"][0]["sampling_ratio"] == pytest.approx(4.0)

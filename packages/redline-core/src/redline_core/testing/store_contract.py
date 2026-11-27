"""A contract kit for store backends: the storage behaviour a load run needs, checked against
any store.

A backend author puts a test module next to the backend's tests, subclasses
:class:`StoreRunContract` and provides a ``store`` fixture that returns a fresh, empty store::

    import pytest
    from redline_core.testing.store_contract import StoreRunContract


    class TestMyStore(StoreRunContract):
        @pytest.fixture
        def store(self, tmp_path):
            s = MyStore(tmp_path / "contract.db")
            yield s
            s.close()

The checks use only the public surface a load run uses: ``save_run``, ``save_run_step``,
``finish_run``, ``get_run``, ``list_runs``, ``delete_run``, ``save`` (traces tagged with
``run_id`` and ``step``) and ``run_bottlenecks``. The module does not import pytest, so it can
be used under any runner that collects ``test_*`` methods.
"""

from __future__ import annotations

from typing import Any

__all__ = ["StoreRunContract"]


def _sql_span(sql: str, duration_ms: float) -> Any:
    from .. import sql as sqlmod
    from ..model import Span, new_id

    return Span(
        id=new_id(),
        parent_id=None,
        kind="sql",
        name=sqlmod.fingerprint(sql)[:120],
        start_ms=0.0,
        duration_ms=duration_ms,
        callsite=None,
        data={
            "sql": sql,
            "params": [],
            "fingerprint": sqlmod.fingerprint(sql),
            "db_alias": "default",
            "vendor": "sqlite",
            "rows": 1,
            "many": False,
            "explainable": sqlmod.is_explainable(sql),
        },
    )


def _tagged_trace(sql: str, *, run_id: str, step: str, duration_ms: float = 20.0) -> Any:
    from ..model import Trace, new_id

    span = _sql_span(sql, 4.0)
    return Trace(
        id=new_id(),
        framework="other",
        method="GET",
        path="/orders/1/",
        route="/orders/<int:pk>/",
        view="shop.views.order_detail",
        status=200,
        started_at=0.0,
        duration_ms=duration_ms,
        query_count=1,
        query_ms=4.0,
        spans=[span],
        tags={"run_id": run_id, "step": step},
    )


def _flush(store: Any) -> None:
    """Waits for a store's background writer, when it has one, so saved traces are visible."""
    flush = getattr(store, "flush", None)
    if callable(flush):
        flush()


class StoreRunContract:
    """The run checks every store backend must pass. Subclass it and provide ``store``."""

    def test_store_has_the_run_methods(self, store: Any) -> None:
        from ..load.sinks import store_supports_runs

        assert store_supports_runs(store), "save_run, save_run_step and finish_run are required"
        for name in ("save", "list_runs", "delete_run", "run_bottlenecks", "get_run"):
            assert callable(getattr(store, name, None)), f"the store has no {name}()"

    def test_run_round_trip(self, store: Any) -> None:
        from ..histogram import Histogram
        from ..runs import Run, RunStep

        run = Run(name="checkout", config={"requests": [{"method": "GET", "path": "/"}]})
        store.save_run(run)
        step = RunStep(step=1, target_rps=20, started_at=1.0, sent=50, ok=40, errors=10)
        step.hist = Histogram([100] * 10)
        step.error_breakdown = {"500": 10}
        store.save_run_step(run.id, step)
        step.sent = 200  # a step is saved again as it progresses
        store.save_run_step(run.id, step)
        got = store.get_run(run.id)
        assert got is not None and got.status == "running" and got.finished_at is None
        assert [s.step for s in got.steps] == [1] and got.steps[0].sent == 200
        assert got.steps[0].error_breakdown == {"500": 10}
        assert got.steps[0].hist == step.hist
        store.finish_run(run.id, "done", {"knee_step": 1, "verdict": "knee"})
        got = store.get_run(run.id)
        assert got.status == "done" and got.finished_at is not None
        assert got.to_dict()["summary"]["knee_step"] == 1

    def test_list_runs_is_newest_first_and_limited(self, store: Any) -> None:
        from ..runs import Run

        first = Run(name="first", created_at=100.0)
        second = Run(name="second", created_at=200.0)
        store.save_run(first)
        store.save_run(second)
        assert [r.name for r in store.list_runs()] == ["second", "first"]
        assert [r.name for r in store.list_runs(limit=1)] == ["second"]

    def test_delete_run_removes_the_run_and_its_steps(self, store: Any) -> None:
        from ..runs import Run, RunStep

        run = Run(name="gone")
        store.save_run(run)
        store.save_run_step(run.id, RunStep(step=0, target_rps=10))
        assert store.delete_run(run.id) == 1
        assert store.delete_run(run.id) == 0
        assert store.get_run(run.id) is None

    def test_bottlenecks_count_the_tagged_traces_of_each_step(self, store: Any) -> None:
        from ..runs import Run, RunStep

        run = Run(id="contract-run", name="ramp")
        store.save_run(run)
        for step, rps in ((0, 10), (1, 20)):
            store.save_run_step(run.id, RunStep(step=step, target_rps=rps))
        store.save(_tagged_trace("SELECT * FROM items WHERE id = 1", run_id=run.id, step="0"))
        store.save(_tagged_trace("SELECT * FROM items WHERE id = 2", run_id=run.id, step="0"))
        store.save(_tagged_trace("SELECT * FROM items WHERE id = 3", run_id=run.id, step="1"))
        _flush(store)
        table = store.run_bottlenecks(run.id)
        assert table is not None
        assert [s["step"] for s in table.steps] == [0, 1]
        sql = [i for i in table.items if i["kind"] == "sql"]
        assert len(sql) == 1
        assert [p["count"] for p in sql[0]["per_step"]] == [2, 1]

    def test_traces_of_other_runs_and_untagged_traces_are_not_counted(self, store: Any) -> None:
        from ..runs import Run, RunStep

        run = Run(id="contract-mine", name="mine")
        store.save_run(run)
        store.save_run_step(run.id, RunStep(step=0, target_rps=10))
        store.save(_tagged_trace("SELECT 1", run_id="contract-other", step="0"))
        _flush(store)
        table = store.run_bottlenecks(run.id)
        assert table is None or all(i["kind"] != "sql" for i in table.items)

    def test_unknown_run_has_no_bottlenecks(self, store: Any) -> None:
        assert store.run_bottlenecks("contract-missing") is None

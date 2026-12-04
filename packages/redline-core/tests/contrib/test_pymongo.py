"""pymongo: aggregation, command cursors and database commands, against the real library.

No server is contacted: the transport seam (the client's retryable read and a cursor's
getMore) is replaced, so the library's own code builds the cursors and the spans.
"""

from __future__ import annotations

import pytest

pymongo = pytest.importorskip("pymongo")

from pymongo import MongoClient  # noqa: E402
from pymongo.command_cursor import CommandCursor  # noqa: E402

from redline_core.contrib.pymongo import instrument_pymongo, uninstrument_pymongo  # noqa: E402


@pytest.fixture
def pm():
    yield
    uninstrument_pymongo()


def _client(monkeypatch, first_batch, more_batches):
    """A client whose aggregate returns ``first_batch``; getMore yields ``more_batches``.

    The fakes are installed first, then the integration wraps them, as it wraps the library.
    """
    client = MongoClient(connect=False)
    batches = list(more_batches)

    def fake_read(*args, **kwargs):
        return CommandCursor(
            client["shop"]["orders"],
            {"id": 7, "ns": "shop.orders", "firstBatch": list(first_batch)},
            None,
        )

    def fake_get_more(self, operation):
        if batches:
            self._data.extend(batches.pop(0))
        self._id = 0 if not batches else self._id

    monkeypatch.setattr(client, "_retryable_read", fake_read)
    monkeypatch.setattr(CommandCursor, "_send_message", fake_get_more)
    assert instrument_pymongo() is True
    return client


def test_aggregate_yields_a_span_and_each_further_batch_another(tracer, monkeypatch, pm):
    client = _client(monkeypatch, [{"n": 1}], [[{"n": 2}]])
    b = tracer.start()
    docs = list(client["shop"]["orders"].aggregate([{"$match": {"status": "open"}}]))
    spans = [s for s in tracer.finish(b) if s.kind == "custom"]
    assert docs == [{"n": 1}, {"n": 2}]
    assert [s.data["op"] for s in spans] == ["aggregate", "aggregate"]
    assert {s.data["target"] for s in spans} == {"shop.orders"}
    assert {s.data["client"] for s in spans} == {"mongodb"}


def test_aggregate_pipeline_contents_are_never_captured(tracer, monkeypatch, pm):
    client = _client(monkeypatch, [{"n": 1}], [])
    b = tracer.start()
    list(client["shop"]["orders"].aggregate([{"$match": {"email": "a@example.test"}}]))
    spans = [s for s in tracer.finish(b) if s.kind == "custom"]
    assert spans and "example.test" not in repr([s.data for s in spans])
    assert "example.test" not in repr([s.name for s in spans])


def test_database_command_is_named_by_its_first_key_only(tracer, monkeypatch, pm):
    client = MongoClient(connect=False)
    monkeypatch.setattr(client, "_retryable_read", lambda *a, **k: {"ok": 1.0})
    assert instrument_pymongo() is True
    b = tracer.start()
    client["shop"].command({"dbStats": 1, "secret": "hunter2"})
    spans = [s for s in tracer.finish(b) if s.kind == "custom"]
    (span,) = spans
    assert span.data["op"] == "dbStats"
    assert span.data["target"] == "shop"
    assert "hunter2" not in repr(span.data) and "hunter2" not in span.name


def test_uninstrument_restores_the_library(monkeypatch):
    from pymongo.database import Database

    before = Database.command
    assert instrument_pymongo() is True
    try:
        assert Database.command is not before
    finally:
        uninstrument_pymongo()
    assert Database.command is before


@pytest.mark.parametrize("on", ["collection", "database"])
def test_change_stream_open_and_batches_are_named_watch(tracer, monkeypatch, pm, on):
    client = _client(monkeypatch, [], [[{"_id": {"_data": "01"}, "operationType": "insert"}]])
    owner = client["shop"]["orders"] if on == "collection" else client["shop"]
    b = tracer.start()
    with owner.watch([{"$match": {"email": "a@example.test"}}]) as stream:
        stream.try_next()
    spans = [s for s in tracer.finish(b) if s.kind == "custom"]
    assert [s.data["op"] for s in spans] == ["watch", "watch"]
    assert spans[0].data["target"] == ("shop.orders" if on == "collection" else "shop")
    assert "example.test" not in repr([(s.name, s.data) for s in spans])

"""motor, the asyncio driver for MongoDB: ``instrument_motor`` records its collection calls.

The fake-library tests install a stand-in ``motor.motor_asyncio`` module and run everywhere.
The real-library test is skipped when motor is not installed (it is not in the CI job).
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from redline_core.contrib.pymongo import instrument_motor, uninstrument_motor


@pytest.fixture
def fake_motor(monkeypatch):
    """A stand-in motor: ``find_one`` is a coroutine, ``insert_one`` returns a future and
    ``aggregate`` returns a cursor without a round trip."""

    class AsyncIOMotorCollection:
        full_name = "shop.orders"

        async def find_one(self, filter=None):
            await asyncio.sleep(0.02)
            return {"_id": 1}

        def insert_one(self, document):
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            loop.call_later(0.02, future.set_result, None)
            return future

        def aggregate(self, pipeline):
            return object()

    package = types.ModuleType("motor")
    submodule = types.ModuleType("motor.motor_asyncio")
    submodule.AsyncIOMotorCollection = AsyncIOMotorCollection
    package.motor_asyncio = submodule
    monkeypatch.setitem(sys.modules, "motor", package)
    monkeypatch.setitem(sys.modules, "motor.motor_asyncio", submodule)
    yield AsyncIOMotorCollection
    uninstrument_motor()


def test_collection_calls_are_spans_named_by_operation(tracer, fake_motor):
    assert instrument_motor() is True
    collection = fake_motor()

    async def main():
        await collection.find_one({"email": "a@example.test"})
        await collection.insert_one({"n": 1})
        collection.aggregate([{"$match": {}}])  # a cursor: no round trip, no span

    builder = tracer.start()
    asyncio.run(main())
    spans = [s for s in tracer.finish(builder) if s.kind == "custom"]
    assert [s.data["op"] for s in spans] == ["find_one", "insert_one"]
    assert {s.data["client"] for s in spans} == {"mongodb"}
    assert {s.data["target"] for s in spans} == {"shop.orders"}
    # the future's wait is part of the call: the span lasts until the result arrives
    assert spans[1].duration_ms >= 15
    assert "example.test" not in repr([s.data for s in spans])


def test_uninstrument_restores_the_driver(fake_motor):
    before = fake_motor.find_one
    assert instrument_motor() is True
    assert fake_motor.find_one is not before
    uninstrument_motor()
    assert fake_motor.find_one is before


def test_without_motor_instrument_motor_is_a_no_op(monkeypatch):
    monkeypatch.setitem(sys.modules, "motor", None)  # importing it fails
    monkeypatch.setitem(sys.modules, "motor.motor_asyncio", None)
    assert instrument_motor() is False


def test_real_motor_collection_is_wrapped_and_restored():
    pytest.importorskip("motor")
    from motor.motor_asyncio import AsyncIOMotorCollection

    before = AsyncIOMotorCollection.find_one
    assert instrument_motor() is True
    try:
        assert hasattr(AsyncIOMotorCollection.find_one, "__wrapped__")
    finally:
        uninstrument_motor()
    assert AsyncIOMotorCollection.find_one is before


@pytest.mark.parametrize("operation", ["find", "aggregate"])
async def test_real_motor_records_cursor_batches(tracer, operation):
    pytest.importorskip("motor")
    mockupdb = pytest.importorskip("mockupdb")
    from motor.motor_asyncio import AsyncIOMotorClient

    server = mockupdb.MockupDB(auto_ismaster=True, max_wire_version=17)
    server.run()
    server.autoresponds(
        mockupdb.OpMsg(operation, "orders"),
        cursor={"id": 42, "ns": "shop.orders", "firstBatch": [{"id": 1}]},
    )
    server.autoresponds(
        mockupdb.OpMsg("getMore", 42),
        cursor={"id": 0, "ns": "shop.orders", "nextBatch": [{"id": 2}]},
    )
    assert instrument_motor()
    client = AsyncIOMotorClient(server.uri, serverSelectionTimeoutMS=2000, socketTimeoutMS=2000)
    try:
        builder = tracer.start()
        collection = client.shop.orders
        cursor = collection.find() if operation == "find" else collection.aggregate([])
        result = cursor.to_list(None)
        assert isinstance(result, asyncio.Future)
        assert await result == [{"id": 1}, {"id": 2}]
        spans = tracer.finish(builder)
    finally:
        client.close()
        uninstrument_motor()
        server.stop()

    assert [(s.data["op"], s.data["target"]) for s in spans] == [(operation, "shop.orders")] * 2


def test_database_command_is_a_span_named_by_its_first_key(tracer, fake_motor, monkeypatch):
    class AsyncIOMotorDatabase:
        name = "shop"

        async def command(self, command, **kwargs):
            await asyncio.sleep(0.01)
            return {"ok": 1.0}

    monkeypatch.setattr(
        sys.modules["motor.motor_asyncio"],
        "AsyncIOMotorDatabase",
        AsyncIOMotorDatabase,
        raising=False,
    )
    assert instrument_motor() is True
    builder = tracer.start()
    asyncio.run(AsyncIOMotorDatabase().command({"dbStats": 1, "secret": "hunter2"}))
    (span,) = [s for s in tracer.finish(builder) if s.kind == "custom"]
    assert (span.data["op"], span.data["target"]) == ("dbStats", "shop")
    assert "hunter2" not in repr(span.data) and "hunter2" not in span.name

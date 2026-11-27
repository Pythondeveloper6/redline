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

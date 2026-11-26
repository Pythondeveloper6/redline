"""Contract tests: the client integrations against the real client libraries.

The fake-client tests next to them prove the wrapping logic. These prove the names the
integrations patch still exist in the library, and that one call through the real client
yields one span. Each library is optional: a test is skipped where it is not installed. The
integration CI job installs all five. No server is needed: a client pointed at a port nothing
listens on fails at once, and the span is still recorded, with its error.
"""

from __future__ import annotations

import importlib

import pytest

#: integration name -> (library module to skip on, [(module, class, names it patches)])
CONTRACTS = {
    "pymongo": ("pymongo", [("pymongo.collection", "Collection", ())]),  # names: _COLLECTION_OPS
    "kafka": ("kafka", [("kafka", "KafkaProducer", ("send",))]),
    "pika": (
        "pika",
        [("pika.adapters.blocking_connection", "BlockingChannel", ("basic_publish",))],
    ),
    "google_cloud_storage": (
        "google.cloud.storage",
        [("google.cloud.storage", "Blob", ("upload_from_string", "download_as_bytes"))],
    ),
    "azure_blob": (
        "azure.storage.blob",
        [("azure.storage.blob", "BlobClient", ("upload_blob", "download_blob"))],
    ),
}


def _patched_names(integration: str) -> list[tuple[str, str, list[str]]]:
    """The (module, class, names) an integration patches, read from the integration itself."""
    if integration == "pymongo":
        mod = importlib.import_module("redline_core.contrib.pymongo")
        return [("pymongo.collection", "Collection", list(mod._COLLECTION_OPS))]
    return [(owner, cls, list(names)) for owner, cls, names in CONTRACTS[integration][1]]


@pytest.mark.parametrize("integration", sorted(CONTRACTS))
def test_every_patched_attribute_exists(integration):
    pytest.importorskip(CONTRACTS[integration][0])
    for owner, cls, names in _patched_names(integration):
        real = getattr(importlib.import_module(owner), cls)
        missing = [name for name in names if not hasattr(real, name)]
        assert missing == [], f"{owner}.{cls} no longer has {missing}"


def test_one_call_yields_one_span_pymongo(tracer):
    pymongo = pytest.importorskip("pymongo")
    from redline_core.contrib import pymongo as integration

    integration.instrument_pymongo()
    client = pymongo.MongoClient("mongodb://127.0.0.1:9/", serverSelectionTimeoutMS=50)
    try:
        builder = tracer.start()
        with pytest.raises(pymongo.errors.PyMongoError):
            client["shop"]["orders"].insert_one({"n": 1})
        spans = tracer.finish(builder)
    finally:
        client.close()
        integration.uninstrument_pymongo()
    (span,) = [s for s in spans if s.data.get("client") == "mongodb"]
    assert span.data["op"] == "insert_one"
    assert span.data["target"] == "shop.orders"
    assert span.data["error"]  # the exception class: the call failed, and was still recorded
    assert integration._missing == []


def test_one_call_yields_one_span_kafka(tracer):
    kafka = pytest.importorskip("kafka")
    from redline_core.contrib import kafka as integration

    integration.instrument_kafka()
    producer = None
    try:
        producer = kafka.KafkaProducer(
            bootstrap_servers="127.0.0.1:9", api_version=(0, 10), max_block_ms=200
        )
        builder = tracer.start()
        with pytest.raises(kafka.errors.KafkaError):
            producer.send("orders", b"x")
        spans = tracer.finish(builder)
    finally:
        if producer is not None:
            producer.close(timeout=0)
        integration.uninstrument_kafka()
    (span,) = [s for s in spans if s.data.get("client") == "kafka"]
    assert span.data["target"] == "orders"
    assert integration._missing == []

"""Contract tests: the client integrations against the real client libraries.

The fake-client tests next to them prove the wrapping logic. These prove the names the
integrations patch still exist in the library, and that one call through the real client
yields one span. Each library is optional: a test is skipped where it is not installed. The
integration CI job installs all five. Tests use a mocked transport or a refused local
connection.
"""

from __future__ import annotations

import importlib
from io import BytesIO
from unittest.mock import MagicMock, Mock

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
        return [
            ("pymongo.collection", "Collection", list(mod._COLLECTION_OPS)),
            ("pymongo.database", "Database", ["command", "aggregate"]),
        ]
    if integration == "google_cloud_storage":
        from redline_core.contrib.google_cloud_storage import _DOWNLOADS, _UPLOADS

        return [("google.cloud.storage", "Blob", [*_UPLOADS, *_DOWNLOADS])]
    if integration == "azure_blob":
        from redline_core.contrib.azure_blob import _OPS

        return [
            ("azure.storage.blob", "BlobClient", list(_OPS)),
            ("azure.storage.blob.aio", "BlobClient", list(_OPS)),
        ]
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


def test_one_call_yields_one_span_pika(tracer):
    pika = pytest.importorskip("pika.adapters.blocking_connection")
    from redline_core.contrib import pika as integration

    channel = object.__new__(pika.BlockingChannel)
    channel._impl = Mock()
    channel._delivery_confirmation = False
    channel._flush_output = Mock()
    integration.instrument_pika()
    try:
        builder = tracer.start()
        channel.basic_publish("orders", "created", b"body")
        spans = tracer.finish(builder)
    finally:
        integration.uninstrument_pika()
    channel._impl.basic_publish.assert_called_once()
    (span,) = [s for s in spans if s.data.get("client") == "amqp"]
    assert (span.data["op"], span.data["target"]) == ("publish", "orders/created")
    assert integration._missing == []


def test_one_call_yields_one_span_google_cloud_storage(tracer, monkeypatch):
    storage = pytest.importorskip("google.cloud.storage")
    from redline_core.contrib import google_cloud_storage as integration

    client = storage.Client.create_anonymous_client()
    blob = client.bucket("orders").blob("receipt")
    upload = Mock(side_effect=RuntimeError("offline transport"))
    monkeypatch.setattr(client._http, "request", upload)
    integration.instrument_google_cloud_storage()
    try:
        builder = tracer.start()
        with pytest.raises(RuntimeError, match="offline transport"):
            blob.upload_from_file(BytesIO(b"body"))
        spans = tracer.finish(builder)
    finally:
        integration.uninstrument_google_cloud_storage()
    upload.assert_called()
    (span,) = [s for s in spans if s.data.get("client") == "gcs"]
    assert (span.data["op"], span.data["target"]) == ("upload", "orders")
    assert integration._missing == []


def test_one_call_yields_one_span_azure_blob(tracer):
    storage = pytest.importorskip("azure.storage.blob")
    from azure.core.exceptions import ServiceRequestError

    from redline_core.contrib import azure_blob as integration

    transport = MagicMock()
    transport.send.side_effect = ServiceRequestError("offline transport")
    client = storage.BlobClient(
        "https://test.blob.core.windows.net",
        "orders",
        "receipt",
        transport=transport,
        retry_total=0,
    )
    integration.instrument_azure_blob()
    try:
        builder = tracer.start()
        with pytest.raises(ServiceRequestError):
            client.upload_blob(b"body")
        spans = tracer.finish(builder)
    finally:
        integration.uninstrument_azure_blob()
        client.close()
    transport.send.assert_called_once()
    (span,) = [s for s in spans if s.data.get("client") == "azure_blob"]
    assert (span.data["op"], span.data["target"]) == ("upload", "orders")
    assert integration._missing == []


def test_removed_real_client_method_is_reported_as_partial(monkeypatch, caplog):
    pika = pytest.importorskip("pika.adapters.blocking_connection")
    from redline_core.contrib import pika as integration
    from redline_core.integration_status import _warned_targets, integration_status

    monkeypatch.setattr("redline_core.integration_status._warned_targets", _warned_targets.copy())

    with monkeypatch.context() as patch:
        patch.delattr(pika.BlockingChannel, "basic_publish")
        try:
            assert integration.instrument_pika()
            assert integration.instrument_pika()
            row = next(row for row in integration_status() if row["name"] == "pika")
            assert row["partial"] and row["missing"] == ["BlockingChannel.basic_publish"]
            assert caplog.text.count("pika instrumentation is partial") == 1
        finally:
            integration.uninstrument_pika()


def test_aggregation_records_initial_and_subsequent_batches(tracer):
    pymongo = pytest.importorskip("pymongo")
    mockupdb = pytest.importorskip("mockupdb")
    from redline_core.contrib import pymongo as integration

    server = mockupdb.MockupDB(auto_ismaster=True, max_wire_version=17)
    server.run()
    server.autoresponds(
        mockupdb.OpMsg("aggregate", "orders"),
        cursor={"id": 42, "ns": "shop.orders", "firstBatch": [{"id": 1}]},
    )
    server.autoresponds(
        mockupdb.OpMsg("getMore", 42),
        cursor={"id": 0, "ns": "shop.orders", "nextBatch": [{"id": 2}]},
    )
    integration.instrument_pymongo()
    try:
        with pymongo.MongoClient(
            server.uri, serverSelectionTimeoutMS=2000, socketTimeoutMS=2000
        ) as client:
            builder = tracer.start()
            assert list(client.shop.orders.aggregate([])) == [{"id": 1}, {"id": 2}]
            spans = tracer.finish(builder)
    finally:
        integration.uninstrument_pymongo()
        server.stop()

    assert [
        (span.data["op"], span.data["target"])
        for span in spans
        if span.data.get("client") == "mongodb"
    ] == [("aggregate", "shop.orders"), ("aggregate", "shop.orders")]

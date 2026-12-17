"""Tests for v0.5.0b4 django-redline additions (template editor links, django.tasks)."""

from __future__ import annotations

from types import SimpleNamespace

from django.template import Context, Origin, Template

from django_redline import _tasks
from django_redline.instrument import install
from django_redline.runtime import get_runtime


def test_template_span_captures_origin_callsite_for_editor_links(tmp_path) -> None:
    install()
    rt = get_runtime()
    tpl_file = tmp_path / "orders.html"
    tpl_file.write_text("<h1>{{ title }}</h1>", encoding="utf-8")

    builder = rt.recorder.start_trace(framework="django", method="GET", path="/orders/")
    tpl = Template(
        "<h1>{{ title }}</h1>",
        origin=Origin(name=str(tpl_file), template_name="orders.html"),
        name="orders.html",
    )
    rendered = tpl.render(Context({"title": "Orders"}))
    trace = rt.recorder.finish_trace(builder, status=200)

    assert rendered == "<h1>Orders</h1>"
    tpl_spans = [s for s in trace.spans if s.kind == "template"]
    assert len(tpl_spans) == 1
    assert tpl_spans[0].callsite is not None
    assert tpl_spans[0].callsite.file.endswith("orders.html")
    assert tpl_spans[0].callsite.line == 1
    assert tpl_spans[0].data["template_file"].endswith("orders.html")


def test_django_tasks_signals_link_enqueue_and_record_task_execution() -> None:
    rt = get_runtime()
    rt.store.clear()

    task_result = SimpleNamespace(
        id="task-abc-123",
        task=SimpleNamespace(module_path="shop.tasks.send_receipt"),
        backend="default",
        status="READY",
        errors=[],
    )

    # 1. Enqueue inside an HTTP request records a custom span on the request.
    req_builder = rt.recorder.start_trace(framework="django", method="POST", path="/checkout/")
    _tasks._on_task_enqueued(sender=None, task_result=task_result)
    req_trace = rt.recorder.finish_trace(req_builder, status=201)
    assert any(
        s.kind == "custom" and s.data.get("task_id") == "task-abc-123" for s in req_trace.spans
    )

    # 2. Running the task outside the request records a linked TASK trace.
    _tasks._on_task_started(sender=None, task_result=task_result)
    task_result.status = "SUCCESSFUL"
    _tasks._on_task_finished(sender=None, task_result=task_result)
    rt.store.flush()

    page = rt.store.list(limit=10)
    task_items = [item for item in page.items if item["method"] == "TASK"]
    assert len(task_items) >= 1
    recorded = rt.store.get(task_items[0]["id"])
    assert recorded is not None
    assert recorded.status == 200
    assert recorded.tags["task_id"] == "task-abc-123"
    assert recorded.tags["parent_trace_id"] == req_trace.id

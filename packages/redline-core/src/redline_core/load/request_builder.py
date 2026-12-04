"""Render a load request for the worker or the recording probe."""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Mapping
from typing import Any

from .flows import render_vars, render_vars_value
from .scenario import render_path
from .variation import render_data, render_value


def replace_header(headers: dict[str, str], name: str, value: str) -> None:
    """Override any spelling of an HTTP header."""
    folded = name.lower()
    for key in tuple(headers):
        if key != name and key.lower() == folded:
            del headers[key]
    headers[name] = value


def build_request(
    req: Mapping[str, Any],
    base_headers: Mapping[str, str],
    lookup: Callable[[str, str], str] | None,
    variables: Mapping[str, str] | None,
    rng: random.Random,
) -> tuple[str, str, dict[str, str], bytes | None]:
    headers = dict(base_headers)
    headers.update(
        {
            key: render_vars(render_data(value, lookup), variables)
            for key, value in req.get("headers", {}).items()
        }
    )
    content = None
    if req.get("has_json", "json" in req):
        body = render_vars_value(render_value(req["json"], lookup), variables)
        content = json.dumps(body).encode()
        headers.setdefault("Content-Type", "application/json")
    elif req.get("body") is not None:
        content = render_vars(render_data(req["body"], lookup), variables).encode()
    path = render_path(req["path"], rng, lookup, variables)
    return req["method"], path, headers, content

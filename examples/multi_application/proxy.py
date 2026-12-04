"""Send demo GET traffic to both FastAPI instances in round-robin order."""

from contextlib import asynccontextmanager
from itertools import cycle

import httpx
from fastapi import FastAPI, Request, Response


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with httpx.AsyncClient() as client:
        app.state.client = client
        app.state.instances = cycle(("http://127.0.0.1:8011", "http://127.0.0.1:8012"))
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/orders")
@app.get("/orders/{order_id}")
async def forward(request: Request) -> Response:
    origin = next(request.app.state.instances)
    run = request.headers.get("X-Redline-Run")
    response = await request.app.state.client.get(
        origin + request.url.path,
        params=request.query_params,
        headers={"X-Redline-Run": run} if run is not None else {},
    )
    return Response(response.content, response.status_code, media_type="application/json")

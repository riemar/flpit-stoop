"""The app the soak test drives: every feature that allocates or releases something per request.

Run standalone:  python stability/app.py --port 8000
"""
from __future__ import annotations

import argparse
import logging
import os
import threading
from dataclasses import dataclass

from flpit.stoop import (
    CancellationToken,
    Form,
    MinDataRate,
    OperationCanceledError,
    Request,
    ServiceCollection,
    Stoop,
    StreamingResponse,
    Task,
    UploadFile,
    WebSocket,
)
from flpit.stoop import http as stoop_http

try:
    from . import fanout, primitives
except ImportError:  # run as a script: python stability/app.py
    import fanout
    import primitives

_lock = threading.Lock()
counters = {
    "scopes_created": 0, "scopes_disposed": 0,
    "streams_started": 0, "streams_closed": 0,
    "slow_started": 0, "slow_cancelled": 0,
    "timeouts_started": 0, "timeouts_cancelled": 0,
    "ws_opened": 0, "ws_closed": 0,
}


def bump(name: str) -> None:
    with _lock:
        counters[name] += 1


@dataclass
class Item:
    item_id: int
    name: str
    tags: list[str]


class UnitOfWork:
    """Scoped: one per request that asks for it, must be disposed after the response."""

    def __init__(self) -> None:
        bump("scopes_created")

    def close(self) -> None:
        bump("scopes_disposed")


def build_app(upstream: str | None = None) -> Stoop:
    services = ServiceCollection().add_scoped(UnitOfWork)
    # A tight body rate so trickling clients are cut off within about two seconds.
    app = Stoop(openapi_url=None, services=services, min_body_rate=MinDataRate(1000, grace_period=1.0))

    @app.get("/json")
    def get_json(uow: UnitOfWork) -> Item:
        return Item(1, "soak", ["a", "b"])

    @app.get("/items/{item_id:int}")
    def get_item(item_id: int, q: str = "", limit: int = 10) -> Item:
        return Item(item_id, q, ["x"] * min(limit, 20))

    @app.get("/async")
    async def get_async(uow: UnitOfWork) -> Item:
        await Task.delay(0.001)
        return Item(2, "async", [])

    @app.post("/echo")
    async def echo(item: Item, uow: UnitOfWork) -> Item:
        return item

    @app.post("/upload")
    async def upload(file: UploadFile, label: str = Form()) -> dict:
        return {"label": label, "size": file.size}

    @app.get("/stream")
    def stream():
        async def chunks():
            bump("streams_started")
            try:
                for i in range(20):
                    await Task.delay(0.005)
                    yield f"chunk {i}\n"
            finally:
                bump("streams_closed")
        return StreamingResponse(chunks(), media_type="text/plain")

    @app.get("/slow")
    async def slow(token: CancellationToken) -> dict:
        bump("slow_started")
        try:
            await Task.delay(30, token=token)
        except OperationCanceledError:
            bump("slow_cancelled")
            raise
        return {}

    @app.get("/timeout", timeout=0.05)
    async def timeout(token: CancellationToken) -> dict:
        bump("timeouts_started")
        try:
            await Task.delay(30, token=token)
        except OperationCanceledError:
            bump("timeouts_cancelled")
            raise
        return {}

    @app.post("/body")
    async def body(request: Request) -> dict:
        return {"size": len(await request.body())}

    @app.get("/fail")
    def fail() -> dict:
        raise RuntimeError("deliberate failure")

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        bump("ws_opened")
        try:
            async for message in socket:
                await socket.send_text(message if isinstance(message, str) else message.decode())
        finally:
            bump("ws_closed")

    primitives_snapshot = primitives.register(app)
    fanout_snapshot = fanout.register(app, upstream) if upstream else dict

    @app.get("/_stats")
    def stats() -> dict:
        with _lock:
            snapshot = dict(counters)
        snapshot.update(primitives_snapshot())
        snapshot.update(fanout_snapshot())
        snapshot["threads"] = threading.active_count()
        snapshot["heartbeat_watches"] = len(stoop_http._HEARTBEAT._watches)
        return snapshot

    if os.environ.get("STOOP_SOAK_TRACE"):
        import gc
        import tracemalloc
        from collections import Counter

        tracemalloc.start(8)
        marks: dict[str, object] = {}

        @app.get("/_heap/{name}")
        def heap(name: str) -> dict:
            """Diagnostics only: snapshot the heap; diff against the previous 'base' snapshot."""
            gc.collect()
            snap = tracemalloc.take_snapshot()
            types = Counter(type(o).__qualname__ for o in gc.get_objects())
            result: dict = {"traced_mb": tracemalloc.get_traced_memory()[0] / 2**20}
            if name != "base" and "base" in marks:
                old_snap, old_types = marks["base"]
                result["top"] = [str(stat) for stat in snap.compare_to(old_snap, "traceback")[:8]]
                result["types"] = (types - old_types).most_common(15)
            else:
                marks["base"] = (snap, types)
            return result

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--runtime-threads", type=int, default=2)
    parser.add_argument("--upstream", help="base URL of stability/upstream.py, for the fan-out routes")
    args = parser.parse_args()
    # The deliberate failures would flood the log; the soak test counts responses instead.
    logging.getLogger("flpit.stoop").setLevel(logging.CRITICAL)
    from flpit.stoop.server import Server
    Server(build_app(args.upstream), port=args.port, runtime_threads=args.runtime_threads, backlog=4096).serve_forever()


if __name__ == "__main__":
    main()

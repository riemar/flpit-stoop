"""The differential-test endpoints, stoop side. Same intent as oracles/aspnet/Web/Program.cs.

Endpoints record side effects per scenario (the ``x-scenario`` request header); the harness reads them back
through ``GET /_trace/{scenario}``.
"""
from __future__ import annotations

import threading
from collections import Counter

from flpit.stoop import MinDataRate, Request, Router, Stoop

LIMIT = 1024
#: The same minimum body data rate on both sides: 1000 B/s after a 2 s grace period (Kestrel needs > 1 s).
SLOW_RATE = MinDataRate(1000, 2.0)

_lock = threading.Lock()
_invoked: Counter[str] = Counter()


def _record(request: Request) -> None:
    with _lock:
        _invoked[request.headers.get("x-scenario", "")] += 1


def build() -> Stoop:
    app = Stoop(title="differential oracle (stoop)")

    @app.post("/limited", max_body_size=LIMIT)
    def limited(payload: dict, request: Request) -> dict:
        _record(request)
        return {"keys": len(payload)}

    # A group-level limit with the app default left alone: a group's limit used to be ignored (regression).
    group = Router("/group", max_body_size=LIMIT)

    @group.post("/limited")
    def group_limited(payload: dict, request: Request) -> dict:
        _record(request)
        return {"keys": len(payload)}

    app.include_router(group)

    # Routing slice: a route constraint, the wrong method, trailing slashes.
    @app.get("/items/{item_id:int}")
    def item(item_id: int, request: Request) -> dict:
        _record(request)
        return {"id": item_id}

    # Validation slice: a required int query parameter (ASP.NET side: [ApiController] with [BindRequired]).
    @app.get("/search")
    def search(limit: int, request: Request) -> dict:
        _record(request)
        return {"limit": limit}

    # Minimum body data rate slice.
    @app.post("/slow", min_body_rate=SLOW_RATE)
    def slow(payload: dict, request: Request) -> dict:
        _record(request)
        return {"keys": len(payload)}

    # Request-content slice: what a JSON body must be sent as, and the form limits.
    @app.post("/json")
    def json_body(payload: dict, request: Request) -> dict:
        _record(request)
        return {"keys": len(payload)}

    @app.post("/form")
    async def form(request: Request) -> dict:
        fields = await request.form()
        _record(request)
        return {"fields": len(fields)}

    @app.get("/_trace/{scenario}")
    def trace(scenario: str) -> dict:
        with _lock:
            return {"invoked": _invoked[scenario]}

    return app

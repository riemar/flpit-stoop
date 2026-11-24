"""The differential-test endpoints, stoop side. Same intent as oracles/aspnet/Web/Program.cs.

Endpoints record side effects per scenario (the ``x-scenario`` request header); the harness reads them back
through ``GET /_trace/{scenario}``.
"""
from __future__ import annotations

import threading
from collections import Counter

from flpit.stoop import Request, Router, Stoop

LIMIT = 1024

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

    @app.get("/_trace/{scenario}")
    def trace(scenario: str) -> dict:
        with _lock:
            return {"invoked": _invoked[scenario]}

    return app

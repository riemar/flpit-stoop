"""The direct host's dispatcher, exercised with fake Granian watchers (no sockets)."""
import contextvars
import threading

import pytest

from flpit.stoop import CancellationToken, Stoop, StreamingResponse, Task
from flpit.stoop.server import make_dispatcher
from flpit.stoop.testing import _Proto, _Scope

leak = contextvars.ContextVar("leak", default="clean")


class Watcher:
    def __init__(self, method, path, query=""):
        self.scope = _Scope(method, path, query, [])
        self.proto = _Proto(b"")
        self.finished = threading.Event()
        self.thread = None

    def done(self):
        self.finished.set()


def build_app():
    app = Stoop(openapi_url=None)

    @app.get("/sync")
    def sync():
        before = leak.get()
        leak.set("dirty")
        return {"before": before, "thread": threading.current_thread().name}

    @app.get("/async")
    async def async_(token: CancellationToken):
        before = leak.get()
        leak.set("dirty")
        await Task.delay(0.001)
        return {"before": before}

    @app.get("/stream")
    def stream():
        return StreamingResponse(iter([b"a", b"b"]))

    @app.get("/broken")
    def broken():
        raise RuntimeError("x")

    app.startup()
    return app


@pytest.fixture(params=["raw", "task"])
def dispatch(request, monkeypatch):
    monkeypatch.setenv("STOOP_DISPATCH", "" if request.param == "raw" else "task")
    app = build_app()
    yield make_dispatcher(app)
    app.shutdown()


def call(dispatch, method, path):
    watcher = Watcher(method, path)
    dispatch(watcher)
    assert watcher.finished.wait(5), f"{method} {path} never completed"
    return watcher.proto


def test_sync_and_async_routes_complete(dispatch):
    proto = call(dispatch, "GET", "/sync")
    assert proto.status == 200 and b"Task-worker" in proto.body
    assert call(dispatch, "GET", "/async").status == 200
    assert call(dispatch, "GET", "/missing").status == 404
    assert call(dispatch, "POST", "/sync").status == 405
    assert call(dispatch, "HEAD", "/sync").status == 200
    assert call(dispatch, "GET", "/broken").status == 500
    proto = call(dispatch, "GET", "/stream")
    assert proto.streamed and proto.chunks == [b"a", b"b"]


def test_context_does_not_leak_between_requests(dispatch):
    for _ in range(20):
        assert b'"before":"clean"' in call(dispatch, "GET", "/sync").body
        assert b'"before":"clean"' in call(dispatch, "GET", "/async").body


def test_many_concurrent_requests(dispatch):
    watchers = [Watcher("GET", "/async" if i % 2 else "/sync") for i in range(500)]
    for watcher in watchers:
        dispatch(watcher)
    assert all(w.finished.wait(10) for w in watchers)
    assert all(w.proto.status == 200 for w in watchers)

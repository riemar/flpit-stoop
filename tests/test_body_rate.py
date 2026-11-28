"""Minimum request body data rate (slow-client protection), with fake Granian reads that arrive late or never."""
import threading
import time

import pytest
from flpit.task import Task

from flpit.stoop import (
    DEFAULT_MIN_BODY_RATE,
    MinDataRate,
    Request,
    Router,
    Stoop,
)
from flpit.stoop import http as stoop_http
from flpit.stoop._io import DIRECT
from flpit.stoop.testing import TestResponse, _FakeFuture, _Proto, _Scope


class SlowProto(_Proto):
    """Body delivered by a background thread: (delay_seconds, bytes) steps; a None delay never arrives."""

    def __init__(self, steps, whole_body_delay=None):
        super().__init__(b"")
        self.steps = list(steps)
        self.whole_body_delay = whole_body_delay
        self.cancelled = threading.Event()

    def _later(self, delay, future, value):
        if delay is None:
            return  # never completes (stalled client)

        def complete():
            time.sleep(delay)
            future.set_result(value)
        threading.Thread(target=complete, daemon=True).start()

    def _tracked(self):
        proto = self

        class Tracked(_FakeFuture):
            def cancel(self):
                proto.cancelled.set()
                return super().cancel()
        return Tracked()

    def __call__(self):
        future = self._tracked()
        self._later(self.whole_body_delay, future, b"".join(chunk for _, chunk in self.steps))
        return future

    def __aiter__(self):
        return self

    def __anext__(self):
        if not self.steps:
            raise StopAsyncIteration
        delay, chunk = self.steps.pop(0)
        future = self._tracked()
        self._later(delay, future, chunk)
        return future


@pytest.fixture(autouse=True)
def fast_heartbeat(monkeypatch):
    # Production ticks once a second (like Kestrel); tests tick faster to keep the deadlines tight.
    monkeypatch.setattr(stoop_http._Heartbeat, "interval", 0.02)


def run(app, path, proto, headers):
    app.startup()
    scope = _Scope("POST", path, "", headers)
    started = time.perf_counter()
    Task.run(app._entry, scope, proto, DIRECT).wait(10)
    return TestResponse(proto), time.perf_counter() - started


# Short enough to keep the tests quick, long enough that a loaded CI runner (macOS) delivers the first chunk in
# time: 0.1 s failed there once.
GRACE = 0.5


def build(**options) -> Stoop:
    app = Stoop(openapi_url=None, **options)

    @app.post("/fast", min_body_rate=MinDataRate(1000, grace_period=GRACE))
    async def fast(request: Request) -> dict:
        return {"size": len(await request.body())}

    @app.post("/streamed", min_body_rate=MinDataRate(1000, grace_period=GRACE))
    async def streamed(request: Request) -> dict:
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
        return {"size": total}

    @app.post("/off", min_body_rate=None)
    async def off(request: Request) -> dict:
        return {"size": len(await request.body())}

    slow = Router("/group", min_body_rate=MinDataRate(1000, grace_period=GRACE))

    @slow.post("/inherit")
    async def inherit(request: Request) -> dict:
        return {"size": len(await request.body())}

    @slow.post("/override", min_body_rate=None)
    async def override(request: Request) -> dict:
        return {"size": len(await request.body())}

    app.include_router(slow)
    return app


def test_defaults():
    assert DEFAULT_MIN_BODY_RATE == MinDataRate(bytes_per_second=1024, grace_period=10.0)
    assert Stoop().min_body_rate == DEFAULT_MIN_BODY_RATE
    with pytest.raises(ValueError):
        MinDataRate(0)
    with pytest.raises(ValueError):
        MinDataRate(10, grace_period=-1)


def test_known_length_body_arriving_in_time_passes():
    proto = SlowProto([(None, b"x" * 100)], whole_body_delay=0.05)
    response, _ = run(build(), "/fast", proto, [("content-length", "100")])
    assert response.status_code == 200 and response.json() == {"size": 100}


def test_known_length_stalled_body_is_408_at_the_deadline():
    # deadline = grace 0.5 s + 100 bytes / 1000 B/s = ~0.6 s
    proto = SlowProto([(None, b"x" * 100)], whole_body_delay=None)
    response, elapsed = run(build(), "/fast", proto, [("content-length", "100")])
    assert response.status_code == 408
    assert response.headers["connection"] == "close"
    assert response.json()["status"] == 408
    assert 0.55 < elapsed < 2.5
    assert proto.cancelled.is_set()  # the pending Granian read was cancelled


@pytest.mark.parametrize("path", ["/fast", "/streamed"])
def test_chunked_fast_enough_passes(path):
    steps = [(0.01, b"x" * 1000) for _ in range(5)]
    response, _ = run(build(), path, SlowProto(steps), [("transfer-encoding", "chunked")])
    assert response.status_code == 200 and response.json() == {"size": 5000}


@pytest.mark.parametrize("path", ["/fast", "/streamed"])
def test_chunked_trickle_is_408(path):
    # 10 bytes every 50 ms = 200 B/s, below 1000 B/s: never stalls, but falls behind after the grace period.
    steps = [(0.05, b"x" * 10) for _ in range(100)]
    response, elapsed = run(build(), path, SlowProto(steps), [("transfer-encoding", "chunked")])
    assert response.status_code == 408
    assert elapsed < 2.0


def test_chunked_stall_after_some_data_is_408():
    steps = [(0.01, b"x" * 50), (None, b"never")]
    response, elapsed = run(build(), "/streamed", SlowProto(steps), [("transfer-encoding", "chunked")])
    assert response.status_code == 408
    assert elapsed < 2.0


def test_disabled_rate_waits_for_slow_bodies():
    steps = [(0.05, b"x" * 10) for _ in range(6)]
    response, _ = run(build(), "/off", SlowProto(steps), [("transfer-encoding", "chunked")])
    assert response.status_code == 200 and response.json() == {"size": 60}


def test_group_inheritance_and_route_override():
    trickle = [(0.05, b"x" * 10) for _ in range(40)]
    response, _ = run(build(), "/group/inherit", SlowProto(trickle), [("transfer-encoding", "chunked")])
    assert response.status_code == 408
    slow_but_finite = [(0.05, b"x" * 10) for _ in range(6)]
    response, _ = run(build(), "/group/override", SlowProto(slow_but_finite), [("transfer-encoding", "chunked")])
    assert response.status_code == 200


def test_app_level_setting_applies_to_routes_without_their_own():
    app = Stoop(openapi_url=None, min_body_rate=MinDataRate(1000, grace_period=0.1))

    @app.post("/plain")
    async def plain(request: Request) -> dict:
        return {"size": len(await request.body())}

    trickle = [(0.05, b"x" * 10) for _ in range(40)]
    response, _ = run(app, "/plain", SlowProto(trickle), [("transfer-encoding", "chunked")])
    assert response.status_code == 408


def test_watch_is_released_after_the_body_is_read():
    seen = {}
    app = Stoop(openapi_url=None)

    @app.post("/check", min_body_rate=MinDataRate(1000, grace_period=GRACE))
    async def check(request: Request) -> dict:
        await request.body()
        seen["watched"] = request.state["_rate_watch"] in stoop_http._HEARTBEAT._watches
        return {}

    proto = SlowProto([(None, b"x" * 10)], whole_body_delay=0.02)
    response, _ = run(app, "/check", proto, [("content-length", "10")])
    assert response.status_code == 200
    assert seen["watched"] is False  # removed from the heartbeat right after the read


def test_heartbeat_thread_stops_when_idle():
    proto = SlowProto([(None, b"x" * 10)], whole_body_delay=0.02)
    run(build(), "/fast", proto, [("content-length", "10")])
    deadline = time.monotonic() + 2
    while stoop_http._HEARTBEAT._thread is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert stoop_http._HEARTBEAT._thread is None

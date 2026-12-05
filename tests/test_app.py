import threading
import time
from dataclasses import dataclass

import pytest
from flpit.task import Task

from flpit import AsyncFlpIt, flp
from flpit.stoop import (
    BackgroundService,
    CancellationToken,
    ConcurrencyLimiter,
    CORSMiddleware,
    EventStreamResponse,
    FileResponse,
    HealthCheckResult,
    HTTPException,
    OperationCanceledError,
    PlainTextResponse,
    Request,
    Response,
    Results,
    Router,
    ServerSentEvent,
    ServerTimingMiddleware,
    ServiceCollection,
    Stoop,
    StreamingResponse,
)
from flpit.stoop.testing import TestServer


@dataclass
class Item:
    item_id: int
    name: str


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


# -- results ------------------------------------------------------------------

def test_return_values_become_json_responses():
    app = Stoop()

    @app.get("/dc")
    def dc() -> Item:
        return Item(1, "a")

    @app.get("/list")
    def many() -> list[Item]:
        return [Item(1, "a"), Item(2, "b")]

    @app.get("/untyped")
    def untyped():
        return [Item(3, "c")]

    @app.get("/mixed")
    def mixed():
        return {"n": 1, "xs": [1, 2], "none": None}

    @app.get("/none")
    def none() -> None:
        return None

    @app.delete("/gone", status_code=204)
    def gone() -> None:
        return None

    @app.post("/created", status_code=201)
    async def created() -> Item:
        return Item(9, "new")

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/dc").json() == {"itemId": 1, "name": "a"}
        assert client.get("/list").json() == [{"itemId": 1, "name": "a"}, {"itemId": 2, "name": "b"}]
        assert client.get("/untyped").json() == [{"itemId": 3, "name": "c"}]
        assert client.get("/mixed").json() == {"n": 1, "xs": [1, 2], "none": None}
        response = client.get("/none")
        assert response.status_code == 200 and response.content == b"null"
        response = client.delete("/gone")
        assert response.status_code == 204 and response.content == b""
        response = client.post("/created")
        assert response.status_code == 201 and response.headers["content-type"] == "application/json"


def test_response_objects_and_results_helpers(tmp_path):
    target = tmp_path / "hello.txt"
    target.write_text("file body")
    app = Stoop()

    @app.get("/text")
    def text():
        return PlainTextResponse("hi", headers={"x-a": "1"})

    @app.get("/created")
    def created():
        return Results.created("/items/1", {"id": 1})

    @app.get("/nocontent")
    def nocontent():
        return Results.no_content()

    @app.get("/redirect")
    def redirect():
        return Results.redirect("/text")

    @app.get("/notfound")
    def notfound():
        return Results.not_found("missing thing")

    @app.get("/file")
    def file():
        return FileResponse(target)

    @app.get("/custom")
    def custom():
        response = Response(b"raw", 418, media_type="application/x-teapot")
        response.set_header("X-Brew", "yes")
        return response

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/text")
        assert (response.status_code, response.text, response.headers["content-type"], response.headers["x-a"]) == (
            200, "hi", "text/plain; charset=utf-8", "1")
        response = client.get("/created")
        assert response.status_code == 201 and response.headers["location"] == "/items/1"
        assert client.get("/nocontent").status_code == 204
        response = client.get("/redirect")
        assert response.status_code == 307 and response.headers["location"] == "/text"
        response = client.get("/notfound")
        assert response.status_code == 404 and response.json()["detail"] == "missing thing"
        response = client.get("/file")
        assert response.text == "file body" and response.headers["content-type"] == "text/plain"
        response = client.get("/custom")
        assert (response.status_code, response.content, response.headers["x-brew"]) == (418, b"raw", "yes")


def test_head_uses_get_route():
    app = Stoop()

    @app.get("/x")
    def x():
        return {"a": 1}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.head("/x").status_code == 200


# -- errors -------------------------------------------------------------------

def test_http_exception_and_unhandled_errors(caplog):
    app = Stoop()

    @app.get("/teapot")
    def teapot():
        raise HTTPException(418, "short and stout", headers={"x-kind": "tea"}, hint="pour")

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/teapot")
        assert response.status_code == 418
        assert response.headers["x-kind"] == "tea"
        assert response.json() == {"type": "about:blank", "title": "I'm a Teapot", "status": 418,
                                   "detail": "short and stout", "hint": "pour"}
        response = client.get("/boom")
        assert response.status_code == 500
        assert "detail" not in response.json()
    assert any("unhandled error" in r.message for r in caplog.records)


def test_debug_mode_includes_traceback():
    app = Stoop(debug=True)

    @app.get("/boom")
    def boom():
        raise ValueError("secret")

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert "ValueError: secret" in client.get("/boom").json()["detail"]


def test_custom_exception_handlers_sync_and_async():
    class DomainError(Exception):
        pass

    class SpecificError(DomainError):
        pass

    app = Stoop()

    @app.exception_handler(DomainError)
    def domain(request, error):
        return Results.problem(409, str(error))

    @app.exception_handler(KeyError)
    async def missing(request, error):
        await Task.delay(0)
        return Results.not_found(f"no {error.args[0]}")

    @app.get("/domain")
    def raise_domain():
        raise SpecificError("conflict!")

    @app.get("/missing")
    def raise_missing():
        raise KeyError("widget")

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/domain")
        assert response.status_code == 409 and response.json()["detail"] == "conflict!"
        response = client.get("/missing")
        assert response.status_code == 404 and response.json()["detail"] == "no widget"


# -- middleware ---------------------------------------------------------------

def test_middleware_order_app_group_and_route():
    calls: list[str] = []

    def tracer(name):
        async def middleware(request, call_next):
            calls.append(f"{name}>")
            response = await call_next(request)
            calls.append(f"<{name}")
            response.set_header(f"x-{name}", "1")
            return response
        return middleware

    app = Stoop()
    app.add_middleware(tracer("outer"))
    app.middleware(tracer("inner"))
    group = Router("/g", middleware=[tracer("group")])

    @group.get("/x", middleware=[tracer("route")])
    def x():
        calls.append("endpoint")
        return {}

    app.include_router(group)

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/g/x")
        assert calls == ["outer>", "inner>", "group>", "route>", "endpoint", "<route", "<group", "<inner", "<outer"]
        assert all(response.headers[f"x-{n}"] == "1" for n in ("outer", "inner", "group", "route"))
        calls.clear()
        response = client.get("/nothing-here")
        assert response.status_code == 404
        assert calls == ["outer>", "inner>", "<inner", "<outer"]  # app middleware wraps routing


def test_middleware_can_short_circuit_and_see_errors():
    app = Stoop()

    @app.middleware
    async def auth(request: Request, call_next):
        if request.header("authorization") != "Bearer ok":
            return Results.unauthorized()
        response = await call_next(request)
        response.set_header("x-user", "ok")
        return response

    @app.get("/secret")
    def secret():
        raise HTTPException(403)

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/secret").status_code == 401
        response = client.get("/secret", headers={"Authorization": "Bearer ok"})
        assert response.status_code == 403 and response.headers["x-user"] == "ok"


def test_class_middleware_gets_constructor_injection():
    class Settings:
        header = "x-env"

    class EnvMiddleware:
        def __init__(self, settings: Settings, value: str) -> None:
            self.settings, self.value = settings, value

        async def __call__(self, request, call_next):
            response = await call_next(request)
            response.set_header(self.settings.header, self.value)
            return response

    services = ServiceCollection().add_singleton(Settings)
    app = Stoop(services=services)
    app.add_middleware(EnvMiddleware, value="test")

    @app.get("/")
    def root():
        return {}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/").headers["x-env"] == "test"


def test_cors_preflight_and_simple_requests():
    app = Stoop()
    app.add_middleware(CORSMiddleware, allow_origins=["https://a.example"], allow_credentials=True,
                       expose_headers=["x-total"])

    @app.get("/data")
    def data():
        return {}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.options("/data", headers={"Origin": "https://a.example",
                                                    "Access-Control-Request-Method": "GET",
                                                    "Access-Control-Request-Headers": "x-custom"})
        assert response.status_code == 204
        assert response.headers["access-control-allow-origin"] == "https://a.example"
        assert response.headers["access-control-allow-headers"] == "x-custom"
        assert response.headers["access-control-allow-credentials"] == "true"
        response = client.get("/data", headers={"Origin": "https://a.example"})
        assert response.headers["access-control-allow-origin"] == "https://a.example"
        assert response.headers["access-control-expose-headers"] == "x-total"
        response = client.get("/data", headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in response.headers
        assert client.options("/data", headers={"Origin": "https://evil.example",
                                                "Access-Control-Request-Method": "GET"}).status_code == 400


def test_server_timing_header():
    app = Stoop()
    app.add_middleware(ServerTimingMiddleware)

    @app.get("/")
    def root():
        return {}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/").headers["server-timing"].startswith("app;dur=")


def test_concurrency_limiter_rejects_when_saturated():
    release = threading.Event()
    app = Stoop()
    app.add_middleware(ConcurrencyLimiter, max_concurrent=1, queue_timeout=0.05)

    @app.get("/work")
    async def work():
        while not release.is_set():
            await Task.delay(0.005)
        return {"ok": True}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        first = client.start("GET", "/work")
        time.sleep(0.05)
        second = client.get("/work")
        assert second.status_code == 503 and second.headers["retry-after"] == "1"
        release.set()
        assert first.wait().status_code == 200
        assert client.get("/work").status_code == 200


# -- cancellation & timeouts ------------------------------------------------------

def test_client_disconnect_cancels_token_cooperatively():
    observed: list[str] = []
    app = Stoop()

    @app.get("/slow")
    async def slow(token: CancellationToken):
        try:
            await Task.delay(10, token=token)
        except OperationCanceledError:
            observed.append("cancelled")
            raise
        return {}

    @app.get("/polling")
    def polling(token: CancellationToken):
        # A blocking endpoint checks the token between units of work.
        for _ in range(1000):
            if token.is_cancellation_requested:
                observed.append("stopped polling")
                return {"stopped": True}
            time.sleep(0.005)
        return {"stopped": False}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        call = client.start("GET", "/slow")
        time.sleep(0.05)
        assert not call.done
        call.disconnect()
        assert test_server.wait_idle()  # the client gets nothing now; the server side tells what happened
        assert observed == ["cancelled"]

        call = client.start("GET", "/polling")
        time.sleep(0.05)
        call.disconnect()
        assert test_server.wait_idle()
        assert observed[-1] == "stopped polling"


def test_request_aborted_is_lazy():
    app = Stoop()
    seen = {}

    @app.get("/plain")
    def plain(request: Request):
        seen["armed"] = request._cts is not None
        return {}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        client.get("/plain")
    assert seen["armed"] is False


def test_route_timeout_returns_504_and_cancels():
    observed = []
    app = Stoop()

    @app.get("/slow", timeout=0.05)
    async def slow(token: CancellationToken):
        try:
            await Task.delay(5, token=token)
        except OperationCanceledError:
            observed.append("timeout")
            raise

    @app.get("/sync-slow", timeout=0.05)
    def sync_slow(token: CancellationToken):
        while not token.is_cancellation_requested:
            time.sleep(0.005)
        token.throw_if_cancellation_requested()

    @app.get("/fast", timeout=5)
    def fast():
        return {"ok": True}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        started = time.perf_counter()
        response = client.get("/slow")
        assert response.status_code == 504
        assert time.perf_counter() - started < 2
        assert observed == ["timeout"]
        assert client.get("/sync-slow").status_code == 504
        assert client.get("/fast").json() == {"ok": True}


def test_group_and_default_timeouts_apply():
    app = Stoop(default_timeout=0.05)

    @app.get("/slow")
    async def slow(token: CancellationToken):
        await Task.delay(5, token=token)

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/slow").status_code == 504


# -- streaming ------------------------------------------------------------------

def test_streaming_from_sync_async_and_async_flpit():
    app = Stoop()

    @app.get("/sync")
    def sync_stream():
        return StreamingResponse((f"{i}," for i in range(5)), media_type="text/plain")

    @app.get("/async")
    def async_stream():
        async def numbers():
            for i in range(3):
                await Task.delay(0.001)
                yield f"n{i}\n".encode()
        return StreamingResponse(numbers())

    @app.get("/linq")
    def linq_stream():
        query = AsyncFlpIt.range(0, 10).where(lambda x: x % 3 == 0).select(lambda x: f"[{x}]")
        return Results.stream(query, media_type="text/plain")

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/sync")
        assert response.text == "0,1,2,3,4," and response.chunks == [b"0,", b"1,", b"2,", b"3,", b"4,"]
        assert response.headers["content-type"] == "text/plain"
        assert client.get("/async").text == "n0\nn1\nn2\n"
        assert client.get("/linq").text == "[0][3][6][9]"


def test_streaming_stops_when_client_disconnects():
    produced = []
    finalised = threading.Event()
    app = Stoop()

    @app.get("/forever")
    def forever():
        async def ticks():
            try:
                i = 0
                while True:
                    produced.append(i)
                    yield f"{i}\n"
                    i += 1
                    await Task.delay(0.005)
            finally:
                finalised.set()
        return StreamingResponse(ticks(), media_type="text/plain")

    with TestServer(app) as test_server:
        client = test_server.create_client()
        call = client.start("GET", "/forever")
        assert wait_for(lambda: len(produced) > 3)
        call.disconnect()
        assert test_server.wait_idle()
        assert finalised.wait(2)
        count = len(produced)
        time.sleep(0.05)
        assert len(produced) == count


def test_server_sent_events():
    app = Stoop()

    @app.get("/events")
    def events():
        return EventStreamResponse([
            "plain", ServerSentEvent({"a": 1}, event="update", id="7"), Item(1, "x"), "multi\nline",
        ])

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/events")
        assert response.headers["content-type"] == "text/event-stream"
        assert response.headers["cache-control"] == "no-cache"
        assert response.text == (
            "data: plain\n\n"
            'event: update\nid: 7\ndata: {"a":1}\n\n'
            'data: {"itemId":1,"name":"x"}\n\n'
            "data: multi\ndata: line\n\n"
        )


def test_request_body_streaming():
    app = Stoop()

    @app.post("/upload")
    async def upload(request: Request):
        total = 0
        chunks = 0
        async for chunk in request.stream():
            total += len(chunk)
            chunks += 1
        return {"total": total, "chunks": chunks}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.post("/upload", content=b"x" * 10000).json() == {"total": 10000, "chunks": 3}


# -- DI per request ----------------------------------------------------------------

def test_request_scope_is_disposed_after_response():
    log: list[str] = []

    class UnitOfWork:
        def __init__(self) -> None:
            log.append("open")

        def close(self) -> None:
            log.append("close")

    class Repo:
        def __init__(self, uow: UnitOfWork) -> None:
            self.uow = uow

    services = ServiceCollection().add_scoped(UnitOfWork).add_scoped(Repo)
    app = Stoop(services=services)

    @app.get("/sync")
    def sync(repo: Repo, uow: UnitOfWork):
        return {"same": repo.uow is uow}

    @app.get("/async")
    async def async_(repo: Repo):
        return {"ok": True}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/sync").json() == {"same": True}
        assert log == ["open", "close"]
        client.get("/async")
        assert log == ["open", "close", "open", "close"]


# -- lifecycle -------------------------------------------------------------------

def test_startup_shutdown_hooks_and_hosted_services():
    events: list[str] = []

    class Ticker(BackgroundService):
        async def execute(self, stopping_token: CancellationToken) -> None:
            events.append("ticker started")
            try:
                while True:
                    await Task.delay(0.01, token=stopping_token)
            except OperationCanceledError:
                events.append("ticker stopped")

    class Plain:
        def start(self, token):
            events.append("plain start")

        async def stop(self, token):
            events.append("plain stop")

    app = Stoop()
    app.add_hosted_service(Ticker)
    app.add_hosted_service(Plain())

    @app.on_startup
    def on_start():
        events.append("startup")

    @app.on_shutdown
    async def on_stop():
        events.append("shutdown")

    app.startup()
    assert app.services.get(Ticker) is app._hosted_instances[0]
    assert wait_for(lambda: "ticker started" in events)
    app.shutdown()
    assert events[0] == "startup"
    assert events.index("plain stop") < events.index("ticker stopped") < events.index("shutdown")


def test_cannot_add_middleware_after_start():
    app = Stoop()
    app.startup()
    with pytest.raises(RuntimeError):
        app.add_middleware(ServerTimingMiddleware)
    app.shutdown()


def test_health_checks():
    app = Stoop()
    state = {"db": True}
    app.add_health_check("db", lambda: state["db"])
    app.add_health_check("cache", lambda: HealthCheckResult.degraded("warming up", hit_rate=0.1))

    async def queue_check(token):
        await Task.delay(0, token=token)
        return HealthCheckResult.healthy()

    app.add_health_check("queue", queue_check)
    app.map_health_checks("/healthz")

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/healthz")
        body = response.json()
        assert response.status_code == 200 and body["status"] == "Degraded"
        assert body["entries"]["cache"]["data"] == {"hit_rate": 0.1}
        assert body["entries"]["queue"]["status"] == "Healthy"
        state["db"] = False
        response = client.get("/healthz")
        assert response.status_code == 503 and response.json()["status"] == "Unhealthy"


def test_flp_queries_work_inside_handlers():
    app = Stoop()

    @app.get("/top")
    def top(n: int = 2) -> list[Item]:
        items = [Item(i, f"item{i}") for i in range(10)]
        return flp.it(items).order_by_descending(lambda i: i.item_id).take(n).to_list()

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/top?n=2").json() == [{"itemId": 9, "name": "item9"}, {"itemId": 8, "name": "item8"}]


@pytest.mark.parametrize(("status", "section"), [
    (400, "15.5.1"), (404, "15.5.5"), (405, "15.5.6"), (408, "15.5.9"), (413, "15.5.14"),
    (415, "15.5.16"), (422, "15.5.21"), (500, "15.6.1"), (503, "15.6.4"),
])
def test_problem_type_is_the_rfc9110_section(status, section):
    # Same defaults as ASP.NET Core's problem details (checked by tests/differential for 413).
    from flpit.stoop.http import ProblemDetails, problem_type
    assert problem_type(status) == f"https://tools.ietf.org/html/rfc9110#section-{section}"
    assert ProblemDetails(status)["type"] == problem_type(status)


@pytest.mark.parametrize("status", [418, 429, 499])
def test_problem_type_is_about_blank_for_codes_rfc9110_does_not_define(status):
    from flpit.stoop.http import ProblemDetails
    assert ProblemDetails(status)["type"] == "about:blank"
    assert ProblemDetails(status, type="https://example.com/x")["type"] == "https://example.com/x"


def test_not_found_problem_has_the_rfc9110_type():
    with TestServer(Stoop()) as test_server:
        client = test_server.create_client()
        response = client.get("/missing")
    assert response.status_code == 404
    assert response.json()["type"] == "https://tools.ietf.org/html/rfc9110#section-15.5.5"


@pytest.mark.parametrize(("filename", "header"), [
    ("report.pdf", 'attachment; filename="report.pdf"'),
    ('a"; x="y', 'attachment; filename="a\\"; x=\\"y"'),
    ("back\\slash", 'attachment; filename="back\\\\slash"'),
    ("a\r\nset-cookie: x=1", "attachment; filename=\"a__set-cookie: x=1\"; filename*=UTF-8''a%0D%0Aset-cookie%3A%20x%3D1"),
    ("ä b.txt", "attachment; filename=\"_ b.txt\"; filename*=UTF-8''%C3%A4%20b.txt"),
])
def test_file_response_filename_cannot_break_out_of_the_header(tmp_path, filename, header):
    # A filename taken from user input must not add parameters (quotes) or headers (CR/LF) to the response.
    target = tmp_path / "data.bin"
    target.write_bytes(b"data")
    app = Stoop()

    @app.get("/file")
    def file(name: str):
        return FileResponse(target, filename=name)

    with TestServer(app) as test_server:
        client = test_server.create_client()
        response = client.get("/file", params={"name": filename})
    assert response.headers["content-disposition"] == header
    assert "set-cookie" not in response.headers

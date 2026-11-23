"""End-to-end tests over real sockets, for both Granian hosts:

* ``direct`` - the loop-free host (Granian Rust threads -> flpit pool)
* ``rsgi``   - Granian's standard embedded RSGI server (asyncio loop -> flpit pool)
"""
import http.client
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import pytest
from websockets.sync.client import connect as ws_connect

from flpit.stoop import (
    CancellationToken,
    Form,
    OperationCanceledError,
    Request,
    Stoop,
    StreamingResponse,
    Task,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from flpit.stoop.forms import encode_multipart
from flpit.stoop.rsgi_host import RSGIHost
from flpit.stoop.server import Server


@dataclass
class Order:
    order_id: int
    customer_name: str


# Granian's embedded (asyncio) server delivers the server-side close frame late - a plain
# Granian RSGI app shows the same delay - so don't wait the websockets default of 10s for it.
WS_CLOSE = 0.5

events: list[str] = []
release = threading.Event()


def build_app() -> Stoop:
    app = Stoop()

    @app.get("/ping")
    def ping() -> dict:
        return {"pong": True}

    @app.post("/orders", status_code=201)
    async def create(order: Order) -> Order:
        return order

    @app.get("/thread")
    def thread_name() -> dict:
        return {"thread": threading.current_thread().name}

    @app.get("/slow")
    async def slow(token: CancellationToken) -> dict:
        events.append("slow started")
        try:
            await Task.delay(10, token=token)
        except OperationCanceledError:
            events.append("slow cancelled")
            raise
        return {}

    @app.get("/sleep")
    async def sleep(ms: int) -> dict:
        await Task.delay(ms / 1000)
        return {"slept": ms}

    @app.get("/blocking")
    def blocking(ms: int) -> dict:
        time.sleep(ms / 1000)
        return {"slept": ms}

    @app.get("/stream")
    def stream():
        async def chunks():
            for i in range(5):
                await Task.delay(0.001)
                yield f"line {i}\n"
        return StreamingResponse(chunks(), media_type="text/plain")

    @app.post("/echo-size")
    async def echo_size(request: Request) -> dict:
        return {"size": len(await request.body())}

    @app.post("/files")
    async def files(upload: UploadFile, label: str = Form()) -> dict:
        return {"label": label, "name": upload.filename, "size": upload.size, "head": upload.data[:4].hex()}

    @app.post("/limited", max_body_size=1024)
    async def limited(request: Request) -> dict:
        return {"size": len(await request.body())}

    @app.websocket("/ws/{room}")
    async def chat(socket: WebSocket, room: str, upper: bool = False):
        await socket.accept()
        await socket.send_json({"joined": room})
        try:
            async for message in socket:
                text = message if isinstance(message, str) else message.decode()
                await socket.send_text(text.upper() if upper else text)
        except WebSocketDisconnect:
            pass
        events.append(f"ws {room} closed")

    @app.websocket("/ws-binary")
    async def binary(socket: WebSocket):
        await socket.accept()
        data = await socket.receive_bytes()
        await socket.send_bytes(data[::-1])
        await socket.close()

    return app


@pytest.fixture(params=["direct", "rsgi"], scope="module")
def server(request):
    app = build_app()
    if request.param == "direct":
        host = Server(app, port=0, runtime_threads=2).start()
    else:
        host = RSGIHost(app).start()
    yield host
    host.stop()


def conn(server) -> http.client.HTTPConnection:
    return http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)


def test_get_and_keepalive(server):
    c = conn(server)
    for _ in range(3):
        c.request("GET", "/ping")
        response = c.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == {"pong": True}
        assert response.getheader("content-type") == "application/json"


def test_post_json_body(server):
    c = conn(server)
    c.request("POST", "/orders", body=b'{"orderId": 7, "customerName": "Ada"}',
              headers={"content-type": "application/json"})
    response = c.getresponse()
    assert response.status == 201
    assert json.loads(response.read()) == {"orderId": 7, "customerName": "Ada"}


def test_large_body(server):
    c = conn(server)
    c.request("POST", "/echo-size", body=b"x" * 3_000_000)
    assert json.loads(c.getresponse().read()) == {"size": 3_000_000}


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_body_size_limit(server, chunked):
    def post(size):
        c = conn(server)
        body = b"x" * size
        if chunked:
            c.request("POST", "/limited", body=iter([body[:size // 2], body[size // 2:]]), encode_chunked=True)
        else:
            c.request("POST", "/limited", body=body)
        response = c.getresponse()
        return response.status, json.loads(response.read())

    assert post(1024) == (200, {"size": 1024})
    status, problem = post(4096)
    assert status == 413 and problem["limit"] == 1024


def test_multipart_upload(server):
    content = bytes(range(256)) * 4000  # ~1 MB of binary, includes CR, LF and '-'
    body, content_type = encode_multipart({"label": "binary"}, {"upload": ("data.bin", content)})
    c = conn(server)
    c.request("POST", "/files", body=body, headers={"content-type": content_type})
    response = c.getresponse()
    assert response.status == 200
    assert json.loads(response.read()) == {"label": "binary", "name": "data.bin", "size": len(content),
                                           "head": "00010203"}


def test_handlers_run_on_flpit_workers(server):
    c = conn(server)
    c.request("GET", "/thread")
    assert json.loads(c.getresponse().read())["thread"].startswith("Task-worker")


def test_404_and_validation(server):
    c = conn(server)
    c.request("GET", "/missing")
    response = c.getresponse()
    assert response.status == 404 and response.getheader("content-type") == "application/problem+json"
    response.read()
    c.request("GET", "/sleep?ms=abc")
    response = c.getresponse()
    assert response.status == 400
    response.read()


def test_concurrent_async_requests_overlap(server):
    def call(_):
        c = conn(server)
        c.request("GET", "/sleep?ms=200")
        return json.loads(c.getresponse().read())

    started = time.perf_counter()
    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(call, range(20)))
    elapsed = time.perf_counter() - started
    assert results == [{"slept": 200}] * 20
    assert elapsed < 1.5, f"awaiting requests should not hold workers ({elapsed:.2f}s)"


def test_blocking_requests_use_the_pool(server):
    def call(_):
        c = conn(server)
        c.request("GET", "/blocking?ms=100")
        return c.getresponse().status

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(call, range(8))) == [200] * 8


def test_streaming(server):
    c = conn(server)
    c.request("GET", "/stream")
    response = c.getresponse()
    assert response.status == 200
    assert response.read() == b"".join(f"line {i}\n".encode() for i in range(5))


def test_client_disconnect_cancels_request(server):
    events.clear()
    sock = socket.create_connection(("127.0.0.1", server.port))
    sock.sendall(b"GET /slow HTTP/1.1\r\nHost: test\r\n\r\n")
    deadline = time.monotonic() + 5
    while "slow started" not in events and time.monotonic() < deadline:
        time.sleep(0.01)
    sock.close()
    while "slow cancelled" not in events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events == ["slow started", "slow cancelled"]


def test_websocket_echo_with_params(server):
    events.clear()
    with ws_connect(f"ws://127.0.0.1:{server.port}/ws/lobby?upper=true", close_timeout=WS_CLOSE) as ws:
        assert json.loads(ws.recv()) == {"joined": "lobby"}
        ws.send("hello")
        assert ws.recv() == "HELLO"
        ws.send(b"bytes too")
        assert ws.recv() == "BYTES TOO"
    deadline = time.monotonic() + 5
    while "ws lobby closed" not in events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "ws lobby closed" in events


def test_websocket_binary_and_server_close(server):
    with ws_connect(f"ws://127.0.0.1:{server.port}/ws-binary", close_timeout=WS_CLOSE) as ws:
        ws.send(b"\x01\x02\x03")
        assert ws.recv() == b"\x03\x02\x01"


def test_unknown_websocket_route_is_rejected(server):
    from websockets.exceptions import InvalidStatus

    with pytest.raises(InvalidStatus):
        with ws_connect(f"ws://127.0.0.1:{server.port}/nope", open_timeout=5) as ws:
            ws.recv(timeout=2)


def test_direct_server_stop_drains_and_restarts():
    app = build_app()
    server = Server(app, port=0).start()
    port = server.port
    result = {}

    def slow_call():
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", "/sleep?ms=300")
        result["status"] = c.getresponse().status

    caller = threading.Thread(target=slow_call)
    caller.start()
    time.sleep(0.1)
    assert server.stop(timeout=5)
    caller.join()
    assert result["status"] == 200  # in-flight request finished during drain
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    # the app can be served again
    with Server(app, port=0) as again:
        c = http.client.HTTPConnection("127.0.0.1", again.port, timeout=10)
        c.request("GET", "/ping")
        assert c.getresponse().status == 200

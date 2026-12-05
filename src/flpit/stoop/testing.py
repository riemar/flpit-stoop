"""In-process test server, like ASP.NET Core's ``TestServer``: drives the real dispatch code on the
flpit runtime, no sockets. Requests reach the app as Granian delivers them (the path percent-decoded).

    with TestServer(app) as server:
        client = server.create_client()
        response = client.get("/items/1")
        assert response.json() == {...}

Requests can be started without waiting and the client "disconnected" to test
cooperative cancellation. A client that hung up gets nothing; check the server instead::

    call = client.start("GET", "/slow")
    call.disconnect()
    assert server.wait_idle()   # the request has finished on the server
    assert observed == ["cancelled"]   # what the app recorded
"""
from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

import msgspec
from flpit.task import OperationCanceledError, Task

from ._io import DIRECT
from .app import Stoop
from .forms import encode_multipart

__all__ = ["TestServer", "TestServerClient", "TestResponse", "PendingCall"]


class _Done:
    """A Granian-like awaitable that is already complete."""

    __slots__ = ("value", "error")

    def __init__(self, value: Any = None, error: BaseException | None = None) -> None:
        self.value = value
        self.error = error

    def __await__(self):
        if self.error is not None:
            raise self.error
        return self.value
        yield  # pragma: no cover


class _FakeFuture:
    """Mimics Granian's PyFutureAwaitable (thread-safe callbacks, cancellable)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._done = False
        self._cancelled = False
        self._result: Any = None
        self._callbacks: list[Any] = []

    def done(self) -> bool:
        return self._done

    def result(self) -> Any:
        if self._cancelled:
            raise RuntimeError("cancelled")
        return self._result

    def add_done_callback(self, callback: Any, context: Any = None) -> None:
        with self._lock:
            if not self._done:
                self._callbacks.append(callback)
                return
        callback(self)

    def _complete(self, result: Any = None, cancelled: bool = False) -> bool:
        with self._lock:
            if self._done:
                return False
            self._done = True
            self._cancelled = cancelled
            self._result = result
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self)
        return True

    def set_result(self, result: Any = None) -> bool:
        return self._complete(result)

    def cancel(self) -> bool:
        return self._complete(cancelled=True)


class _Headers:
    def __init__(self, items: list[tuple[str, str]]) -> None:
        self._items = [(k.lower(), v) for k, v in items]
        self._map: dict[str, str] = {}
        for key, value in self._items:
            self._map[key] = f"{self._map[key]}, {value}" if key in self._map else value

    def get(self, key: str, default: Any = None) -> Any:
        return self._map.get(key.lower(), default)

    def __contains__(self, key: str) -> bool:
        return key.lower() in self._map

    def keys(self) -> list[str]:
        return list(self._map)

    def values(self) -> list[str]:
        return list(self._map.values())

    def items(self) -> list[tuple[str, str]]:
        return list(self._items)


class _Scope:
    def __init__(self, method: str, path: str, query: str, headers: list[tuple[str, str]]) -> None:
        self.proto = "http"
        self.http_version = "1.1"
        self.rsgi_version = "1.5"
        self.server = "testserver:80"
        self.client = "127.0.0.1:50000"
        self.scheme = "http"
        self.method = method
        self.path = path
        self.query_string = query
        self.authority = "testserver"
        self.headers = _Headers(headers)


class _StreamTransport:
    def __init__(self, proto: _Proto) -> None:
        self._proto = proto

    def send_bytes(self, data: bytes) -> _Done:
        if self._proto.disconnected.is_set():
            return _Done(error=RuntimeError("stream closed"))
        self._proto.chunks.append(bytes(data))
        return _Done()

    def send_str(self, data: str) -> _Done:
        return self.send_bytes(data.encode())


class _Proto:
    def __init__(self, body: bytes) -> None:
        self._body: bytes | None = body
        self._chunk_iter: list[bytes] | None = None
        self.status: int | None = None
        self.headers: list[tuple[str, str]] = []
        self.body = b""
        self.chunks: list[bytes] = []
        self.streamed = False
        self.file: str | None = None
        self.disconnected = threading.Event()
        self._disconnect_futures: list[_FakeFuture] = []
        self.responded = threading.Event()

    def __call__(self) -> _Done:
        body, self._body = self._body, None
        if body is None:
            return _Done(error=RuntimeError("body already consumed"))
        return _Done(body)

    def __aiter__(self) -> _Proto:
        body, self._body = self._body, None
        if body is None:
            raise RuntimeError("body already consumed")
        self._chunk_iter = [body[i:i + 4096] for i in range(0, len(body), 4096)]
        return self

    def __anext__(self) -> _Done:
        if not self._chunk_iter:
            raise StopAsyncIteration
        return _Done(self._chunk_iter.pop(0))

    def client_disconnect(self) -> _FakeFuture:
        future = _FakeFuture()
        if self.disconnected.is_set():
            future.set_result(None)
        else:
            self._disconnect_futures.append(future)
        return future

    def _disconnect(self) -> None:
        self.disconnected.set()
        for future in self._disconnect_futures:
            future.set_result(None)

    def _respond(self, status: int, headers: list[tuple[str, str]]) -> bool:
        if self.status is not None:
            return False
        self.status = status
        self.headers = list(headers)
        return True

    def response_empty(self, status: int, headers: list[tuple[str, str]]) -> None:
        if self._respond(status, headers):
            self.responded.set()

    def response_bytes(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        if self._respond(status, headers):
            self.body = bytes(body)
            self.responded.set()

    def response_str(self, status: int, headers: list[tuple[str, str]], body: str) -> None:
        self.response_bytes(status, headers, body.encode())

    def response_file(self, status: int, headers: list[tuple[str, str]], file: str) -> None:
        if self._respond(status, headers):
            self.file = file
            with open(file, "rb") as handle:
                self.body = handle.read()
            self.responded.set()

    def response_file_range(self, status: int, headers: list[tuple[str, str]], file: str, start: int, end: int) -> None:
        if self._respond(status, headers):  # end is exclusive, as in Granian
            self.file = file
            with open(file, "rb") as handle:
                handle.seek(start)
                self.body = handle.read(end - start)
            self.responded.set()

    def response_stream(self, status: int, headers: list[tuple[str, str]]) -> _StreamTransport:
        self._respond(status, headers)
        self.streamed = True
        self.responded.set()
        return _StreamTransport(self)


class TestResponse:
    __test__ = False

    def __init__(self, proto: _Proto) -> None:
        self.status_code = proto.status if proto.status is not None else 500
        self.header_list = proto.headers
        self.headers = {k.lower(): v for k, v in proto.headers}
        self.content = b"".join(proto.chunks) if proto.streamed else proto.body
        self.chunks = list(proto.chunks)

    @property
    def text(self) -> str:
        return self.content.decode()

    def json(self) -> Any:
        return msgspec.json.decode(self.content)

    def __repr__(self) -> str:
        return f"<TestResponse {self.status_code}>"


class PendingCall:
    """A request in flight, seen from the client. ``disconnect()`` hangs up: from then on the client gets nothing,
    as with a real connection (``wait()`` raises, ``done`` stays False). What the server did after that is checked
    on the server side: signals from the app, and ``TestServer.wait_idle()`` for when it has finished."""

    def __init__(self, task: Task[Any], proto: _Proto) -> None:
        self.task = task
        self.proto = proto
        self.disconnected = False

    def disconnect(self) -> None:
        self.disconnected = True
        self.proto._disconnect()

    def wait(self, timeout: float = 10.0) -> TestResponse:
        if self.disconnected:
            raise OperationCanceledError("the client disconnected; a client that hung up gets no response")
        if not self.task.wait(timeout):
            raise TimeoutError("request did not complete in time")
        self.task.result()
        return TestResponse(self.proto)

    @property
    def done(self) -> bool:
        """Whether the response has arrived; never, once the client has disconnected."""
        return not self.disconnected and self.task.done()


class TestServer:
    """Hosts ``app`` in process for tests (ASP.NET Core's ``TestServer``). ``with`` runs the app's
    startup and shutdown; ``create_client()`` returns a client that sends requests to it."""

    __test__ = False

    def __init__(self, app: Stoop) -> None:
        self.app = app
        self._requests: list[Task[Any]] = []
        self._requests_lock = threading.Lock()

    def __enter__(self) -> TestServer:
        self.app.startup()
        return self

    def __exit__(self, *_: Any) -> None:
        self.app.shutdown()

    def create_client(self, headers: Mapping[str, str] | None = None) -> TestServerClient:
        """A client for this server (``TestServer.CreateClient()``); ``headers`` go with every request."""
        return TestServerClient(self, headers)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Wait until every request sent to this server has finished on the server, whether or not its client is
        still connected. False if that took longer than ``timeout``."""
        with self._requests_lock:
            pending = [task for task in self._requests if not task.done()]
            self._requests = pending
        return all(task.wait(timeout) for task in pending)

    def _track(self, task: Task[Any]) -> None:
        with self._requests_lock:
            self._requests.append(task)


class TestServerClient:
    """Sends requests to a ``TestServer``; get it from ``TestServer.create_client()``."""

    __test__ = False

    def __init__(self, server: TestServer, base_headers: Mapping[str, str] | None = None) -> None:
        self.server = server
        self.app = server.app
        self.base_headers = dict(base_headers or {})

    def start(
            self, method: str, url: str, *, json: Any = None, content: bytes | str | None = None,
            headers: Mapping[str, str] | None = None, params: Mapping[str, Any] | None = None,
            chunked: bool = False, data: Mapping[str, Any] | None = None, files: Mapping[str, Any] | None = None,
    ) -> PendingCall:
        """Start a request.

        ``data`` sends form fields (urlencoded, or multipart when ``files`` is given);
        ``files`` maps names to ``(filename, content[, content_type])`` or a list of those.
        ``chunked=True`` sends the body without a Content-Length header.
        """
        if not self.app.started:
            self.app.startup()
        parts = urlsplit(url)
        query = parts.query
        if params:
            encoded = urlencode(params, doseq=True)
            query = f"{query}&{encoded}" if query else encoded
        header_items = list({**self.base_headers, **(headers or {})}.items())
        body = b""
        if json is not None:
            body = self.app.json.encode(json)
            header_items.append(("content-type", "application/json"))
        elif files is not None:
            body, content_type = encode_multipart(dict(data or {}), dict(files))
            header_items.append(("content-type", content_type))
        elif data is not None:
            body = urlencode(data, doseq=True).encode()
            header_items.append(("content-type", "application/x-www-form-urlencoded"))
        elif content is not None:
            body = content.encode() if isinstance(content, str) else content
        if chunked:
            header_items.append(("transfer-encoding", "chunked"))
        elif body:
            header_items.append(("content-length", str(len(body))))
        # Granian hands the app the percent-decoded path (invalid UTF-8 becomes U+FFFD); so does this server.
        scope = _Scope(method.upper(), unquote(parts.path or "/", errors="replace"), query, header_items)
        proto = _Proto(body)
        task = Task.run(self.app._entry, scope, proto, DIRECT)
        self.server._track(task)
        return PendingCall(task, proto)

    def request(self, method: str, url: str, *, timeout: float = 10.0, **kwargs: Any) -> TestResponse:
        return self.start(method, url, **kwargs).wait(timeout)

    def get(self, url: str, **kwargs: Any) -> TestResponse:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> TestResponse:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> TestResponse:
        return self.request("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> TestResponse:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> TestResponse:
        return self.request("DELETE", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> TestResponse:
        return self.request("HEAD", url, **kwargs)

    def options(self, url: str, **kwargs: Any) -> TestResponse:
        return self.request("OPTIONS", url, **kwargs)

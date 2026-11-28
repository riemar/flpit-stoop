"""Request, responses, HTTP errors and problem details."""
from __future__ import annotations

import inspect
import mimetypes
import os
import threading
import time
from collections.abc import AsyncIterable, Iterable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote_plus

from flpit.task import CancellationToken, CancellationTokenSource, Task

from ._io import OWNER, IOBridge

if TYPE_CHECKING:
    from .app import Stoop
    from .di import ServiceScope
    from .routing import Route

__all__ = [
    "Request",
    "Response",
    "JSONResponse",
    "PlainTextResponse",
    "HTMLResponse",
    "RedirectResponse",
    "FileResponse",
    "StreamingResponse",
    "ServerSentEvent",
    "EventStreamResponse",
    "HTTPException",
    "ProblemDetails",
    "Results",
    "RequestAbortedError",
    "PayloadTooLargeError",
    "RequestTimeoutError",
    "MinDataRate",
    "DEFAULT_MIN_BODY_RATE",
    "UNLIMITED",
    "DEFAULT_MAX_BODY_SIZE",
]

type HeaderList = list[tuple[str, str]]


class RequestAbortedError(Exception):
    """The client went away before the response could be sent."""


class _Unset:
    def __repr__(self) -> str:
        return "UNSET"


_UNSET: Any = _Unset()

UNLIMITED: Any = None
"""Pass as ``max_body_size`` to turn the body size limit off (for an app or a route)."""

DEFAULT_MAX_BODY_SIZE = 30 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class MinDataRate:
    """Minimum rate at which a request body must arrive (slow-client protection).

    After ``grace_period`` seconds the client must have sent at least
    ``bytes_per_second`` x (elapsed - grace_period) bytes; otherwise the request
    fails with 408. This catches stalled clients as well as clients that trickle
    data just fast enough to dodge an idle timeout.
    """

    bytes_per_second: float
    grace_period: float = 0.0

    def __post_init__(self) -> None:
        if not self.bytes_per_second > 0:
            raise ValueError("bytes_per_second must be > 0")
        if not self.grace_period >= 0:
            raise ValueError("grace_period must be >= 0")


DEFAULT_MIN_BODY_RATE = MinDataRate(bytes_per_second=1024, grace_period=10.0)
"""1 KiB/s after 10 s: lenient enough for slow mobile links, strict enough to drop stalled or trickling clients."""


class _Heartbeat:
    """One background tick (like Kestrel's heartbeat) that checks all body reads in progress.

    Per request this costs a set insert and removal instead of arming and cancelling a
    timer; deadlines are enforced to within one tick, plenty with a multi-second grace.
    The thread only runs while reads are being watched.
    """

    interval = 1.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._watches: set[_BodyRateWatch] = set()
        self._thread: threading.Thread | None = None

    def add(self, watch: _BodyRateWatch) -> None:
        with self._lock:
            self._watches.add(watch)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="stoop-heartbeat", daemon=True)
                self._thread.start()

    def discard(self, watch: _BodyRateWatch) -> None:
        with self._lock:
            self._watches.discard(watch)

    def _run(self) -> None:
        while True:
            time.sleep(self.interval)
            now = time.monotonic()
            with self._lock:
                if not self._watches:
                    self._thread = None
                    return
                overdue = [w for w in self._watches if w.due < now]
            for watch in overdue:
                watch.expire()


_HEARTBEAT = _Heartbeat()


class _BodyRateWatch:
    """Enforces a MinDataRate over all reads of one request body (checked by the shared heartbeat)."""

    __slots__ = ("rate", "bridge", "start", "due", "pending", "expired", "__weakref__")

    def __init__(self, rate: MinDataRate, bridge: IOBridge) -> None:
        self.rate = rate
        self.bridge = bridge
        self.start = time.monotonic()
        self.due = float("inf")
        self.pending: Any = None
        self.expired = False

    def deadline(self, received: int) -> float:
        """The moment by which more than ``received`` bytes must have arrived."""
        return self.start + self.rate.grace_period + received / self.rate.bytes_per_second

    async def wait(self, awaitable: Any, received: int) -> Any:
        if self.expired:
            self.bridge.cancel(awaitable)
            raise RequestTimeoutError()
        if getattr(awaitable, "add_done_callback", None) is None or awaitable.done():
            return await self.bridge.wait(awaitable)  # data already here: nothing to watch
        due = self.deadline(received)
        if due <= time.monotonic():
            self.expired = True
            self.bridge.cancel(awaitable)
            raise RequestTimeoutError()
        self.due = due
        self.pending = awaitable
        waiting = self.bridge.wait(awaitable)
        del awaitable  # Granian holds a cancelled read for a while; tracebacks must not pin this frame to it
        _HEARTBEAT.add(self)
        try:
            return await waiting
        except Exception:
            if self.expired:
                raise RequestTimeoutError() from None
            raise
        finally:
            # The failed task holds the exception, whose traceback holds this frame: a cycle
            # only the cyclic GC would free, and it would keep the Granian read alive with it.
            del waiting
            _HEARTBEAT.discard(self)
            self.pending = None
            self.due = float("inf")

    def expire(self) -> None:
        # Runs on the heartbeat thread: flag, then cancel the pending Granian read.
        self.expired = True
        pending = self.pending
        if pending is not None:
            self.bridge.cancel(pending)

    def close(self) -> None:
        _HEARTBEAT.discard(self)


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------

def parse_query(query_string: str) -> dict[str, list[str]]:
    """Parse a query string like ``urllib.parse.parse_qsl(qs, keep_blank_values=True)``.

    Same result, but only pairs that contain ``%`` or ``+`` pay for unquoting,
    which most query strings never need.
    """
    result: dict[str, list[str]] = {}
    for pair in query_string.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        if "%" in pair or "+" in pair:
            key = unquote_plus(key)
            value = unquote_plus(value)
        bucket = result.get(key)
        if bucket is None:
            result[key] = [value]
        else:
            bucket.append(value)
    return result


class Request:
    """One HTTP request. Lives for the duration of a single dispatch.

    Everything that costs something is lazy: query parsing, the body, the DI
    scope and the cancellation token (which arms Granian's disconnect watch
    only when someone asks for it, like ``HttpContext.RequestAborted``).
    """

    __slots__ = (
        "scope", "proto", "bridge", "app", "route", "path_params", "state",
        "_query", "_body", "_services", "_cts", "_disconnect", "_client_gone", "_completed",
    )

    def __init__(self, scope: Any, proto: Any, bridge: IOBridge, app: Stoop) -> None:
        self.scope = scope
        self.proto = proto
        self.bridge = bridge
        self.app = app
        self.route: Route | None = None
        self.path_params: dict[str, str] = {}
        self.state: dict[str, Any] = {}
        self._query: dict[str, list[str]] | None = None
        self._body: bytes | None = None
        self._services: ServiceScope | None = None
        self._cts: CancellationTokenSource | None = None
        self._disconnect: Any = None
        self._client_gone = False
        self._completed = False

    # -- request line -------------------------------------------------------

    @property
    def method(self) -> str:
        return self.scope.method

    @property
    def path(self) -> str:
        return self.scope.path

    @property
    def query_string(self) -> str:
        return self.scope.query_string

    @property
    def scheme(self) -> str:
        return self.scope.scheme

    @property
    def client(self) -> str:
        return self.scope.client

    @property
    def http_version(self) -> str:
        return self.scope.http_version

    @property
    def headers(self) -> Any:
        """Case-insensitive header mapping (``get``, ``items``, ``in``)."""
        return self.scope.headers

    def header(self, name: str, default: str | None = None) -> str | None:
        return self.scope.headers.get(name.lower(), default)

    @property
    def query(self) -> dict[str, list[str]]:
        query = self._query
        if query is None:
            raw = self.scope.query_string
            query = self._query = parse_query(raw) if raw else {}
        return query

    @property
    def url(self) -> str:
        authority = self.scope.authority or self.headers.get("host", "")
        qs = self.scope.query_string
        return f"{self.scope.scheme}://{authority}{self.scope.path}" + (f"?{qs}" if qs else "")

    # -- body ---------------------------------------------------------------

    @property
    def max_body_size(self) -> int | None:
        """The body size limit in bytes that applies to this request (None: unlimited)."""
        route = self.route
        if route is not None and route.body_limit is not _UNSET:
            return route.body_limit
        return self.app.max_body_size

    @property
    def min_body_rate(self) -> MinDataRate | None:
        """The minimum body data rate that applies to this request (None: no rate enforced)."""
        route = self.route
        if route is not None and route.body_rate is not _UNSET:
            return route.body_rate
        return self.app.min_body_rate

    def _rate_watch(self) -> _BodyRateWatch | None:
        rate = self.min_body_rate
        if rate is None:
            return None
        watch = self.state.get("_rate_watch")
        if watch is None:
            # The clock starts with the first body read, which follows routing and binding immediately.
            watch = self.state["_rate_watch"] = _BodyRateWatch(rate, self.bridge)
        return watch

    @property
    def content_length(self) -> int | None:
        raw = self.scope.headers.get("content-length")
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length header") from None

    async def _check_declared_length(self, limit: int | None) -> int | None:
        declared = self.content_length
        if limit is not None and declared is not None and declared > limit:
            await self._drop_small_body(declared)
            raise PayloadTooLargeError(limit)
        return declared

    async def _drop_small_body(self, declared: int) -> None:
        """Read and discard a small body that is about to be refused with 413.

        Granian closes the connection after a 413. Closing a socket with request data still unread makes the
        operating system send a reset, which can destroy the response before the client reads it (the direct
        host on Windows lost about one 413 in twenty this way). Bodies up to 64 KiB are read first, waiting at
        most a second; larger ones, and clients waiting for ``100 Continue``, get the 413 at once.
        """
        if declared > _DROP_BEFORE_413 or (self.header("expect") or "").lower() == "100-continue":
            return
        awaitable = self.proto()
        try:
            pending = self.bridge.wait(awaitable)
            if isinstance(pending, Task):
                await Task.when_any(pending, Task.delay(_DROP_WAIT))
                if not pending.done():
                    self.bridge.cancel(awaitable)
        except Exception:  # noqa: BLE001 - the 413 goes out regardless
            pass

    async def body(self) -> bytes:
        """The whole request body (buffered once). Raises 413 beyond ``max_body_size``."""
        body = self._body
        if body is None:
            limit = self.max_body_size
            declared = await self._check_declared_length(limit)
            if limit is None or declared is not None:
                # Known length (already checked) or no limit: let Granian read it in one go.
                watch = self._rate_watch() if declared is not None else None
                try:
                    if watch is not None:
                        # The whole body is due by start + grace + length / rate.
                        body = await watch.wait(self.proto(), max(declared - 1, 0))
                    else:
                        body = await self.bridge.wait(self.proto())
                except RequestTimeoutError:
                    raise
                except Exception as error:
                    if self.is_aborted:
                        raise RequestAbortedError("client disconnected while sending the body") from error
                    raise
                finally:
                    if watch is not None:
                        watch.close()
                body = bytes(body)
            else:
                # Chunked / unknown length: count while reading, stop at the limit.
                parts = []
                async for chunk in self._read_chunks(limit):
                    parts.append(chunk)
                body = b"".join(parts)
            self._body = body
        return body

    async def form(self) -> Any:
        """The parsed form (``FormData``) for urlencoded or multipart bodies; 415 otherwise."""
        form = self.state.get("_form")
        if form is None:
            from .forms import parse_form
            form = self.state["_form"] = parse_form(await self.body(), self.scope.headers.get("content-type"))
        return form

    async def json(self, annotation: Any = Any) -> Any:
        return self.app.json.decode(await self.body(), annotation)

    async def stream(self):
        """Iterate the request body in chunks as they arrive (no buffering).

        The ``max_body_size`` limit applies to the running total (413 when exceeded).
        """
        if self._body is not None:
            yield self._body
            return
        limit = self.max_body_size
        await self._check_declared_length(limit)
        async for chunk in self._read_chunks(limit):
            yield chunk

    async def _read_chunks(self, limit: int | None):
        iterator = self.proto.__aiter__()
        watch = self._rate_watch()
        received = 0
        while True:
            try:
                pending = iterator.__anext__()
            except StopAsyncIteration:
                return
            try:
                if watch is not None:
                    chunk = await watch.wait(pending, received)
                else:
                    chunk = await self.bridge.wait(pending)
            except StopAsyncIteration:
                return
            except RequestTimeoutError:
                raise
            except Exception as error:
                if self.is_aborted:
                    raise RequestAbortedError("client disconnected while sending the body") from error
                raise
            if not chunk:
                return
            received += len(chunk)
            if limit is not None and received > limit:
                await self._drop_rest(iterator)
                raise PayloadTooLargeError(limit)
            yield bytes(chunk)

    async def _drop_rest(self, iterator: Any) -> None:
        """Read and discard what's left of a streamed body that went over the limit: up to 64 KiB, for at most a
        second, so the 413 isn't lost to a reset or a client still writing into a closed connection."""
        deadline = time.monotonic() + _DROP_WAIT
        dropped = 0
        try:
            while dropped <= _DROP_BEFORE_413:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                pending = iterator.__anext__()
                waiting = self.bridge.wait(pending)
                if isinstance(waiting, Task):
                    await Task.when_any(waiting, Task.delay(left))
                    if not waiting.done():
                        self.bridge.cancel(pending)
                        return
                    chunk = waiting.result()
                else:
                    chunk = await waiting
                if not chunk:
                    return
                dropped += len(chunk)
        except Exception:  # noqa: BLE001 - end of body, transport errors: the 413 goes out regardless
            return

    # -- services -----------------------------------------------------------

    @property
    def services(self) -> ServiceScope:
        """The request's DI scope, created on first use and disposed after the response."""
        services = self._services
        if services is None:
            services = self._services = self.app.services.create_scope()
        return services

    # -- cancellation -------------------------------------------------------

    @property
    def cancellation_token(self) -> CancellationToken:
        """Cancelled when the client disconnects or the route's timeout elapses."""
        cts = self._cts
        if cts is None:
            cts = self._cts = CancellationTokenSource()
            disconnect = self._disconnect = self.proto.client_disconnect()
            self.bridge.on_complete(disconnect, self._on_disconnect)
        return cts.token

    aborted = cancellation_token  # .NET: HttpContext.RequestAborted

    @property
    def is_aborted(self) -> bool:
        """True once the client has disconnected."""
        return self._client_gone

    @property
    def timed_out(self) -> bool:
        """True when the route timeout (not the client) cancelled the request."""
        cts = self._cts
        return cts is not None and cts.is_cancellation_requested and not self._client_gone

    def _on_disconnect(self) -> None:
        if self._completed:
            return
        self._client_gone = True
        cts = self._cts
        if cts is not None:
            try:
                cts.cancel()
            except Exception:  # noqa: BLE001 - disposed concurrently or a callback failed
                pass

    def _arm_timeout(self, seconds: float) -> None:
        self.cancellation_token  # noqa: B018 - creates the source and the disconnect watch
        assert self._cts is not None
        # Served by flpit's shared timer thread: no task, no thread per request.
        self._cts.cancel_after(seconds)

    def _complete(self) -> None:
        """Release per-request resources (disconnect watch, token source, body rate timer)."""
        self._completed = True
        watch = self.state.get("_rate_watch")
        if watch is not None:
            watch.close()
        disconnect = self._disconnect
        if disconnect is not None:
            self._disconnect = None
            try:
                if not disconnect.done():
                    self.bridge.cancel(disconnect)
            except Exception:  # noqa: BLE001
                pass
        cts = self._cts
        if cts is not None:
            cts.dispose()

    def __repr__(self) -> str:
        return f"<Request {self.method} {self.path}>"


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------

class Response:
    """A complete response. Subclasses override ``send`` for files and streams."""

    __slots__ = ("status_code", "headers", "body")
    media_type: str | None = None

    def __init__(
            self,
            body: bytes | str | None = None,
            status_code: int = 200,
            headers: Mapping[str, str] | HeaderList | None = None,
            media_type: str | None = None,
    ) -> None:
        self.status_code = status_code
        if headers is None:
            header_list: HeaderList = []
        elif isinstance(headers, Mapping):
            header_list = list(headers.items())
        else:
            header_list = list(headers)
        media_type = media_type or self.media_type
        if media_type is not None and body is not None and not any(k.lower() == "content-type" for k, _ in header_list):
            if media_type.startswith("text/") and "charset" not in media_type:
                media_type += "; charset=utf-8"
            header_list.append(("content-type", media_type))
        self.headers = header_list
        self.body = body.encode() if isinstance(body, str) else (body or b"")

    def set_header(self, name: str, value: str) -> None:
        lowered = name.lower()
        self.headers = [(k, v) for k, v in self.headers if k.lower() != lowered]
        self.headers.append((name, value))

    def get_header(self, name: str) -> str | None:
        lowered = name.lower()
        for key, value in self.headers:
            if key.lower() == lowered:
                return value
        return None

    def send(self, request: Request) -> Any:
        """Write the response. Returns an awaitable if writing needs to suspend."""
        if self.body:
            request.proto.response_bytes(self.status_code, self.headers, self.body)
        else:
            request.proto.response_empty(self.status_code, self.headers)
        return None

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.status_code}>"


class JSONResponse(Response):
    __slots__ = ()
    media_type = "application/json"

    def __init__(
            self, content: Any = None, status_code: int = 200,
            headers: Mapping[str, str] | HeaderList | None = None,
            *, encoded: bytes | None = None, codec: Any = None, media_type: str | None = None,
    ) -> None:
        if encoded is None:
            if codec is None:
                from .json import JsonCodec
                codec = _default_codec()
                assert isinstance(codec, JsonCodec)
            encoded = codec.encode(content)
        super().__init__(encoded, status_code, headers, media_type)


_codec: Any = None


def _default_codec() -> Any:
    global _codec
    if _codec is None:
        from .json import JsonCodec
        _codec = JsonCodec()
    return _codec


class PlainTextResponse(Response):
    __slots__ = ()
    media_type = "text/plain"


class HTMLResponse(Response):
    __slots__ = ()
    media_type = "text/html"


class RedirectResponse(Response):
    __slots__ = ()

    def __init__(self, url: str, status_code: int = 307, headers: Mapping[str, str] | None = None) -> None:
        super().__init__(None, status_code, headers)
        self.headers.append(("location", url))


def content_disposition(filename: str, disposition: str = "attachment") -> str:
    """``attachment; filename="..."`` with the name made safe for a header (RFC 6266), like ASP.NET Core.

    Quotes and backslashes are escaped; characters a quoted string can't carry (non-ASCII, control characters such
    as CR/LF) become ``_`` there, and the exact name goes into ``filename*`` as percent-encoded UTF-8.
    """
    fallback = "".join(c if " " <= c <= "~" else "_" for c in filename).replace("\\", "\\\\").replace('"', '\\"')
    value = f'{disposition}; filename="{fallback}"'
    if any(not " " <= c <= "~" for c in filename):
        value += f"; filename*=UTF-8''{quote(filename, safe='')}"
    return value


class FileResponse(Response):
    """Served by Granian from disk (zero-copy on the Rust side)."""

    __slots__ = ("path",)

    def __init__(
            self, path: str | os.PathLike[str], status_code: int = 200,
            headers: Mapping[str, str] | None = None, media_type: str | None = None,
            filename: str | None = None,
    ) -> None:
        self.path = os.fspath(path)
        media_type = media_type or mimetypes.guess_type(self.path)[0] or "application/octet-stream"
        super().__init__(None, status_code, headers)
        self.headers.append(("content-type", media_type))
        if filename:
            self.headers.append(("content-disposition", content_disposition(filename)))

    def send(self, request: Request) -> Any:
        request.proto.response_file(self.status_code, self.headers, self.path)
        return None


class StreamingResponse(Response):
    """Streams chunks from a sync iterable, an async iterable or an ``AsyncFlpIt``.

    Iteration stops early when the client disconnects.
    """

    __slots__ = ("content",)

    def __init__(
            self, content: Iterable[bytes | str] | AsyncIterable[bytes | str],
            status_code: int = 200, headers: Mapping[str, str] | HeaderList | None = None,
            media_type: str | None = "application/octet-stream",
    ) -> None:
        super().__init__(None, status_code, headers)
        if media_type and self.get_header("content-type") is None:
            self.headers.append(("content-type", media_type))
        self.content = content

    def encode_chunk(self, chunk: Any) -> bytes:
        return chunk.encode() if isinstance(chunk, str) else bytes(chunk)

    def send(self, request: Request) -> Any:
        return self._stream(request)

    async def _stream(self, request: Request) -> None:
        owner = OWNER
        if owner is None:
            transport = request.proto.response_stream(self.status_code, self.headers)
        else:
            created, holder = owner.create(request.proto.response_stream, self.status_code, self.headers)
            await created
            transport = holder.pop()
            del holder
        try:
            await self._pump(request, transport)
        finally:
            del transport  # freeing the transport is what ends the response body
            if owner is not None:
                owner.release()

    async def _pump(self, request: Request, transport: Any) -> None:
        bridge = request.bridge
        token = request.cancellation_token
        content = self.content
        encode = self.encode_chunk
        try:
            if hasattr(content, "__aiter__"):
                iterator = content.__aiter__()
                while not token.is_cancellation_requested:
                    try:
                        chunk = await iterator.__anext__()
                    except StopAsyncIteration:
                        break
                    await bridge.wait(transport.send_bytes(encode(chunk)))
            else:
                for chunk in content:  # type: ignore[union-attr]
                    if token.is_cancellation_requested:
                        break
                    await bridge.wait(transport.send_bytes(encode(chunk)))
        except Exception:
            if not request.is_aborted:
                raise
        finally:
            closer = getattr(content, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001
                    pass
            elif hasattr(content, "close") and inspect.isgenerator(content):
                content.close()


class ServerSentEvent:
    __slots__ = ("data", "event", "id", "retry")

    def __init__(self, data: Any, event: str | None = None, id: str | None = None, retry: int | None = None) -> None:
        self.data = data
        self.event = event
        self.id = id
        self.retry = retry


class EventStreamResponse(StreamingResponse):
    """``text/event-stream`` (.NET 10 ``TypedResults.ServerSentEvents``).

    Items may be strings, ``ServerSentEvent`` instances or any JSON-serialisable
    value (dataclasses use flpit.json).
    """

    __slots__ = ("_codec",)

    def __init__(self, content: Any, status_code: int = 200, headers: Mapping[str, str] | None = None,
                 codec: Any = None) -> None:
        super().__init__(content, status_code, headers, media_type="text/event-stream")
        self.set_header("cache-control", "no-cache")
        self._codec = codec

    def encode_chunk(self, chunk: Any) -> bytes:
        event = chunk if isinstance(chunk, ServerSentEvent) else ServerSentEvent(chunk)
        data = event.data
        if not isinstance(data, (str, bytes)):
            data = (self._codec or _default_codec()).encode(data)
        if isinstance(data, bytes):
            data = data.decode()
        lines = []
        if event.event:
            lines.append(f"event: {event.event}")
        if event.id:
            lines.append(f"id: {event.id}")
        if event.retry is not None:
            lines.append(f"retry: {event.retry}")
        lines.extend(f"data: {line}" for line in data.split("\n"))
        return ("\n".join(lines) + "\n\n").encode()


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

#: RFC 9110 sections of the status codes it defines, used as the default problem ``type`` (as ASP.NET Core does).
_RFC9110_SECTIONS: dict[int, str] = {
    **{status: f"15.5.{index}" for index, status in enumerate(
        (400, 401, 402, 403, 404, 405, 406, 407, 408, 409, 410, 411, 412, 413, 414, 415, 416, 417), start=1)},
    421: "15.5.20", 422: "15.5.21", 426: "15.5.22",  # 418 (15.5.19) is reserved and unused
    **{status: f"15.6.{index}" for index, status in enumerate((500, 501, 502, 503, 504, 505), start=1)},
}


def problem_type(status: int) -> str:
    """The default problem ``type``: the status code's RFC 9110 section, or ``about:blank`` (RFC 9457 §4.2.1)."""
    section = _RFC9110_SECTIONS.get(status)
    return f"https://tools.ietf.org/html/rfc9110#section-{section}" if section else "about:blank"


class ProblemDetails(dict[str, Any]):
    """RFC 9457 problem details (``application/problem+json``).

    ``type`` defaults to the status code's RFC 9110 section (``about:blank`` for codes RFC 9110 doesn't define),
    like ASP.NET Core's problem details defaults.
    """

    def __init__(
            self, status: int, title: str | None = None, detail: Any = None,
            type: str | None = None, instance: str | None = None, **extensions: Any,
    ) -> None:
        super().__init__()
        self["type"] = type if type is not None else problem_type(status)
        self["title"] = title or _phrase(status)
        self["status"] = status
        if detail is not None:
            self["detail"] = detail
        if instance is not None:
            self["instance"] = instance
        self.update(extensions)

    def to_response(self, headers: Mapping[str, str] | HeaderList | None = None, codec: Any = None) -> Response:
        return JSONResponse(dict(self), self["status"], headers, codec=codec, media_type="application/problem+json")


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Client Closed Request" if status == 499 else "Error"


class HTTPException(Exception):
    """Raise to short-circuit with an HTTP error (rendered as problem details)."""

    def __init__(
            self, status_code: int, detail: Any = None, headers: Mapping[str, str] | None = None,
            **extensions: Any,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        self.headers = dict(headers or {})
        self.extensions = extensions
        super().__init__(f"{status_code}: {detail if detail is not None else _phrase(status_code)}")

    def to_problem(self) -> ProblemDetails:
        return ProblemDetails(self.status_code, detail=self.detail, **self.extensions)


# A body refused with 413 is read and dropped first when it's at most this large (or, streamed, this much more),
# waiting at most _DROP_WAIT seconds (see Request._drop_small_body and Request._drop_rest).
_DROP_BEFORE_413 = 64 * 1024
_DROP_WAIT = 1.0


class PayloadTooLargeError(HTTPException):
    """The request body exceeds the applicable ``max_body_size`` (413)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(413, f"Request body exceeds the limit of {limit} bytes", headers={"connection": "close"},
                         limit=limit)


class RequestTimeoutError(HTTPException):
    """The request body arrived slower than the applicable ``min_body_rate`` (408)."""

    def __init__(self) -> None:
        super().__init__(408, "The request body was not received fast enough", headers={"connection": "close"})


class Results:
    """Typed result helpers (.NET minimal API ``Results``)."""

    @staticmethod
    def ok(value: Any = None) -> Response:
        return JSONResponse(value)

    @staticmethod
    def json(value: Any, status_code: int = 200) -> Response:
        return JSONResponse(value, status_code)

    @staticmethod
    def created(location: str, value: Any = None) -> Response:
        return JSONResponse(value, 201, {"location": location}) if value is not None \
            else Response(None, 201, {"location": location})

    @staticmethod
    def accepted(location: str | None = None, value: Any = None) -> Response:
        headers = {"location": location} if location else None
        return JSONResponse(value, 202, headers) if value is not None else Response(None, 202, headers)

    @staticmethod
    def no_content() -> Response:
        return Response(None, 204)

    @staticmethod
    def text(content: str, status_code: int = 200) -> Response:
        return PlainTextResponse(content, status_code)

    @staticmethod
    def not_found(detail: Any = None) -> Response:
        return ProblemDetails(404, detail=detail).to_response()

    @staticmethod
    def bad_request(detail: Any = None) -> Response:
        return ProblemDetails(400, detail=detail).to_response()

    @staticmethod
    def conflict(detail: Any = None) -> Response:
        return ProblemDetails(409, detail=detail).to_response()

    @staticmethod
    def unauthorized() -> Response:
        return ProblemDetails(401).to_response()

    @staticmethod
    def forbidden() -> Response:
        return ProblemDetails(403).to_response()

    @staticmethod
    def problem(status: int = 500, detail: Any = None, title: str | None = None, **extensions: Any) -> Response:
        return ProblemDetails(status, title, detail, **extensions).to_response()

    @staticmethod
    def redirect(url: str, permanent: bool = False) -> Response:
        return RedirectResponse(url, 308 if permanent else 307)

    @staticmethod
    def file(path: str, media_type: str | None = None, filename: str | None = None) -> Response:
        return FileResponse(path, media_type=media_type, filename=filename)

    @staticmethod
    def stream(content: Any, media_type: str = "application/octet-stream") -> Response:
        return StreamingResponse(content, media_type=media_type)

    @staticmethod
    def server_sent_events(content: Any) -> Response:
        return EventStreamResponse(content)

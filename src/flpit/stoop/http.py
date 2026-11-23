"""Request, responses, HTTP errors and problem details."""
from __future__ import annotations

import inspect
import mimetypes
import os
from collections.abc import AsyncIterable, Iterable, Mapping
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_plus

from flpit.task import CancellationToken, CancellationTokenSource

from ._io import IOBridge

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
    def content_length(self) -> int | None:
        raw = self.scope.headers.get("content-length")
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length header") from None

    def _check_declared_length(self, limit: int | None) -> int | None:
        declared = self.content_length
        if limit is not None and declared is not None and declared > limit:
            raise PayloadTooLargeError(limit)
        return declared

    async def body(self) -> bytes:
        """The whole request body (buffered once). Raises 413 beyond ``max_body_size``."""
        body = self._body
        if body is None:
            limit = self.max_body_size
            declared = self._check_declared_length(limit)
            if limit is None or declared is not None:
                # Known length (already checked) or no limit: let Granian read it in one go.
                try:
                    body = await self.bridge.wait(self.proto())
                except Exception as error:
                    if self.is_aborted:
                        raise RequestAbortedError("client disconnected while sending the body") from error
                    raise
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
        self._check_declared_length(limit)
        async for chunk in self._read_chunks(limit):
            yield chunk

    async def _read_chunks(self, limit: int | None):
        iterator = self.proto.__aiter__()
        received = 0
        while True:
            try:
                pending = iterator.__anext__()
            except StopAsyncIteration:
                return
            try:
                chunk = await self.bridge.wait(pending)
            except StopAsyncIteration:
                return
            except Exception as error:
                if self.is_aborted:
                    raise RequestAbortedError("client disconnected while sending the body") from error
                raise
            if not chunk:
                return
            received += len(chunk)
            if limit is not None and received > limit:
                raise PayloadTooLargeError(limit)
            yield bytes(chunk)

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
        """Release per-request resources (disconnect watch, token source)."""
        self._completed = True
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
            self.headers.append(("content-disposition", f'attachment; filename="{filename}"'))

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
        transport = request.proto.response_stream(self.status_code, self.headers)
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

class ProblemDetails(dict[str, Any]):
    """RFC 9457 problem details (``application/problem+json``)."""

    def __init__(
            self, status: int, title: str | None = None, detail: Any = None,
            type: str = "about:blank", instance: str | None = None, **extensions: Any,
    ) -> None:
        super().__init__()
        self["type"] = type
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


class PayloadTooLargeError(HTTPException):
    """The request body exceeds the applicable ``max_body_size`` (413)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(413, f"Request body exceeds the limit of {limit} bytes", headers={"connection": "close"},
                         limit=limit)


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

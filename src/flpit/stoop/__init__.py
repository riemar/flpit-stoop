"""stoop: a FastAPI-style web framework on the flpit Task runtime, served by Granian.

A *stoop* is the falcon's high-speed dive: Granian's Rust runtime hands each
request straight to flpit's thread pool (the Kestrel execution model), with no
asyncio event loop in between.
"""
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _version

from flpit.task import CancellationToken, OperationCanceledError, Task

from .app import Stoop
from .binding import RequestValidationError
from .di import (
    FromKeyedServices,
    Invocation,
    Lifetime,
    ServiceCollection,
    ServiceProvider,
    ServiceScope,
)
from .forms import FormData, UploadFile
from .hosting import BackgroundService, HealthCheckResult, HealthStatus
from .http import (
    DEFAULT_MAX_BODY_SIZE,
    DEFAULT_MIN_BODY_RATE,
    UNLIMITED,
    EventStreamResponse,
    FileResponse,
    HTMLResponse,
    HTTPException,
    JSONResponse,
    MinDataRate,
    PayloadTooLargeError,
    PlainTextResponse,
    ProblemDetails,
    RedirectResponse,
    Request,
    RequestTimeoutError,
    Response,
    Results,
    ServerSentEvent,
    StreamingResponse,
)
from .middleware import ConcurrencyLimiter, CORSMiddleware, ServerTimingMiddleware
from .params import Body, Cookie, File, Form, FromServices, Header, Path, Query
from .routing import Router
from .websocket import WebSocket, WebSocketDisconnect

try:
    __version__ = _version("flpit-stoop")
except PackageNotFoundError:  # running from a source tree without installation
    __version__ = "0.0.0"

__all__ = [
    "Stoop",
    "Router",
    "Request",
    "Response",
    "JSONResponse",
    "PlainTextResponse",
    "HTMLResponse",
    "RedirectResponse",
    "FileResponse",
    "StreamingResponse",
    "EventStreamResponse",
    "ServerSentEvent",
    "Results",
    "HTTPException",
    "PayloadTooLargeError",
    "UNLIMITED",
    "DEFAULT_MAX_BODY_SIZE",
    "MinDataRate",
    "DEFAULT_MIN_BODY_RATE",
    "RequestTimeoutError",
    "ProblemDetails",
    "RequestValidationError",
    "Path",
    "Query",
    "Header",
    "Cookie",
    "Body",
    "Form",
    "File",
    "UploadFile",
    "FormData",
    "FromServices",
    "FromKeyedServices",
    "ServiceCollection",
    "ServiceProvider",
    "ServiceScope",
    "Lifetime",
    "Invocation",
    "WebSocket",
    "WebSocketDisconnect",
    "BackgroundService",
    "HealthCheckResult",
    "HealthStatus",
    "CORSMiddleware",
    "ConcurrencyLimiter",
    "ServerTimingMiddleware",
    "CancellationToken",
    "OperationCanceledError",
    "Task",
]

"""stoop: a FastAPI-style web framework on the flpit Task runtime, served by Granian.

A *stoop* is the falcon's high-speed dive: Granian's Rust runtime hands each
request straight to flpit's thread pool (the Kestrel execution model), with no
asyncio event loop in between.
"""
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
from .hosting import BackgroundService, HealthCheckResult, HealthStatus
from .http import (
    EventStreamResponse,
    FileResponse,
    HTMLResponse,
    HTTPException,
    JSONResponse,
    PlainTextResponse,
    ProblemDetails,
    RedirectResponse,
    Request,
    Response,
    Results,
    ServerSentEvent,
    StreamingResponse,
)
from .middleware import ConcurrencyLimiter, CORSMiddleware, ServerTimingMiddleware
from .params import Body, Cookie, FromServices, Header, Path, Query
from .routing import Router
from .websocket import WebSocket, WebSocketDisconnect

__version__ = "0.1.0"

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
    "ProblemDetails",
    "RequestValidationError",
    "Path",
    "Query",
    "Header",
    "Cookie",
    "Body",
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

"""Middleware: ``async def mw(request, call_next) -> Response``.

Application middleware wraps routing (it also sees 404/405 and CORS preflights);
route/group middleware wraps a single endpoint. A middleware *class* passed to
``add_middleware`` is constructed at startup through the DI container
(constructor injection, like ASP.NET Core convention-based middleware) and
must define ``async def __call__(self, request, call_next)``.
"""
from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from flpit.threading import SemaphoreSlim

from .http import ProblemDetails, Request, Response

__all__ = [
    "CallNext",
    "Middleware",
    "CORSMiddleware",
    "ConcurrencyLimiter",
    "ServerTimingMiddleware",
]

type CallNext = Callable[[Request], Awaitable[Response]]
type Middleware = Callable[[Request, CallNext], Awaitable[Response]]


class CORSMiddleware:
    """Cross-origin resource sharing, including preflight handling."""

    def __init__(
            self,
            allow_origins: Sequence[str] = ("*",),
            allow_methods: Sequence[str] = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"),
            allow_headers: Sequence[str] = ("*",),
            allow_credentials: bool = False,
            expose_headers: Sequence[str] = (),
            max_age: int = 600,
    ) -> None:
        self.any_origin = "*" in allow_origins
        self.origins = frozenset(allow_origins)
        self.allow_methods = ", ".join(allow_methods)
        self.allow_headers = ", ".join(allow_headers)
        self.allow_credentials = allow_credentials
        self.expose_headers = ", ".join(expose_headers)
        self.max_age = str(max_age)

    def _origin_allowed(self, origin: str) -> bool:
        return self.any_origin or origin in self.origins

    def _apply(self, response: Response, origin: str) -> None:
        response.set_header(
            "access-control-allow-origin", "*" if self.any_origin and not self.allow_credentials else origin
        )
        if not self.any_origin or self.allow_credentials:
            response.set_header("vary", "Origin")
        if self.allow_credentials:
            response.set_header("access-control-allow-credentials", "true")
        if self.expose_headers:
            response.set_header("access-control-expose-headers", self.expose_headers)

    async def __call__(self, request: Request, call_next: CallNext) -> Response:
        origin = request.headers.get("origin")
        if origin is None:
            return await call_next(request)
        if request.method == "OPTIONS" and request.headers.get("access-control-request-method"):
            if not self._origin_allowed(origin):
                return Response(None, 400)
            response = Response(None, 204)
            self._apply(response, origin)
            response.set_header("access-control-allow-methods", self.allow_methods)
            requested = request.headers.get("access-control-request-headers")
            allow_headers = requested if self.allow_headers == "*" and requested else self.allow_headers
            response.set_header("access-control-allow-headers", allow_headers)
            response.set_header("access-control-max-age", self.max_age)
            return response
        response = await call_next(request)
        if self._origin_allowed(origin):
            self._apply(response, origin)
        return response


class ConcurrencyLimiter:
    """Bound the number of requests executing at once (ASP.NET ``ConcurrencyLimiter``).

    Up to ``max_concurrent`` requests run; further requests wait (FIFO, on a flpit
    ``SemaphoreSlim``, without blocking a worker) for at most ``queue_timeout``
    seconds and are rejected with 503 afterwards. A waiting request whose
    client disconnects leaves the queue immediately.
    """

    def __init__(self, max_concurrent: int, queue_timeout: float = 0.0, retry_after: int | None = 1) -> None:
        self.semaphore = SemaphoreSlim(max_concurrent, max_concurrent)
        self.queue_timeout = queue_timeout
        self.retry_after = retry_after

    async def __call__(self, request: Request, call_next: CallNext) -> Response:
        entered = await self.semaphore.wait_async(self.queue_timeout, request.cancellation_token)
        if not entered:
            headers = {"retry-after": str(self.retry_after)} if self.retry_after is not None else None
            return ProblemDetails(503, detail="Server is busy").to_response(headers)
        try:
            return await call_next(request)
        finally:
            self.semaphore.release()


class ServerTimingMiddleware:
    """Adds a ``Server-Timing: app;dur=<ms>`` header."""

    async def __call__(self, request: Request, call_next: CallNext) -> Response:
        started = time.perf_counter()
        response = await call_next(request)
        response.set_header("server-timing", f"app;dur={(time.perf_counter() - started) * 1000:.3f}")
        return response


def resolve_middleware(items: Sequence[Any], provider: Any) -> list[Middleware]:
    """Instantiate middleware classes (through DI) and normalise everything to callables."""
    resolved: list[Middleware] = []
    for item in items:
        if isinstance(item, tuple):
            cls, kwargs = item
            resolved.append(provider.create_instance(cls, **kwargs))
        elif isinstance(item, type):
            resolved.append(provider.create_instance(item))
        else:
            resolved.append(item)
    return resolved


def time_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000

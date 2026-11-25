"""The application: routing, binding, middleware, errors, lifecycle and dispatch.

Execution model (Kestrel-like)
------------------------------
Granian's Rust runtime owns sockets and HTTP parsing. Each request is handed
to a flpit pool worker, where ``_entry`` runs:

* **fast path** – a synchronous endpoint without a body or middleware is
  matched, bound, executed, serialised and written straight back to Granian
  on the same worker, without creating a coroutine;
* **async path** – everything else returns a coroutine from ``_entry``; flpit
  drives it as the same task on the same worker, resuming on any worker after
  each ``await``.

Responses are written from the worker directly into Granian's response
channel (``RSGIHTTPProtocol.response_*`` are thread-safe Rust calls), so no
thread hop is needed to send a response.
"""
from __future__ import annotations

import inspect
import logging
import traceback
from collections.abc import Callable, Sequence
from functools import reduce
from typing import Any

from flpit.json import JsonSerializerOptions
from flpit.task import (
    CancellationTokenSource,
    OperationCanceledError,
    Task,
    TaskContinuationOptions,
)

from ._io import DIRECT, IOBridge, LoopBridge
from .binding import RequestValidationError, compile_endpoint
from .di import ServiceCollection, ServiceProvider
from .hosting import HealthStatus, run_health_checks
from .http import (
    DEFAULT_MAX_BODY_SIZE,
    DEFAULT_MIN_BODY_RATE,
    HTTPException,
    JSONResponse,
    MinDataRate,
    ProblemDetails,
    Request,
    RequestAbortedError,
    Response,
)
from .json import JsonCodec
from .middleware import resolve_middleware
from .routing import Route, Router, RouteTable, WebSocketRoute, allowed_methods
from .websocket import WebSocket, WebSocketDisconnect

__all__ = ["Stoop"]

_LOG = logging.getLogger("flpit.stoop")

_JSON_CT = "application/json"


def _json_response(body: bytes, status: int) -> Response:
    # Hot path: bypass Response.__init__ header normalisation.
    response = Response.__new__(Response)
    response.status_code = status
    response.headers = [("content-type", _JSON_CT)]
    response.body = body
    return response


class Stoop(Router):
    """A FastAPI-style application running on the flpit Task runtime."""

    def __init__(
            self,
            *,
            title: str = "Stoop",
            version: str = "0.1.0",
            description: str | None = None,
            services: ServiceCollection | None = None,
            json_options: JsonSerializerOptions | None = None,
            debug: bool = False,
            openapi_url: str | None = "/openapi.json",
            docs_url: str | None = "/docs",
            default_timeout: float | None = None,
            shutdown_timeout: float = 10.0,
            max_body_size: int | None = DEFAULT_MAX_BODY_SIZE,
            min_body_rate: MinDataRate | None = DEFAULT_MIN_BODY_RATE,
    ) -> None:
        super().__init__(timeout=default_timeout)
        self.title = title
        self.version = version
        self.description = description
        self.debug = debug
        self.openapi_url = openapi_url
        self.docs_url = docs_url
        self.shutdown_timeout = shutdown_timeout
        # Bytes; None (UNLIMITED) disables the limit. Routes and groups can override it.
        self.max_body_size = max_body_size
        # Slow-client protection for request bodies; None disables it. Routes and groups can override it.
        self.min_body_rate = min_body_rate
        self.service_collection = services if services is not None else ServiceCollection()
        self.json = JsonCodec(json_options)
        self.state: dict[str, Any] = {}
        self._services: ServiceProvider | None = None
        self._app_middleware: list[Any] = []
        self._exception_handlers: dict[type[BaseException], Callable[..., Any]] = {}
        self._on_startup: list[Callable[..., Any]] = []
        self._on_shutdown: list[Callable[..., Any]] = []
        self._hosted: list[Any] = []
        self._hosted_instances: list[Any] = []
        self._health_checks: dict[str, Callable[..., Any]] = {}
        self._table: RouteTable | None = None
        self._pipeline: Callable[[Request], Any] | None = None
        self._started = False
        self._loop_bridge: IOBridge = DIRECT

    # -- configuration ------------------------------------------------------

    @property
    def services(self) -> ServiceProvider:
        if self._services is None:
            raise RuntimeError("services are available after startup()")
        return self._services

    @property
    def started(self) -> bool:
        return self._started

    def add_middleware(self, middleware: Any, **options: Any) -> None:
        """Add application middleware (outermost first). Classes are built through DI at startup."""
        self._ensure_not_started()
        self._app_middleware.append((middleware, options) if options else middleware)

    def middleware(self, function: Callable[..., Any]) -> Callable[..., Any]:
        """Decorator form of ``add_middleware`` for ``async def mw(request, call_next)``."""
        self.add_middleware(function)
        return function

    def exception_handler(self, exc_type: type[BaseException]) -> Callable[[Any], Any]:
        """Register ``handler(request, exc) -> Response`` (sync or async) for ``exc_type`` and subclasses."""
        def decorator(handler: Callable[..., Any]) -> Callable[..., Any]:
            self._exception_handlers[exc_type] = handler
            return handler
        return decorator

    def on_startup(self, function: Callable[..., Any]) -> Callable[..., Any]:
        self._on_startup.append(function)
        return function

    def on_shutdown(self, function: Callable[..., Any]) -> Callable[..., Any]:
        self._on_shutdown.append(function)
        return function

    def add_hosted_service(self, service: Any) -> None:
        """Register a hosted service class (constructed through DI) or instance."""
        self._ensure_not_started()
        self._hosted.append(service)

    def add_health_check(self, name: str, check: Callable[..., Any]) -> None:
        self._health_checks[name] = check

    def map_health_checks(self, path: str = "/healthz", *, timeout: float | None = None) -> None:
        """Expose the registered health checks; 503 when any is unhealthy."""
        async def health(request: Request) -> Response:
            report = await run_health_checks(self._health_checks, request.cancellation_token, timeout)
            status = 503 if report.status is HealthStatus.UNHEALTHY else 200
            return JSONResponse(
                {"status": report.status.value, "totalDurationMs": report.total_duration_ms,
                 "entries": report.entries},
                status, codec=self.json,
            )
        self.add_route(path, health, ("GET",), include_in_schema=False, name="health")

    def _ensure_not_started(self) -> None:
        if self._started:
            raise RuntimeError("the application has already started")

    # -- lifecycle ----------------------------------------------------------

    def startup(self) -> None:
        """Build the container, compile routes and run startup hooks and hosted services. Idempotent."""
        if self._started:
            return
        collection = self.service_collection
        collection.try_add(_instance_descriptor(Stoop, self))
        collection.try_add(_instance_descriptor(JsonCodec, self.json))
        for hosted in self._hosted:
            if isinstance(hosted, type) and hosted not in collection:
                collection.add_singleton(hosted)
        self._services = provider = collection.build_provider(validate=True)
        per_loop_services = provider.per_loop_services()
        if per_loop_services:
            from flpit import asyncio_bridge

            # Loop[T] parameters of @asyncio_task functions receive the container's instances.
            for service_type, accessor in per_loop_services.items():
                asyncio_bridge.provide(service_type, accessor)

        if self.openapi_url and not any(r.name == "openapi" for r in self.routes):
            from .openapi import add_openapi_routes
            add_openapi_routes(self)

        for route in self.routes:
            self._compile(route, provider)
        self._table = RouteTable(self.routes)
        middleware = resolve_middleware(self._app_middleware, provider)
        self._pipeline = _compose(middleware, self._dispatch_matched) if middleware else None

        for hook in self._on_startup:
            _run_blocking(hook)
        for hosted in self._hosted:
            instance = provider.get(hosted) if isinstance(hosted, type) else hosted
            _run_blocking(instance.start, CancellationTokenSource().token)
            self._hosted_instances.append(instance)
        self._started = True
        _LOG.debug("stoop application started with %d routes", len(self.routes))

    def shutdown(self) -> None:
        if not self._started:
            return
        self._started = False
        with CancellationTokenSource() as cts:
            cts.cancel_after(self.shutdown_timeout)
            for instance in reversed(self._hosted_instances):
                try:
                    _run_blocking(instance.stop, cts.token)
                except Exception:  # noqa: BLE001
                    _LOG.exception("error stopping hosted service %r", instance)
        self._hosted_instances.clear()
        for hook in self._on_shutdown:
            try:
                _run_blocking(hook)
            except Exception:  # noqa: BLE001
                _LOG.exception("error in shutdown hook %r", hook)
        if self._services is not None:
            try:
                _run_blocking(self._services.aclose)
            except Exception:  # noqa: BLE001
                _LOG.exception("error disposing services")

    def _compile(self, route: Route | WebSocketRoute, provider: ServiceProvider) -> None:
        is_ws = isinstance(route, WebSocketRoute)
        route.plan = plan = compile_endpoint(
            route.endpoint, route.param_names, provider, self.json,
            response_model=None if is_ws else route.response_model, websocket=is_ws,
        )
        middleware = resolve_middleware(route.middleware, provider)
        if is_ws:
            return
        if route.status_code is None:
            route.status_code = 200
        route.body_limit = route.max_body_size
        route.body_rate = route.min_body_rate
        route.fast = not plan.is_async and not plan.needs_body and not middleware
        route.pipeline = _compose(middleware, self._make_endpoint_call(route))

    def _make_endpoint_call(self, route: Route) -> Callable[[Request], Any]:
        plan = route.plan
        assert plan is not None
        endpoint = plan.endpoint
        bind = plan.bind
        to_response = self._to_response

        if plan.is_async:
            async def call_async(request: Request) -> Response:
                if plan.needs_form:
                    await request.form()
                elif plan.needs_body:
                    await request.body()
                return to_response(await endpoint(**bind(request)), route)
            return call_async

        async def call_sync(request: Request) -> Response:
            if plan.needs_form:
                await request.form()
            elif plan.needs_body:
                await request.body()
            # Blocking work runs right here on the pool worker (.NET model).
            return to_response(endpoint(**bind(request)), route)
        return call_sync

    # -- results ------------------------------------------------------------

    def _to_response(self, result: Any, route: Route) -> Response:
        if isinstance(result, Response):
            return result
        status = route.status_code or 200
        if result is None and status in (204, 304):
            return Response(None, status)
        return _json_response(route.plan.encode(result), status)  # type: ignore[union-attr]

    def _not_matched(self, request: Request, table: dict[str, Any] | None) -> Response:
        if table is None or not allowed_methods(table):
            return ProblemDetails(404, detail=f"No route matches {request.path}").to_response(codec=self.json)
        allow = ", ".join(allowed_methods(table))
        return ProblemDetails(405, detail=f"Method {request.method} not allowed").to_response(
            {"allow": allow}, codec=self.json
        )

    # -- errors -------------------------------------------------------------

    def _handler_for(self, error: BaseException) -> Callable[..., Any] | None:
        handlers = self._exception_handlers
        if not handlers:
            return None
        for klass in type(error).__mro__:
            handler = handlers.get(klass)
            if handler is not None:
                return handler
        return None

    def _default_error_response(self, request: Request, error: BaseException) -> Response:
        if isinstance(error, HTTPException):
            return error.to_problem().to_response(error.headers or None, codec=self.json)
        if isinstance(error, OperationCanceledError):
            if request.timed_out:
                return ProblemDetails(504, detail="The request timed out").to_response(codec=self.json)
            if request.is_aborted:
                return Response(None, 499)
        if isinstance(error, RequestAbortedError):
            return Response(None, 499)
        _LOG.error("unhandled error in %s %s", request.method, request.path,
                   exc_info=(type(error), error, error.__traceback__))
        detail = "".join(traceback.format_exception(error)) if self.debug else None
        return ProblemDetails(500, detail=detail).to_response(codec=self.json)

    def _error_response(self, request: Request, error: BaseException) -> Any:
        """Response for ``error``: a Response, or an awaitable of one (async handler)."""
        handler = self._handler_for(error)
        if handler is not None:
            try:
                return handler(request, error)
            except Exception as handler_error:  # noqa: BLE001
                return self._default_error_response(request, handler_error)
        return self._default_error_response(request, error)

    # -- dispatch -----------------------------------------------------------

    def _match(self, scope: Any) -> tuple[Any, dict[str, str], bool]:
        """Match the route; also report whether the request can complete synchronously."""
        table, params = self._table.match(scope.path)  # type: ignore[union-attr]
        if self._pipeline is not None:
            return table, params, False
        if table is None:
            return table, params, True
        route = table.get(scope.method)
        if route is None:
            return table, params, scope.method != "HEAD" or "_HEAD" not in table or table["_HEAD"].fast
        return table, params, route.fast

    def _entry(self, scope: Any, proto: Any, bridge: IOBridge, matched: Any = None) -> Any:
        """Handle one HTTP request on a pool worker. Returns None or a coroutine to drive."""
        if matched is None:
            table, params = self._table.match(scope.path)  # type: ignore[union-attr]
        else:
            table, params = matched[0], matched[1]
        request = Request(scope, proto, bridge, self)
        request.path_params = params
        route = None
        if table is not None:
            method = scope.method
            route = table.get(method)
            if route is None and method == "HEAD":
                route = table.get("_HEAD")
        request.route = route
        if self._pipeline is not None:
            request.state["_table"] = table
            return self._run_app_pipeline(request)
        if route is None:
            return self._send_sync(request, self._not_matched(request, table))
        if not route.fast:
            return self._run_route(request, route)

        # Fast path: synchronous endpoint, no body, no middleware.
        plan = route.plan
        try:
            if route.timeout is not None:
                request._arm_timeout(route.timeout)
            result = plan.endpoint(**plan.bind(request))  # type: ignore[union-attr]
            response = result if isinstance(result, Response) else self._to_response(result, route)
        except BaseException as error:  # noqa: BLE001
            response = self._error_response(request, error)
            if inspect.isawaitable(response):
                return self._await_and_send(request, response)
        return self._send_sync(request, response)

    def _send_sync(self, request: Request, response: Response) -> Any:
        try:
            pending = response.send(request)
        except BaseException:  # noqa: BLE001
            self._cleanup_sync(request)
            raise
        if pending is not None:
            return self._finish_send(request, pending)
        self._cleanup_sync(request)
        return None

    def _cleanup_sync(self, request: Request) -> None:
        request._complete()
        services = request._services
        if services is not None:
            try:
                services.close()
            except Exception:  # noqa: BLE001
                _LOG.exception("error disposing request services")

    async def _cleanup(self, request: Request) -> None:
        request._complete()
        services = request._services
        if services is not None:
            try:
                await services.aclose()
            except Exception:  # noqa: BLE001
                _LOG.exception("error disposing request services")

    async def _finish_send(self, request: Request, pending: Any) -> None:
        try:
            await pending
        except Exception as error:  # noqa: BLE001
            if not request.is_aborted:
                _LOG.error("error while streaming response", exc_info=error)
        finally:
            await self._cleanup(request)

    async def _await_and_send(self, request: Request, response: Any) -> None:
        try:
            response = await response
        except BaseException as error:  # noqa: BLE001
            response = self._default_error_response(request, error)
        await self._send(request, response)

    async def _send(self, request: Request, response: Response) -> None:
        try:
            pending = response.send(request)
            if pending is not None:
                await pending
        except Exception as error:  # noqa: BLE001
            if not request.is_aborted:
                _LOG.error("error while sending response", exc_info=error)
        finally:
            await self._cleanup(request)

    async def _invoke_route(self, request: Request, route: Route) -> Response:
        if route.timeout is not None:
            request._arm_timeout(route.timeout)
        try:
            return await route.pipeline(request)
        except BaseException as error:  # noqa: BLE001
            response = self._error_response(request, error)
            if inspect.isawaitable(response):
                try:
                    response = await response
                except BaseException as handler_error:  # noqa: BLE001
                    response = self._default_error_response(request, handler_error)
            return response

    async def _run_route(self, request: Request, route: Route) -> None:
        await self._send(request, await self._invoke_route(request, route))

    async def _dispatch_matched(self, request: Request) -> Response:
        route = request.route
        if route is None:
            return self._not_matched(request, request.state.get("_table"))
        return await self._invoke_route(request, route)

    async def _run_app_pipeline(self, request: Request) -> None:
        try:
            response = await self._pipeline(request)  # type: ignore[misc]
        except BaseException as error:  # noqa: BLE001
            response = self._error_response(request, error)
            if inspect.isawaitable(response):
                try:
                    response = await response
                except BaseException as handler_error:  # noqa: BLE001
                    response = self._default_error_response(request, handler_error)
        await self._send(request, response)

    # -- websockets ---------------------------------------------------------

    def _entry_ws(self, scope: Any, proto: Any, bridge: IOBridge) -> Any:
        table, params = self._table.match(scope.path)  # type: ignore[union-attr]
        route = table.get("WS") if table is not None else None
        if route is None:
            bridge.call(proto.close, None)
            return None
        return self._run_ws(scope, proto, bridge, route, params)

    async def _run_ws(self, scope: Any, proto: Any, bridge: IOBridge, route: WebSocketRoute,
                      params: dict[str, str]) -> None:
        socket = WebSocket(scope, proto, bridge, self)
        socket.path_params = params
        request = Request(scope, proto, bridge, self)
        request.path_params = params
        request.state["websocket"] = socket
        try:
            try:
                values = route.plan.bind(request)  # type: ignore[union-attr]
            except RequestValidationError:
                await socket.close(1008)
                return
            result = route.plan.endpoint(**values)  # type: ignore[union-attr]
            if inspect.isawaitable(result):
                await result
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001
            _LOG.exception("error in websocket endpoint %s", scope.path)
            await socket.close(1011)
        finally:
            await socket.close()
            services = request._services
            if services is not None:
                await services.aclose()

    # -- hosts --------------------------------------------------------------

    def _direct(self, watcher: Any, matched: Any = None) -> Any:
        """Entry point of the loop-free host: runs on a flpit worker for each request."""
        scope = watcher.scope
        if scope.proto == "ws":
            pending = self._entry_ws(scope, watcher.proto, DIRECT)
        else:
            pending = self._entry(scope, watcher.proto, DIRECT, matched)
        if pending is None:
            watcher.done()
            return None
        return _then_done(pending, watcher)

    # Standard RSGI interface (``granian --interface rsgi module:app``).

    def __rsgi_init__(self, loop: Any) -> None:
        self._loop_bridge = LoopBridge(loop)
        self.startup()

    def __rsgi_del__(self, loop: Any) -> None:
        self.shutdown()

    async def __rsgi__(self, scope: Any, proto: Any) -> None:
        import asyncio

        if not self._started:
            self.startup()
        loop = asyncio.get_running_loop()
        bridge = self._loop_bridge
        if not isinstance(bridge, LoopBridge) or bridge.loop is not loop:
            bridge = self._loop_bridge = LoopBridge(loop)
        future = loop.create_future()
        entry = self._entry_ws if scope.proto == "ws" else self._entry
        task = Task.run(entry, scope, proto, bridge)
        task.continue_with(
            lambda _t: loop.call_soon_threadsafe(_resolve, future),
            options=TaskContinuationOptions.EXECUTE_SYNCHRONOUSLY,
        )
        await future

    def run(self, host: str = "127.0.0.1", port: int = 8000, **options: Any) -> None:
        """Serve with the loop-free Granian host until SIGINT/SIGTERM."""
        from .server import Server
        Server(self, host=host, port=port, **options).serve_forever()


def _resolve(future: Any) -> None:
    if not future.done():
        future.set_result(None)


async def _then_done(pending: Any, watcher: Any) -> None:
    try:
        await pending
    finally:
        watcher.done()


def _compose(middleware: Sequence[Any], endpoint: Callable[[Request], Any]) -> Callable[[Request], Any]:
    def wrap(call_next: Callable[[Request], Any], mw: Any) -> Callable[[Request], Any]:
        async def invoke(request: Request) -> Response:
            return await mw(request, call_next)
        return invoke
    return reduce(wrap, reversed(list(middleware)), endpoint)


def _run_blocking(function: Callable[..., Any], *args: Any) -> Any:
    """Run a sync or async callable to completion from a non-pool thread."""
    if inspect.iscoroutinefunction(function):
        return Task.run(function, *args).result()
    result = function(*args)
    if inspect.isawaitable(result):
        return Task.run(_await, result).result()
    return result


async def _await(awaitable: Any) -> Any:
    return await awaitable


def _instance_descriptor(service_type: Any, instance: Any) -> Any:
    from .di import Lifetime, ServiceDescriptor
    return ServiceDescriptor(service_type, Lifetime.SINGLETON, instance=instance)

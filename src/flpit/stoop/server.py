"""The loop-free Granian host (Kestrel execution model).

    Rust (Granian/tokio)                       Python (flpit Task runtime)
    ------------------------------------       -----------------------------------
    accept, TLS, HTTP/1+2 parsing          ->  Task.run(app._direct, watcher)
    body bytes / disconnect / ws frames    ->  FlpitLoop.call_soon* -> TaskCompletionSource
    response channel                       <-  proto.response_*(...) from the worker

One process, no asyncio event loop: Granian's ``RSGIWorker`` is started in
multi-threaded runtime mode with a custom ``CallbackScheduler`` whose schedule
function posts each request straight to the flpit thread pool, and with
``FlpitLoop`` as its "event loop", so Granian's completions land directly on
flpit tasks.

This uses Granian internals (``CallbackScheduler._schedule_fn``, the worker
constructor and ``serve_mtr``); ``stoop`` therefore pins the Granian minor
version. The standard ``app.__rsgi__`` interface remains available for the
stock ``granian`` CLI.
"""
from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from typing import Any

from flpit.task import RuntimeShutdownError, Task
from flpit.threading import ThreadPool
from granian._granian import CallbackScheduler, ListenerSpec, RSGIWorker, WorkerSignal
from granian.http import HTTP1Settings, HTTP2Settings

from ._io import FlpitLoop
from .app import Stoop

__all__ = ["Server", "serve"]

_LOG = logging.getLogger("flpit.stoop.server")


class _FlpitScheduler(CallbackScheduler):
    """Granian callback scheduler that dispatches every request to the flpit pool."""

    def __init__(self, loop: Any, app: Stoop) -> None:
        super().__init__()
        self._schedule_fn = make_dispatcher(app)


def make_dispatcher(app: Stoop) -> Any:
    """Build the function Granian calls (on its Python dispatch thread) for each request.

    The route is matched right there (a dict lookup for static paths), which
    decides how the request enters the flpit pool:

    * requests that complete synchronously (fast-path routes, 404/405) are
      queued with ``ThreadPool.queue``, a plain pool work item without a Task,
      roughly doubling throughput for such routes;
    * everything else goes through ``Task.run``, whose task drives the
      request's coroutine on the worker without a further hop.

    Each request runs in a fresh ``contextvars.Context`` (``Task.run`` copies
    one, plain items get an empty one), so context variables and flpit
    ``AsyncLocal`` values never leak between requests.

    ``STOOP_DISPATCH=task`` uses ``Task.run`` for everything.
    """
    run = Task.run
    direct = app._direct
    match = app._match

    def via_task(watcher: Any, matched: Any = None) -> None:
        try:
            run(direct, watcher, matched)
        except RuntimeShutdownError:
            watcher.done()  # 500: the runtime is stopping

    if os.environ.get("STOOP_DISPATCH", "").lower() == "task":
        return via_task
    queue = ThreadPool.queue

    def item(state: tuple[Any, Any]) -> None:
        watcher, matched = state
        try:
            pending = direct(watcher, matched)
            if pending is not None:  # e.g. a streaming response
                run(pending)
        except BaseException as error:  # noqa: BLE001 - never lose a request silently
            _LOG.error("error dispatching request", exc_info=error)
            watcher.done()

    def schedule(watcher: Any) -> None:
        scope = watcher.scope
        if scope.proto != "http":
            via_task(watcher)
            return
        try:
            table, params, synchronous = match(scope)
        except BaseException:  # noqa: BLE001 - let the worker produce the error response
            via_task(watcher)
            return
        if not synchronous:
            via_task(watcher, (table, params))
            return
        try:
            queue(item, (watcher, (table, params)))
        except RuntimeShutdownError:
            watcher.done()  # 500: the runtime is stopping

    return schedule


def _new_scheduler(loop: Any, app: Stoop) -> _FlpitScheduler:
    # CallbackScheduler.__new__(loop, cb, aio_task, aio_tenter, aio_texit); only the loop matters here.
    scheduler = _FlpitScheduler.__new__(_FlpitScheduler, loop, None, None, None, None)
    scheduler.__init__(loop, app)
    return scheduler


class Server:
    """Serve a ``Stoop`` app in this process with Granian's Rust runtime and the flpit pool."""

    def __init__(
            self,
            app: Stoop,
            host: str = "127.0.0.1",
            port: int = 8000,
            *,
            runtime_threads: int = 1,
            dispatch_threads: int = 1,
            runtime_blocking_threads: int = 512,
            backlog: int = 1024,
            backpressure: int | None = None,
            http: str = "auto",
            websockets: bool = True,
            http1: HTTP1Settings | None = None,
            http2: HTTP2Settings | None = None,
            min_workers: int | None = None,
            max_workers: int | None = None,
            ssl_cert: str | None = None,
            ssl_key: str | None = None,
            ssl_key_password: str | None = None,
            shutdown_runtime: bool = False,
    ) -> None:
        if http not in ("auto", "1", "2"):
            raise ValueError("http must be 'auto', '1' or '2'")
        self.app = app
        self.host = host
        self.port = port
        self.runtime_threads = runtime_threads
        self.dispatch_threads = dispatch_threads
        self.runtime_blocking_threads = runtime_blocking_threads
        self.backlog = backlog
        self.backpressure = backpressure or backlog
        self.http = http
        self.websockets = websockets
        self.http1 = http1
        self.http2 = http2
        self.min_workers = min_workers
        self.max_workers = max_workers
        self.ssl = (ssl_cert, ssl_key, ssl_key_password)
        self.shutdown_runtime = shutdown_runtime
        self._signal: WorkerSignal | None = None
        self._stopped = threading.Event()
        self._running = False

    @property
    def url(self) -> str:
        scheme = "https" if self.ssl[0] else "http"
        return f"{scheme}://{self.host}:{self.port}"

    def start(self) -> Server:
        """Bind, start serving in the background and return immediately."""
        if self._running:
            raise RuntimeError("server already running")
        if self.min_workers is not None or self.max_workers is not None:
            try:
                Task.configure(min_workers=self.min_workers, max_workers=self.max_workers)
            except RuntimeError:
                _LOG.warning("flpit runtime already started; min/max workers not applied")
        self.app.startup()

        holder = ListenerSpec(self.host, self.port, self.backlog).build()
        if self.port == 0:
            # Wrap the listener only to ask for its port, then detach so it isn't closed. (os.dup on the fd worked
            # on Linux and macOS, but on Windows the fd is a socket handle that os.dup doesn't accept.)
            probe = socket.socket(fileno=holder.get_fd())
            try:
                self.port = probe.getsockname()[1]
            finally:
                probe.detach()

        loop = FlpitLoop(on_error=lambda error: _LOG.error("error in I/O completion", exc_info=error))
        scheduler = _new_scheduler(loop, self.app)
        self._signal = sig = WorkerSignal()
        self._stopped.clear()
        sig.add_cb(self._stopped.set)
        cert, key, password = self.ssl
        worker = RSGIWorker(
            1,
            (None, holder),
            None,
            self.runtime_threads,
            self.runtime_blocking_threads,
            self.dispatch_threads,
            30,
            self.backpressure,
            self.http,
            self.http1,
            self.http2,
            self.websockets,
            None,
            bool(cert),
            cert,
            key,
            password,
            "tls1.3",
            None,
            [],
            False,
            (None, None),
        )
        worker.serve_mtr(scheduler, loop, sig)
        self._worker = worker
        self._scheduler = scheduler
        self._running = True
        _LOG.info("stoop listening on %s (direct flpit dispatch)", self.url)
        return self

    def stop(self, timeout: float = 10.0) -> bool:
        """Stop accepting, drain in-flight requests (up to ``timeout``), run app shutdown."""
        if not self._running:
            return True
        self._running = False
        assert self._signal is not None
        self._signal.set()
        drained = self._stopped.wait(timeout)
        # The worker holds the listening socket; let it go, and give Granian's serving thread a moment to close it,
        # so the port is free when stop() returns. On macOS with free-threaded Python it still accepted connections
        # right after the drain.
        self._worker = None
        self._scheduler = None
        _wait_until_closed(self.host, self.port, timeout=1.0)
        self.app.shutdown()
        if self.shutdown_runtime:
            Task.shutdown()
        return drained

    def serve_forever(self) -> None:
        """Run until SIGINT/SIGTERM (must be called from the main thread)."""
        stop = threading.Event()
        previous = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: stop.set())
        try:
            self.start()
            while not stop.wait(0.5):
                pass
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            self.stop()

    def __enter__(self) -> Server:
        return self.start()

    def __exit__(self, *_: Any) -> None:
        self.stop()


def _wait_until_closed(host: str, port: int, timeout: float) -> None:
    """Return once nothing accepts connections on ``host:port`` any more, or after ``timeout``."""
    target = {"0.0.0.0": "127.0.0.1", "": "127.0.0.1", "::": "::1"}.get(host, host)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection((target, port), timeout=0.2).close()
        except OSError:
            return
        time.sleep(0.01)


def serve(app: Stoop, host: str = "127.0.0.1", port: int = 8000, **options: Any) -> None:
    Server(app, host, port, **options).serve_forever()

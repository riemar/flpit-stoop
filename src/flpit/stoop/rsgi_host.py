"""Standard RSGI hosting through Granian's embedded server (asyncio loop in-process).

This is the portable fallback: it only uses Granian's public RSGI interface
(``app.__rsgi__``), at the cost of one asyncio-loop -> flpit-pool hop per
request. The same app also runs under the stock CLI::

    granian --interface rsgi --workers 1 myapp:app
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from typing import Any

from granian.constants import Interfaces
from granian.server.embed import Server as EmbedServer

__all__ = ["RSGIHost", "serve_rsgi"]


def _embed_server(app: Any, host: str, port: int, *, runtime_threads: int = 1, backlog: int = 1024,
                  websockets: bool = True) -> EmbedServer:
    return EmbedServer(
        app, address=host, port=port, interface=Interfaces.RSGI, runtime_threads=runtime_threads,
        backlog=max(128, backlog), websockets=websockets, log_enabled=False,
    )


def serve_rsgi(app: Any, host: str = "127.0.0.1", port: int = 8000, **options: Any) -> None:
    """Serve on the current thread with a fresh asyncio loop until SIGINT/SIGTERM (graceful)."""
    import signal

    server = _embed_server(app, host, port, **options)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, server.stop)
        await server.serve()

    asyncio.run(main())


class RSGIHost:
    """Run the embedded RSGI server on a background thread (handy for tests and embedding)."""

    def __init__(self, app: Any, host: str = "127.0.0.1", port: int = 0, **options: Any) -> None:
        if port == 0:
            with socket.socket() as probe:
                probe.bind((host, 0))
                port = probe.getsockname()[1]
        self.app = app
        self.host = host
        self.port = port
        self.options = options
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: EmbedServer | None = None
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _run(self) -> None:
        loop = self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._server = _embed_server(self.app, self.host, self.port, **self.options)
        try:
            loop.run_until_complete(self._server.serve())
        except BaseException as error:  # noqa: BLE001
            self._error = error
        finally:
            loop.close()

    def start(self, timeout: float = 10.0) -> RSGIHost:
        self._thread = threading.Thread(target=self._run, name="stoop-rsgi-loop", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._error is not None:
                raise RuntimeError("RSGI server failed to start") from self._error
            try:
                with socket.create_connection((self.host, self.port), timeout=0.2):
                    return self
            except OSError:
                time.sleep(0.02)
        raise TimeoutError("RSGI server did not start listening")

    def stop(self, timeout: float = 10.0) -> None:
        if self._loop is not None and self._server is not None:
            self._loop.call_soon_threadsafe(self._server.stop)
        if self._thread is not None:
            self._thread.join(timeout)

    def __enter__(self) -> RSGIHost:
        return self.start()

    def __exit__(self, *_: Any) -> None:
        self.stop()

import os
import queue
import socket
from dataclasses import dataclass

from flpit.task import IO

from flpit.stoop import PlainTextResponse, Stoop, Task

# /redis/sync and /redis/async: one short, real I/O round trip per request. Each request sends
# PING to Redis over a pooled connection and waits for +PONG. The routes speak the protocol
# by hand with their framework's own I/O, so the numbers show the runtimes, not a client
# library: blocking sockets in the sync routes (the same code for both frameworks), flpit's
# IO.wait_readable in stoop's async route, asyncio streams in FastAPI's.
REDIS_HOST, _, REDIS_PORT = os.environ.get("BENCH_REDIS", "127.0.0.1:6379").rpartition(":")
PING = b"PING\r\n"
PONG = b"+PONG\r\n"


class BlockingRedisPool:
    """Blocking connections shared by all threads; one per request in flight."""

    def __init__(self) -> None:
        self._idle: queue.SimpleQueue[socket.socket] = queue.SimpleQueue()

    def ping(self) -> bool:
        try:
            conn = self._idle.get_nowait()
        except queue.Empty:
            conn = socket.create_connection((REDIS_HOST, int(REDIS_PORT)))
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.sendall(PING)
        reply = b""
        while not reply.endswith(b"\r\n"):
            chunk = conn.recv(64)
            if not chunk:
                raise ConnectionError("Redis closed the connection")
            reply += chunk
        self._idle.put(conn)
        return reply == PONG


@dataclass
class Message:
    message_id: int
    text: str


def stoop_app() -> Stoop:
    app = Stoop(openapi_url=None)

    @app.get("/plaintext")
    def plaintext():
        return PlainTextResponse("Hello, World!")

    @app.get("/json")
    def json() -> Message:
        return Message(1, "Hello, World!")

    @app.get("/async")
    async def async_json() -> Message:
        # One real suspension: the coroutine gives up its worker and is resumed from the pool's
        # queue. FastAPI's /async does the same with asyncio.sleep(0), so both measure an await.
        await Task.yield_now()
        return Message(1, "Hello, World!")

    @app.get("/items/{item_id:int}")
    def item(item_id: int, q: str = "", limit: int = 10) -> Message:
        return Message(item_id, q * limit)

    blocking_pool = BlockingRedisPool()
    # Non-blocking sockets have no event loop to belong to: every worker shares this one pool.
    idle: queue.SimpleQueue[socket.socket] = queue.SimpleQueue()

    @app.get("/redis/sync")
    def redis_sync() -> Message:
        # Blocks this worker while Redis answers; the pool replaces waiting workers.
        return Message(1, "PONG" if blocking_pool.ping() else "?")

    @app.get("/redis/async")
    async def redis_async() -> Message:
        # Non-blocking socket; the worker is free while the reply is on its way.
        try:
            conn = idle.get_nowait()
        except queue.Empty:
            conn = socket.create_connection((REDIS_HOST, int(REDIS_PORT)))
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.setblocking(False)
        conn.send(PING)  # 6 bytes always fit into an empty send buffer
        reply = b""
        while not reply.endswith(b"\r\n"):
            try:
                chunk = conn.recv(64)
            except BlockingIOError:
                await IO.wait_readable(conn)
                continue
            if not chunk:
                raise ConnectionError("Redis closed the connection")
            reply += chunk
        idle.put(conn)
        return Message(1, "PONG" if reply == PONG else "?")

    return app


def fastapi_app():
    import asyncio
    import weakref

    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse as FPlain
    from pydantic import BaseModel

    class FMessage(BaseModel):
        message_id: int
        text: str

    app = FastAPI(openapi_url=None)

    @app.get("/plaintext", response_class=FPlain)
    def plaintext():
        return "Hello, World!"

    @app.get("/json")
    def json() -> FMessage:
        return FMessage(message_id=1, text="Hello, World!")

    @app.get("/async")
    async def async_json() -> FMessage:
        # One real suspension, the counterpart of Task.yield_now() in stoop's /async: asyncio
        # treats sleep(0) as "give up control once and get rescheduled", with no timer. Without
        # an await, the coroutine would never yield and the route would measure no async work.
        await asyncio.sleep(0)
        return FMessage(message_id=1, text="Hello, World!")

    @app.get("/items/{item_id}")
    def item(item_id: int, q: str = "", limit: int = 10) -> FMessage:
        return FMessage(message_id=item_id, text=q * limit)

    blocking_pool = BlockingRedisPool()
    # asyncio streams belong to the event loop that opened them, so each loop keeps its own
    # connections. That matters on free-threaded Python, where Granian's workers are threads of
    # one process, each with its own loop; uvicorn's workers are separate processes.
    streams_by_loop: weakref.WeakKeyDictionary[
        asyncio.AbstractEventLoop, list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
    ] = weakref.WeakKeyDictionary()

    @app.get("/redis/sync")
    def redis_sync() -> FMessage:
        # FastAPI runs def routes in its thread pool (anyio, 40 threads by default).
        return FMessage(message_id=1, text="PONG" if blocking_pool.ping() else "?")

    @app.get("/redis/async")
    async def redis_async() -> FMessage:
        # asyncio streams; the event loop serves other requests while the reply is on its way.
        loop = asyncio.get_running_loop()
        streams = streams_by_loop.get(loop)
        if streams is None:
            streams = streams_by_loop[loop] = []
        if streams:
            reader, writer = streams.pop()
        else:
            reader, writer = await asyncio.open_connection(REDIS_HOST, int(REDIS_PORT))
            writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        writer.write(PING)
        reply = await reader.readuntil(b"\r\n")
        streams.append((reader, writer))
        return FMessage(message_id=1, text="PONG" if reply == PONG else "?")

    return app


fastapi = None
try:
    fastapi = fastapi_app()
except ImportError:
    pass

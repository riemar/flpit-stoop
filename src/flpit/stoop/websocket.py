"""WebSocket endpoints running as flpit coroutines."""
from __future__ import annotations

from typing import Any

from ._io import IOBridge

__all__ = ["WebSocket", "WebSocketDisconnect", "WebSocketState"]


class WebSocketDisconnect(Exception):
    def __init__(self, code: int = 1000) -> None:
        self.code = code
        super().__init__(f"websocket disconnected (code {code})")


class WebSocketState:
    CONNECTING = "connecting"
    CONNECTED = "connected"
    CLOSED = "closed"


class WebSocket:
    """Server side of a WebSocket. ``async for message in ws`` yields str/bytes until close."""

    __slots__ = ("scope", "proto", "bridge", "app", "path_params", "state", "_transport", "_state")

    def __init__(self, scope: Any, proto: Any, bridge: IOBridge, app: Any) -> None:
        self.scope = scope
        self.proto = proto
        self.bridge = bridge
        self.app = app
        self.path_params: dict[str, str] = {}
        self.state: dict[str, Any] = {}
        self._transport: Any = None
        self._state = WebSocketState.CONNECTING

    @property
    def path(self) -> str:
        return self.scope.path

    @property
    def headers(self) -> Any:
        return self.scope.headers

    @property
    def query_string(self) -> str:
        return self.scope.query_string

    @property
    def connection_state(self) -> str:
        return self._state

    async def accept(self) -> None:
        if self._state != WebSocketState.CONNECTING:
            raise RuntimeError("websocket already accepted or closed")
        self._transport = await self.bridge.wait(self.proto.accept())
        self._state = WebSocketState.CONNECTED

    def _require(self) -> Any:
        if self._state != WebSocketState.CONNECTED:
            raise RuntimeError(f"websocket is {self._state}")
        return self._transport

    async def receive(self) -> str | bytes:
        transport = self._require()
        try:
            message = await self.bridge.wait(transport.receive())
        except Exception as error:
            self._state = WebSocketState.CLOSED
            raise WebSocketDisconnect(1006) from error
        kind = int(message.kind)
        if kind == 0:  # close
            self._state = WebSocketState.CLOSED
            raise WebSocketDisconnect(1000)
        return message.data

    async def receive_text(self) -> str:
        data = await self.receive()
        return data if isinstance(data, str) else data.decode()

    async def receive_bytes(self) -> bytes:
        data = await self.receive()
        return data if isinstance(data, bytes) else data.encode()

    async def receive_json(self, annotation: Any = Any) -> Any:
        data = await self.receive()
        return self.app.json.decode(data.encode() if isinstance(data, str) else data, annotation)

    async def send_text(self, data: str) -> None:
        await self._send(self._require().send_str(data))

    async def send_bytes(self, data: bytes) -> None:
        await self._send(self._require().send_bytes(data))

    async def send_json(self, value: Any) -> None:
        await self._send(self._require().send_str(self.app.json.encode(value).decode()))

    async def _send(self, awaitable: Any) -> None:
        try:
            await self.bridge.wait(awaitable)
        except Exception as error:
            self._state = WebSocketState.CLOSED
            raise WebSocketDisconnect(1006) from error

    async def close(self, code: int = 1000) -> None:
        if self._state == WebSocketState.CLOSED:
            return
        self._state = WebSocketState.CLOSED
        self.bridge.call(self.proto.close, code)

    def __aiter__(self) -> WebSocket:
        return self

    async def __anext__(self) -> str | bytes:
        try:
            return await self.receive()
        except WebSocketDisconnect:
            raise StopAsyncIteration from None

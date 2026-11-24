"""Raw HTTP/1.1 over a socket, so every server receives byte-identical requests."""
from __future__ import annotations

import select
import socket
import time
from dataclasses import dataclass, field


@dataclass
class Observation:
    status: int | None
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    closed_after: bool = False  # the server closed the connection after the response
    framing_ok: bool = True     # Content-Length/chunked framing matched what was received
    error: str | None = None    # e.g. no response at all


def build_request(method: str, path: str, headers: dict[str, str], body: bytes, chunk: int | None,
                  piece: int | None = None) -> list[bytes]:
    """The request as the pieces sent one after another (head, then body, chunks or paced pieces)."""
    lines = [f"{method} {path} HTTP/1.1", "Host: oracle"]
    lines += [f"{name}: {value}" for name, value in headers.items()]
    if chunk:
        lines.append("Transfer-Encoding: chunked")
    elif body or method in ("POST", "PUT", "PATCH"):
        lines.append(f"Content-Length: {len(body)}")
    pieces = [("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")]
    if chunk:
        for start in range(0, len(body), chunk):
            part = body[start:start + chunk]
            pieces.append(f"{len(part):x}\r\n".encode() + part + b"\r\n")
        pieces.append(b"0\r\n\r\n")
    elif body and piece:
        pieces += [body[start:start + piece] for start in range(0, len(body), piece)]
    elif body:
        pieces.append(body)
    return pieces


def exchange(host: str, port: int, pieces: list[bytes], timeout: float = 5.0,
             every: float | None = None, method: str = "GET") -> Observation:
    """Send the pieces (stopping quietly if the server answers or closes early), then read one response.

    With ``every``, the body pieces go out that many seconds apart (a slow client), and sending stops as soon as
    the server has started to answer.
    """
    if every:
        timeout += every * len(pieces)
    with socket.create_connection((host, port), timeout=timeout) as sock:
        for index, piece in enumerate(pieces):
            if every and index > 0:
                readable, _, _ = select.select([sock], [], [], every)
                if readable:
                    break  # the server answered before the body was complete
            try:
                sock.sendall(piece)
            except (BrokenPipeError, ConnectionResetError):
                break  # the server answered (and closed) before the whole body was sent: legitimate
        reader = _Reader(sock, timeout, head=method == "HEAD")
        try:
            return reader.response()
        except (ConnectionResetError, TimeoutError, OSError) as error:
            return Observation(None, error=f"{type(error).__name__}: {error}")


class _Reader:
    def __init__(self, sock: socket.socket, timeout: float, head: bool = False) -> None:
        self.sock = sock
        self.head = head
        self.buffer = b""
        self.deadline = time.monotonic() + timeout

    def _fill(self) -> bool:
        self.sock.settimeout(max(0.01, self.deadline - time.monotonic()))
        data = self.sock.recv(65536)
        self.buffer += data
        return bool(data)

    def until(self, marker: bytes) -> bytes:
        while marker not in self.buffer:
            if not self._fill():
                raise ConnectionResetError("closed before " + repr(marker))
        head, _, self.buffer = self.buffer.partition(marker)
        return head

    def exactly(self, size: int) -> bytes:
        while len(self.buffer) < size:
            if not self._fill():
                raise ConnectionResetError("closed inside the body")
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def response(self) -> Observation:
        head = self.until(b"\r\n\r\n").decode("latin-1").split("\r\n")
        status = int(head[0].split()[1])
        headers: dict[str, str] = {}
        for line in head[1:]:
            name, _, value = line.partition(":")
            key = name.strip().lower()
            headers[key] = f"{headers[key]}, {value.strip()}" if key in headers else value.strip()
        framing_ok = True
        if self.head or status in (204, 304) or 100 <= status < 200:
            # RFC 9112 §6.3: no body, whatever Content-Length or Transfer-Encoding say.
            body = b""
        elif "chunked" in headers.get("transfer-encoding", "").lower():
            parts = []
            while True:
                size = int(self.until(b"\r\n").split(b";")[0], 16)
                parts.append(self.exactly(size))
                if self.exactly(2) != b"\r\n":
                    framing_ok = False
                if size == 0:
                    break
            body = b"".join(parts)
        elif "content-length" in headers:
            body = self.exactly(int(headers["content-length"]))
        else:
            body = self.buffer  # read until close
            while self._fill():
                pass
            body, self.buffer = self.buffer, b""
        return Observation(status, headers, body, closed_after=self._closed(), framing_ok=framing_ok)

    def _closed(self) -> bool:
        """Did the server close (or reset) the connection after the response? Waits briefly."""
        if self.buffer:
            return False
        self.sock.settimeout(0.3)
        try:
            return self.sock.recv(1) == b""
        except TimeoutError:
            return False
        except ConnectionResetError:
            return True

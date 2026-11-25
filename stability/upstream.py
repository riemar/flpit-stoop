"""The upstream service the fan-out scenarios call over real sockets: a small HTTP/1.1 server with keep-alive.

    GET /work?ms=N   answers after N ms
    GET /drop?ms=N   after N ms promises 64 bytes, sends 8, and closes the connection
    GET /_stats      connections accepted and open, requests served, drops

Runs as its own process (soak.py starts it), on asyncio so that hundreds of parked calls cost nothing here.

    python stability/upstream.py --port 9000
"""
from __future__ import annotations

import argparse
import asyncio
import json
from urllib.parse import parse_qs, urlsplit

stats = {"accepted": 0, "open": 0, "requests": 0, "drops": 0}


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    stats["accepted"] += 1
    stats["open"] += 1
    try:
        while True:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            target = head.split(b" ", 2)[1].decode()
            url = urlsplit(target)
            query = parse_qs(url.query)
            ms = int(query.get("ms", ["0"])[0])
            stats["requests"] += 1
            if ms:
                await asyncio.sleep(ms / 1000)
            if url.path == "/drop":
                stats["drops"] += 1
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n12345678")
                await writer.drain()
                return  # closes mid-body
            body = json.dumps(stats).encode() if url.path == "/_stats" else b'{"ok":true}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            await writer.drain()
    except ConnectionError:
        return
    finally:
        stats["open"] -= 1
        writer.close()


async def serve(port: int) -> None:
    server = await asyncio.start_server(handle, "127.0.0.1", port, backlog=4096)
    async with server:
        await server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    try:
        asyncio.run(serve(parser.parse_args().port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

"""Tiny keep-alive HTTP/1.1 load generator (asyncio, multi-process). Good enough for A/B comparisons."""
import asyncio
import multiprocessing as mp
import sys
import time


async def _client(host, port, path, deadline, counts):
    reader, writer = await asyncio.open_connection(host, port)
    request = f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode()
    done = 0
    try:
        while time.perf_counter() < deadline:
            writer.write(request)
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line[:15].lower() == b"content-length:":
                    length = int(line[15:])
            if length:
                await reader.readexactly(length)
            if not head.startswith(b"HTTP/1.1 200"):
                raise RuntimeError(head[:40])
            done += 1
    finally:
        counts.append(done)
        writer.close()


def _process(host, port, path, seconds, connections, queue):
    async def main():
        counts = []
        deadline = time.perf_counter() + seconds
        await asyncio.gather(*(_client(host, port, path, deadline, counts) for _ in range(connections)))
        return sum(counts)
    queue.put(asyncio.run(main()))


def run(host, port, path, seconds=5.0, processes=1, connections=32):
    queue = mp.Queue()
    procs = [mp.Process(target=_process, args=(host, port, path, seconds, connections, queue)) for _ in range(processes)]
    for p in procs:
        p.start()
    total = sum(queue.get() for _ in procs)
    for p in procs:
        p.join()
    return total / seconds


if __name__ == "__main__":
    print(f"{run('127.0.0.1', int(sys.argv[1]), sys.argv[2]):.0f} req/s")

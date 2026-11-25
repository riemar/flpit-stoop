"""Sustained stability ("soak") test for flpit-stoop and the flpit Task runtime underneath.

Starts stability/app.py as its own process, drives a weighted mix of scenarios against it from several
client processes, and samples the server every few seconds: memory, threads, open file descriptors and the
app's own counters. At the end it judges the run:

* memory, threads and file descriptors plateau (no steady growth after warm-up);
* nothing leaks: every DI scope disposed, every stream closed, every disconnect and timeout seen as a
  cancellation, every websocket closed, no body read left on the heartbeat;
* no unexpected responses.

    uv run python stability/soak.py --duration 3600 --server-cpus 0-3 --client-cpus 4-7
    uv run python stability/soak.py --smoke           # ~1 minute, for CI and a quick check

Linux only (reads /proc). Exit code 1 if any check fails.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import multiprocessing as mp
import os
import random
import signal
import socket
import statistics
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from flpit.stoop.forms import encode_multipart  # noqa: E402

POOL_SIZE = 128  # stability/fanout.py's connection limit

# (scenario, weight). Weights favour ordinary traffic; the rest exercise the release paths.
SCENARIOS = [
    ("json", 20), ("params", 15), ("async", 15), ("echo", 10), ("invalid", 4), ("upload", 4),
    ("stream_full", 5), ("stream_abort", 4), ("slow_disconnect", 4), ("timeout", 3), ("trickle", 1),
    ("not_found", 3), ("fail", 2), ("websocket", 4),
    # flpit coordination primitives (stability/primitives.py), including cancellations mid-wait.
    ("sem_hold", 4), ("sem_disconnect", 2), ("sem_sync", 1), ("event", 1),
    ("chan_produce", 3), ("chan_disconnect", 1), ("rpc", 3), ("rpc_disconnect", 1),
    ("coll", 3), ("local", 3), ("combine", 3),
]
# Fan-out over real sockets to stability/upstream.py: one shared sync httpx.Client, 4 calls per request. Run by
# their own users (--fanout-users), not weighted into the mix: a fan-out takes about 500 ms where the rest
# take milliseconds, so in the mix it would hold most users and its concurrency would depend on the weights.
FANOUT_SCENARIOS = [
    ("fanout", 6), ("fanout_async", 4), ("fanout_timeout", 1), ("fanout_drop", 1), ("fanout_both", 1),
    ("fanout_disconnect", 1),
]
FANOUT = ("fanout", "fanout_async")

UPLOAD_BODY, UPLOAD_TYPE = encode_multipart({"label": "soak"}, {"file": ("blob.bin", os.urandom(64 * 1024))},
                                            boundary="soakboundary")


# -- minimal HTTP/1.1 client --------------------------------------------------------------------------------

class Conn:
    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def open(self) -> None:
        self.reader, self.writer = await asyncio.open_connection(self.host, self.port)

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
            self.reader = self.writer = None

    async def request(self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None,
                      read_body: bool = True) -> tuple[int, dict[str, str], bytes]:
        if self.writer is None:
            await self.open()
        lines = [f"{method} {path} HTTP/1.1", f"Host: {self.host}"]
        for key, value in (headers or {}).items():
            lines.append(f"{key}: {value}")
        if body or method in ("POST", "PUT"):
            lines.append(f"Content-Length: {len(body)}")
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        return await self.response(read_body)

    async def response(self, read_body: bool = True) -> tuple[int, dict[str, str], bytes]:
        head = await self.reader.readuntil(b"\r\n\r\n")
        status_line, *header_lines = head.decode("latin-1").split("\r\n")
        status = int(status_line.split()[1])
        headers = {}
        for line in header_lines:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        if not read_body:
            return status, headers, b""
        if headers.get("transfer-encoding") == "chunked":
            parts = []
            while True:
                size = int((await self.reader.readuntil(b"\r\n")).strip(), 16)
                data = await self.reader.readexactly(size + 2)
                if size == 0:
                    break
                parts.append(data[:-2])
            body = b"".join(parts)
        else:
            body = await self.reader.readexactly(int(headers.get("content-length", "0")))
        if headers.get("connection") == "close":
            self.close()
        return status, headers, body


# -- scenarios ----------------------------------------------------------------------------------------------


async def run_scenario(name: str, conn: Conn, host: str, port: int) -> bool:
    """Run one scenario; True if the outcome is what the server is supposed to do."""
    if name == "json":
        status, _, _ = await conn.request("GET", "/json")
        return status == 200
    if name == "params":
        status, _, body = await conn.request("GET", "/items/42?q=ab&limit=3")
        return status == 200 and b'"itemId":42' in body
    if name == "async":
        status, _, _ = await conn.request("GET", "/async")
        return status == 200
    if name == "echo":
        payload = b'{"itemId":7,"name":"echo","tags":["t"]}'
        status, _, body = await conn.request("POST", "/echo", payload, {"Content-Type": "application/json"})
        return status == 200 and body == payload
    if name == "invalid":
        status, _, _ = await conn.request("POST", "/echo", b'{"itemId":"x"}', {"Content-Type": "application/json"})
        return status == 400
    if name == "upload":
        status, _, body = await conn.request("POST", "/upload", UPLOAD_BODY, {"Content-Type": UPLOAD_TYPE})
        return status == 200 and b'"size":65536' in body
    if name == "stream_full":
        status, _, body = await conn.request("GET", "/stream")
        return status == 200 and body.count(b"\n") == 20
    if name == "not_found":
        status, _, _ = await conn.request("GET", "/nope")
        return status == 404
    if name == "fail":
        status, _, _ = await conn.request("GET", "/fail")
        return status == 500
    if name == "timeout":
        status, _, _ = await conn.request("GET", "/timeout")
        return status == 504
    if name == "sem_hold":
        status, _, _ = await conn.request("GET", "/sem/hold?ms=5")
        return status in (200, 503)  # 503: the wait timed out under contention, which is allowed
    if name == "sem_sync":
        status, _, _ = await conn.request("GET", "/sem/sync")
        return status in (200, 503)
    if name in ("event", "coll", "local", "combine"):
        status, _, _ = await conn.request("GET", f"/{name}")
        return status == 200
    if name == "chan_produce":
        status, _, _ = await conn.request("POST", "/chan/produce?n=4", b"")
        return status == 200
    if name == "rpc":
        status, _, body = await conn.request("GET", "/chan/rpc")
        return status == 200 and b'"reply"' in body
    # 503 "httpcore-race": httpcore's known free-threading race (stability/fanout.py), counted by the server.
    if name in FANOUT:
        status, _, body = await conn.request("GET", f"/{name}")
        return (status == 200 and b'"bytes"' in body) or b"httpcore-race" in body
    if name == "fanout_timeout":
        status, _, body = await conn.request("GET", f"/{random.choice(FANOUT)}?fault=timeout")
        return status == 504 or b"httpcore-race" in body
    if name == "fanout_drop":
        status, _, body = await conn.request("GET", f"/{random.choice(FANOUT)}?fault=drop")
        return status == 502 or b"httpcore-race" in body
    if name == "fanout_both":
        # Two calls of one request fail (a timeout and a drop): the handler must still answer, with 504.
        status, _, body = await conn.request("GET", f"/{random.choice(FANOUT)}?fault=both")
        return status == 504 or b"httpcore-race" in body
    if name == "websocket":
        from websockets.asyncio.client import connect
        async with connect(f"ws://{host}:{port}/ws", close_timeout=2) as ws:
            for i in range(3):
                await ws.send(f"m{i}")
                if await ws.recv() != f"m{i}":
                    return False
        return True

    # Scenarios that abandon or abuse a connection use their own.
    own = Conn(host, port)
    try:
        if name == "stream_abort":
            await own.open()
            own.writer.write(b"GET /stream HTTP/1.1\r\nHost: s\r\n\r\n")
            status, _, _ = await own.response(read_body=False)
            await own.reader.readuntil(b"\r\n")  # first chunk size line: the stream has started
            return status == 200  # then disconnect mid-stream
        if name == "slow_disconnect":
            await own.open()
            own.writer.write(b"GET /slow HTTP/1.1\r\nHost: s\r\n\r\n")
            await own.writer.drain()
            await asyncio.sleep(0.05)
            return True  # disconnect while the endpoint waits; the server must see a cancellation
        if name == "fanout_disconnect":
            # Leave while the calls run: blocking calls cannot be stopped, they must still all finish.
            await own.open()
            own.writer.write(f"GET /{random.choice(FANOUT)} HTTP/1.1\r\nHost: s\r\n\r\n".encode())
            await own.writer.drain()
            await asyncio.sleep(0.03)
            return True
        if name in ("sem_disconnect", "chan_disconnect", "rpc_disconnect"):
            # Disconnect while the request waits on the semaphore, on channel backpressure or on its reply.
            request = {
                "sem_disconnect": b"GET /sem/hold?ms=200 HTTP/1.1\r\nHost: s\r\n\r\n",
                "chan_disconnect": b"POST /chan/produce?n=200 HTTP/1.1\r\nHost: s\r\nContent-Length: 0\r\n\r\n",
                "rpc_disconnect": b"GET /chan/rpc?delay_ms=200 HTTP/1.1\r\nHost: s\r\n\r\n",
            }[name]
            await own.open()
            own.writer.write(request)
            await own.writer.drain()
            await asyncio.sleep(0.03)
            return True
        if name == "trickle":
            await own.open()
            # Promises 500 bytes, sends 10, then stalls: the body rate (1000 B/s after 1 s) must cut it off.
            own.writer.write(b"POST /body HTTP/1.1\r\nHost: s\r\nContent-Length: 500\r\n\r\n" + b"x" * 10)
            status, _, _ = await asyncio.wait_for(own.response(), timeout=10)
            return status == 408
    finally:
        own.close()
    raise ValueError(name)


def client_process(index: int, host: str, port: int, users: int, stop_at: float, cpus: list[int] | None,
                   queue: mp.Queue, report_every: float, only: list[str] | None = None, fanout_users: int = 0) -> None:
    if cpus:
        os.sched_setaffinity(0, cpus)
    rng = random.Random(index)
    mix = [(n, w) for n, w in SCENARIOS if not only or n in only]
    fan = [(n, w) for n, w in FANOUT_SCENARIOS if not only or n in only]

    async def main() -> None:
        counts: Counter[str] = Counter()
        unexpected: Counter[str] = Counter()
        examples: dict[str, str] = {}
        latencies: list[float] = []
        fan_latencies: list[float] = []
        last_report = time.monotonic()

        def report(final: bool = False) -> None:
            nonlocal last_report
            queue.put(("progress", index, dict(counts), dict(unexpected), dict(examples), latencies[:],
                       fan_latencies[:], final))
            counts.clear()
            unexpected.clear()
            latencies.clear()
            fan_latencies.clear()
            last_report = time.monotonic()

        async def user(selected: list[tuple[str, int]]) -> None:
            names = [n for n, _ in selected]
            weights = [w for _, w in selected]
            conn = Conn(host, port)
            while time.time() < stop_at:
                name = rng.choices(names, weights)[0]
                started = time.perf_counter()
                try:
                    ok = await asyncio.wait_for(run_scenario(name, conn, host, port), timeout=15)
                except Exception as error:  # noqa: BLE001
                    ok = False
                    examples.setdefault(name, f"{type(error).__name__}: {error}"[:200])
                    conn.close()
                if name == "json":
                    latencies.append(time.perf_counter() - started)
                elif name in FANOUT and ok:
                    fan_latencies.append(time.perf_counter() - started)
                counts[name] += 1
                if not ok:
                    unexpected[name] += 1
                if time.monotonic() - last_report >= report_every:
                    report()
            conn.close()

        await asyncio.gather(*(user(mix) for _ in range(users if mix else 0)),
                             *(user(fan) for _ in range(fanout_users if fan else 0)))
        report(final=True)

    asyncio.run(main())


# -- server sampling ----------------------------------------------------------------------------------------

def proc_status(pid: int) -> dict[str, int]:
    values = {}
    try:
        with open(f"/proc/{pid}/status") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    values["rss_kb"] = int(line.split()[1])
                elif line.startswith("Threads:"):
                    values["os_threads"] = int(line.split()[1])
        values["fds"] = len(os.listdir(f"/proc/{pid}/fd"))
    except (FileNotFoundError, PermissionError):
        pass  # gone, or a zombie: the caller checks whether the server is still running
    return values


def server_stats(port: int) -> dict[str, int]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/_stats", timeout=5) as response:
        return json.loads(response.read())


def upstream_stats(port: int) -> dict[str, int]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/_stats", timeout=5) as response:
        return json.loads(response.read())


def wait_for_port(port: int, process: subprocess.Popen, name: str, also_kill: subprocess.Popen | None = None) -> None:
    for _ in range(200):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    process.kill()
    if also_kill is not None:
        also_kill.kill()
    sys.exit(f"{name} did not start: " + process.stderr.read().decode()[-2000:])


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def share(total: int, parts: int, index: int) -> int:
    """``index``'s part of ``total`` split over ``parts`` as evenly as possible."""
    return total // parts + (1 if index < total % parts else 0)


def expand(cpus: str | None) -> list[int] | None:
    if not cpus:
        return None
    result: list[int] = []
    for part in cpus.split(","):
        start, _, end = part.partition("-")
        result.extend(range(int(start), int(end or start) + 1))
    return result


FD_SLACK = 16


def fd_climb(values: list[int]) -> float:
    """Median fds of the last quarter minus the second quarter (absolute: counts are small)."""
    if len(values) < 8:
        return 0
    q = len(values) // 4
    return statistics.median(values[3 * q:]) - statistics.median(values[q:2 * q])


def latency_drift(values: list[float]) -> float:
    """Median of the last quarter over the median of the second quarter (1.0 = no drift)."""
    if len(values) < 8:
        return 1.0
    quarter = len(values) // 4
    early = statistics.median(values[quarter:2 * quarter])
    return statistics.median(values[-quarter:]) / early if early else 1.0


def memory_growth(samples: list[dict[str, float]]) -> tuple[float, str]:
    """Growth of the memory floor, judged from the thread high-water mark on.

    The first time the pool reaches a new number of threads, the free-threaded allocator keeps memory for
    them after they exit, and reuses it for the next burst (ten bursts of 100 workers: +23 MiB after the
    first, flat after the other nine). So a new thread maximum late in a run lifts the floor once without
    leaking. When the run's highest thread count comes after the second quarter starts, the baseline is the
    memory floor from that sample on; a leak still grows after it. A peak in the last quarter leaves too little
    to judge, and the run is judged as usual.
    """
    values = [s["rss_kb"] for s in samples]
    n = len(values)
    if n < 8:
        return 0.0, ""
    threads = [s.get("os_threads", 0) for s in samples]
    peak = threads.index(max(threads))
    late = min(values[3 * n // 4:])
    if n // 4 < peak < 3 * n // 4:
        early = min(values[peak:3 * n // 4])
        return ((late - early) / early if early else 0.0), f", from the thread peak at sample {peak + 1}"
    early = min(values[n // 4: n // 2])
    note = ", thread peak in the last quarter" if peak >= 3 * n // 4 else ""
    return ((late - early) / early if early else 0.0), note


def growth(values: list[float], pick=statistics.median) -> float:
    """Relative change from the second quarter to the last quarter of a series (warm-up excluded)."""
    n = len(values)
    if n < 8:
        return 0.0
    early = pick(values[n // 4: n // 2])
    late = pick(values[3 * n // 4:])
    return (late - early) / early if early else 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--duration", type=float, default=3600, help="seconds of load (default 1 h)")
    parser.add_argument("--smoke", action="store_true", help="60 s run with 2 s sampling")
    parser.add_argument("--interval", type=float, default=10.0, help="seconds between samples")
    parser.add_argument("--idle", type=float, default=15.0, help="seconds to wait after the load before final checks")
    parser.add_argument("--clients", type=int, help="client processes (default: client CPUs, or 2)")
    parser.add_argument("--users", type=int, default=32, help="concurrent virtual users per client process")
    parser.add_argument("--fanout-users", type=int, default=10,
                        help="users that only run the fan-out scenarios, in all (default 10: 40 calls at a time, like 10 pipeline threads x 4)")
    parser.add_argument("--server-cpus", help="pin the server, e.g. 0-3 (needs taskset)")
    parser.add_argument("--client-cpus", help="pin the clients, e.g. 4-7")
    parser.add_argument("--runtime-threads", type=int, default=2)
    parser.add_argument("--max-memory-growth", type=float, default=None,
                        help="allowed RSS growth (fraction; default 0.05, 0.15 with --smoke: 60 s is mostly warm-up)")
    parser.add_argument("--output-dir", default=str(HERE / "results"))
    parser.add_argument("--scenarios", help="comma-separated subset, e.g. json,upload (to isolate a finding)")
    args = parser.parse_args()
    if args.smoke:
        args.duration, args.interval, args.idle = 60.0, 2.0, 5.0
    if args.max_memory_growth is None:
        args.max_memory_growth = 0.15 if args.smoke else 0.05
    if not Path("/proc/self/status").exists():
        sys.exit("the soak test reads /proc and needs Linux")

    client_cpus = expand(args.client_cpus)
    clients = args.clients or (len(client_cpus) if client_cpus else 2)
    upstream_port = free_port()
    upstream_command = [sys.executable, str(HERE / "upstream.py"), "--port", str(upstream_port)]
    if args.client_cpus:
        upstream_command = ["taskset", "-c", args.client_cpus, *upstream_command]
    upstream = subprocess.Popen(upstream_command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    wait_for_port(upstream_port, upstream, "upstream")
    port = free_port()
    # -X faulthandler: a crash in native code (a segfault) still prints every thread's Python stack.
    command = [sys.executable, "-X", "faulthandler", str(HERE / "app.py"), "--port", str(port),
               "--runtime-threads", str(args.runtime_threads), "--upstream", f"http://127.0.0.1:{upstream_port}"]
    if args.server_cpus:
        command = ["taskset", "-c", args.server_cpus, *command]
    server = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    wait_for_port(port, server, "server", also_kill=upstream)

    out = Path(args.output_dir) / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    print(f"soak: python {sys.version.split()[0]} (gil={'on' if gil else 'off'}), {args.duration:.0f}s, "
          f"{clients} client processes x {args.users} users, sampling every {args.interval:.0f}s -> {out}")

    baseline = {**proc_status(server.pid), **server_stats(port)}
    stop_at = time.time() + args.duration
    queue: mp.Queue = mp.Queue()
    processes = [
        mp.Process(target=client_process, args=(i, "127.0.0.1", port, args.users, stop_at,
                                                [client_cpus[i % len(client_cpus)]] if client_cpus else None,
                                                queue, args.interval,
                                                args.scenarios.split(",") if args.scenarios else None,
                                                share(args.fanout_users, clients, i)))
        for i in range(clients)
    ]
    for process in processes:
        process.start()

    totals: Counter[str] = Counter()
    unexpected: Counter[str] = Counter()
    examples: dict[str, str] = {}
    samples: list[dict[str, float]] = []
    finished = 0
    started = time.time()
    next_sample = started + args.interval
    interval_latencies: list[float] = []
    interval_fan_latencies: list[float] = []
    interval_requests = 0

    def drain(block_until: float) -> None:
        nonlocal finished, interval_requests
        while True:
            timeout = block_until - time.time()
            if timeout <= 0:
                return
            try:
                kind, _index, counts, bad, ex, lat, fan_lat, final = queue.get(timeout=timeout)
            except Exception:  # queue.Empty
                return
            totals.update(counts)
            unexpected.update(bad)
            for key, value in ex.items():
                examples.setdefault(key, value)
            interval_latencies.extend(lat)
            interval_fan_latencies.extend(fan_lat)
            interval_requests += sum(counts.values())
            finished += final

    while finished < clients:
        drain(next_sample)
        if server.poll() is not None:
            for process in processes:
                process.terminate()
            error = server.stderr.read().decode(errors="replace")[-4000:] if server.stderr else ""
            sys.exit(f"server exited with code {server.returncode} after {time.time() - started:.0f}s\n{error}")
        if time.time() >= next_sample or finished >= clients:
            elapsed = time.time() - started
            row: dict[str, float] = {"t": round(elapsed, 1), **proc_status(server.pid)}
            try:
                row.update(server_stats(port))
            except OSError as error:
                print(f"  stats unavailable: {error}")
            row["rps"] = round(interval_requests / args.interval, 1)
            if interval_latencies:
                ordered = sorted(interval_latencies)
                row["json_p50_ms"] = round(ordered[len(ordered) // 2] * 1000, 2)
                row["json_p99_ms"] = round(ordered[int(len(ordered) * 0.99) - 1] * 1000, 2)
            interval_latencies.clear()
            if interval_fan_latencies:
                ordered = sorted(interval_fan_latencies)
                row["fan_p50_ms"] = round(ordered[len(ordered) // 2] * 1000, 1)
                row["fan_p99_ms"] = round(ordered[max(int(len(ordered) * 0.99) - 1, 0)] * 1000, 1)
            interval_fan_latencies.clear()
            try:
                row.update({f"up_{k}": v for k, v in upstream_stats(upstream_port).items()})
            except OSError:
                pass
            interval_requests = 0
            samples.append(row)
            print(f"  t={row['t']:>7.0f}s rss={row.get('rss_kb', 0) / 1024:7.1f} MiB threads={row.get('threads', '?'):>3} "
                  f"fds={row.get('fds', '?'):>4} rps={row['rps']:>8.0f} json p99={row.get('json_p99_ms', '-')} ms "
                  f"fan-out p99={row.get('fan_p99_ms', '-')} ms upstream conns={row.get('up_accepted', '-')} "
                  f"unexpected={sum(unexpected.values())}", flush=True)
            next_sample += args.interval
    for process in processes:
        process.join()

    # Let in-flight work finish, then take the final measurements.
    time.sleep(args.idle)
    final = {**proc_status(server.pid), **server_stats(port)}
    up = upstream_stats(upstream_port)
    server.send_signal(signal.SIGINT)
    try:
        server.wait(20)
    except subprocess.TimeoutExpired:
        server.kill()
    upstream.terminate()
    upstream.wait(5)

    load = [s for s in samples if "rss_kb" in s]
    mem_growth, mem_note = memory_growth(load)
    checks = {
        "no unexpected responses": sum(unexpected.values()) == 0,
        "DI scopes all disposed": final["scopes_created"] == final["scopes_disposed"],
        "streams all closed": final["streams_started"] == final["streams_closed"],
        "disconnects all cancelled": final["slow_started"] == final["slow_cancelled"],
        "timeouts all cancelled": final["timeouts_started"] == final["timeouts_cancelled"],
        "websockets all closed": final["ws_opened"] == final["ws_closed"],
        "no body read left on the heartbeat": final["heartbeat_watches"] == 0,
        # flpit coordination primitives (stability/primitives.py): state back to zero after the idle period.
        "semaphore back to full count, no waiters": (
            final["sem_count"] == 2 and final["sem_async_waiters"] == 0 and final["sem_sync_waiters"] == 0
            and final["sem_entered"] == final["sem_released"]
            and final["sem_sync_entered"] == final["sem_sync_released"]),
        "events all signalled": final["event_timeouts"] == 0 and final["event_waits"] == final["event_signalled"],
        "channel drained": final["chan_backlog"] == 0 and final["chan_written"] == final["chan_read"],
        "request-reply all answered": (
            final["rpc_backlog"] == 0 and final["rpc_sent"] == final["rpc_handled"]
            == final["rpc_done"] + final["rpc_cancelled"]),
        "concurrent collections empty": (
            final["coll_table"] == final["coll_fifo"] == final["coll_lifo"] == final["coll_bag"] == 0
            and final["coll_added"] == final["coll_removed"]),
        "AsyncLocal flows and isolates": final["local_mismatches"] == 0,
        "when_any losers cancelled, faults observed": (
            final["combine_losers"] == final["combine_losers_cancelled"]
            and final["combine_faults_seen"] == final["combine_runs"]),
        "linked token registrations released": (
            final["lifetime_registrations"] == 0 and final["linked_created"] == final["linked_disposed"]),
        "no live timers after idle": final["live_timers"] == 0,
        f"memory plateaus (growth <= {args.max_memory_growth:.0%}{mem_note})": mem_growth <= args.max_memory_growth,
        "threads plateau (growth <= 25%)": growth([s["os_threads"] for s in load]) <= 0.25,
        # Granian leaves a bounded handful of websocket sockets in CLOSE_WAIT (plain RSGI apps too), so fds
        # are judged by trend: no steady climb under load, and none left above the load-time peak after idle.
        f"file descriptors plateau (+<= {FD_SLACK} under load)": fd_climb([s["fds"] for s in load]) <= FD_SLACK,
        "file descriptors settle after idle": final.get("fds", 0) <= max(s["fds"] for s in load),
        "server exited cleanly": server.returncode == 0,
        # Fan-out over real sockets (stability/fanout.py, stability/upstream.py).
        "upstream calls all finished": final["fan_calls_started"] == final["fan_calls_finished"],
        "upstream calls fail only as provoked": final["fan_pool_timeouts"] == 0 and final["fan_other_errors"] == 0,
        # The pool keeps its connections: new ones only replace those a timeout or a drop closed.
        f"upstream connections reused (<= pool {POOL_SIZE} + timeouts + drops)":
            up["accepted"] <= POOL_SIZE + final["fan_timeouts"] + final["fan_drops"],
        "fan-out latency does not drift (p99 last quarter <= 1.25 x second quarter)":
            latency_drift([s["fan_p99_ms"] for s in samples if "fan_p99_ms" in s]) <= 1.25,
    }

    with open(out / "samples.csv", "w", newline="") as handle:
        keys = sorted({k for s in samples for k in s}, key=lambda k: (k != "t", k))
        writer = csv.DictWriter(handle, fieldnames=keys)
        writer.writeheader()
        writer.writerows(samples)
    summary = {
        "python": sys.version, "gil": gil, "args": vars(args), "requests": dict(totals),
        "unexpected": dict(unexpected), "unexpected_examples": examples, "baseline": baseline, "final": final,
        "upstream": up,
        "memory_growth": mem_growth, "thread_growth": growth([s["os_threads"] for s in load]),
        "checks": checks, "passed": all(checks.values()),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))

    print(f"\nrequests: {sum(totals.values()):,} in {args.duration:.0f}s  ({', '.join(f'{k} {v:,}' for k, v in sorted(totals.items()))})")
    if unexpected:
        print(f"unexpected: {dict(unexpected)}")
        for key, value in examples.items():
            print(f"  e.g. {key}: {value}")
    print(f"memory: {baseline.get('rss_kb', 0) / 1024:.1f} MiB at start, {final.get('rss_kb', 0) / 1024:.1f} MiB at end "
          f"(growth over the run {summary['memory_growth']:+.1%}); threads {baseline.get('os_threads')} -> "
          f"{final.get('os_threads')}; fds {baseline.get('fds')} -> {final.get('fds')}")
    peak_threads = max((s.get("os_threads", 0) for s in load), default=0)
    print(f"fan-out: {final['fan_calls_started']:,} upstream calls, {final['fan_calls_ok']:,} ok, "
          f"{final['fan_timeouts']:,} timeouts, {final['fan_drops']:,} drops, {final['fan_httpcore_race']:,} hit "
          f"httpcore's free-threading race; upstream connections opened "
          f"{up['accepted']:,} for {up['requests']:,} requests; threads peak {peak_threads}, after idle "
          f"{final.get('os_threads')}")
    if final.get("fan_other_examples"):
        print(f"  unprovoked upstream failures, e.g.: {final['fan_other_examples']}")
    for name, ok in checks.items():
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    print(f"\n{'PASSED' if summary['passed'] else 'FAILED'}  (details in {out})")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

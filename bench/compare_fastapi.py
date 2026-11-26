"""flpit-stoop vs. standard FastAPI (fastapi[standard]: uvicorn + uvloop + httptools), FastAPI on Granian,
and ASP.NET Core on Kestrel in a container (--servers ...,kestrel; needs Docker).

    uv run --group bench python bench/compare_fastapi.py                 # auto-detects oha / wrk
    uv run --group bench python bench/compare_fastapi.py --server-cpus 0-3 --client-cpus 4-7
    UV_PROJECT_ENVIRONMENT=.venv-3.13 uv run --group bench --python 3.13 python bench/compare_fastapi.py

Each server runs in its own process. With --server-cpus/--client-cpus (Linux, needs
`taskset`) the server and the load generator are pinned to separate cores so they do
not compete. Every cell is the median of --rounds runs. Access logs are off everywhere.
See bench/README.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass

sys.path.insert(0, os.path.dirname(__file__))
from loadgen import run as python_loadgen  # noqa: E402
from run import free_port, wait  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
KESTREL = "ASP.NET Core (Kestrel)"
ASPNET_IMAGE = "flpit-stoop-bench-aspnet"
ENDPOINTS = {
    "plaintext": "/plaintext",
    "json": "/json",
    "async": "/async",
    "params": "/items/42?q=ab&limit=3",
}
# Need a Redis server (BENCH_REDIS, default 127.0.0.1:6379); run only when named in --endpoints.
REDIS_ENDPOINTS = {
    "redis-sync": "/redis/sync",
    "redis-async": "/redis/async",
}


def require_redis() -> None:
    """Stop early with a clear message if the Redis endpoints have no Redis to talk to."""
    import socket

    host, _, port = os.environ.get("BENCH_REDIS", "127.0.0.1:6379").rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=2) as conn:
            conn.sendall(b"PING\r\n")
            reply = conn.recv(64)
    except OSError as error:
        sys.exit(f"the redis endpoints need Redis at {host}:{port} (BENCH_REDIS): {error}")
    if reply != b"+PONG\r\n":
        sys.exit(f"{host}:{port} did not answer PING like Redis: {reply!r}")


@dataclass
class Sample:
    rps: float
    p50_ms: float | None = None
    p99_ms: float | None = None
    errors: int = 0


# -- load generators ----------------------------------------------------------------------

def _pin(cpus: str | None) -> list[str]:
    return ["taskset", "-c", cpus] if cpus else []


def run_oha(url: str, seconds: float, connections: int, cpus: str | None) -> Sample:
    base = [*_pin(cpus), "oha", "-z", f"{seconds}s", "-c", str(connections), "--no-tui"]
    result = subprocess.run([*base, "--output-format", "json", url], capture_output=True, text=True)
    if result.returncode != 0:  # older oha releases spell it --json
        result = subprocess.run([*base, "--json", url], capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    summary = data["summary"]
    percentiles = data.get("latencyPercentiles") or {}
    codes = data.get("statusCodeDistribution") or {}
    errors = sum(count for code, count in codes.items() if str(code) != "200")
    # Requests still in flight when the -z duration ends are reported as aborted; they are not server errors.
    errors += sum(count for kind, count in (data.get("errorDistribution") or {}).items()
                  if "deadline" not in kind)

    def ms(key: str) -> float | None:
        value = percentiles.get(key)
        return None if value is None else value * 1000

    return Sample(summary["requestsPerSec"], ms("p50"), ms("p99"), errors)


_WRK_UNITS = {"us": 0.001, "ms": 1.0, "s": 1000.0}


def run_wrk(url: str, seconds: float, connections: int, cpus: str | None) -> Sample:
    threads = max(1, min(connections, len(_expand(cpus)) if cpus else (os.cpu_count() or 2) // 2))
    result = subprocess.run(
        [*_pin(cpus), "wrk", "-t", str(threads), "-c", str(connections), "-d", f"{int(seconds)}s", "--latency", url],
        capture_output=True, text=True, check=True,
    )
    out = result.stdout
    rps = float(re.search(r"Requests/sec:\s+([\d.]+)", out).group(1))

    def percentile(name: str) -> float | None:
        match = re.search(rf"^\s*{name}%\s+([\d.]+)(us|ms|s)\s*$", out, re.MULTILINE)
        return float(match.group(1)) * _WRK_UNITS[match.group(2)] if match else None

    errors = 0
    non2xx = re.search(r"Non-2xx or 3xx responses:\s+(\d+)", out)
    if non2xx:
        errors += int(non2xx.group(1))
    socket_errors = re.search(r"Socket errors: connect (\d+), read (\d+), write (\d+), timeout (\d+)", out)
    if socket_errors:
        errors += sum(int(g) for g in socket_errors.groups())
    return Sample(rps, percentile("50"), percentile("99"), errors)


def run_python(url: str, seconds: float, connections: int, cpus: str | None) -> Sample:
    if cpus:
        os.sched_setaffinity(0, _expand(cpus))  # inherited by the loadgen processes
    match = re.match(r"http://([^:/]+):(\d+)(.*)", url)
    host, port, path = match.group(1), int(match.group(2)), match.group(3)
    processes = max(1, len(_expand(cpus))) if cpus else 1
    rps = python_loadgen(host, port, path, seconds, processes=processes, connections=max(1, connections // processes))
    return Sample(rps)


TOOLS = {"oha": run_oha, "wrk": run_wrk, "python": run_python}


def pick_tool(requested: str) -> str:
    if requested != "auto":
        if requested != "python" and shutil.which(requested) is None:
            sys.exit(f"{requested} is not installed (see bench/README.md)")
        return requested
    for tool in ("oha", "wrk"):
        if shutil.which(tool):
            return tool
    print("note: neither oha nor wrk found; using the Python load generator, which caps results "
          "(see bench/README.md)\n", file=sys.stderr)
    return "python"


def _expand(cpus: str | None) -> set[int]:
    result: set[int] = set()
    for part in (cpus or "").split(","):
        if not part:
            continue
        start, _, end = part.partition("-")
        result.update(range(int(start), int(end or start) + 1))
    return result


# -- servers ------------------------------------------------------------------------------

def build_aspnet_image() -> str:
    """Build the ASP.NET Core image (cached after the first build); return the ASP.NET Core version in it."""
    if shutil.which("docker") is None:
        sys.exit("the kestrel server runs in a container and needs Docker")
    subprocess.run(["docker", "build", "--quiet", "-t", ASPNET_IMAGE, os.path.join(HERE, "aspnet")],
                   check=True, stdout=subprocess.DEVNULL)
    runtimes = subprocess.run(["docker", "run", "--rm", "--entrypoint", "dotnet", ASPNET_IMAGE, "--list-runtimes"],
                              check=True, capture_output=True, text=True).stdout
    match = re.search(r"Microsoft\.AspNetCore\.App (\S+)", runtimes)
    return match.group(1) if match else "?"


def container_name(port: int) -> str:
    return f"{ASPNET_IMAGE}-{port}"


def server_command(kind: str, port: int, args: argparse.Namespace) -> list[str]:
    py = sys.executable
    if kind == KESTREL:
        # Host networking, so the load reaches Kestrel without Docker's port proxy; --cpuset-cpus pins it
        # like taskset pins the Python servers, and .NET sizes its thread pool from those CPUs.
        return ["docker", "run", "--rm", "--name", container_name(port), "--network", "host",
                *(["--cpuset-cpus", args.server_cpus] if args.server_cpus else []),
                "-e", f"BENCH_REDIS={os.environ.get('BENCH_REDIS', '127.0.0.1:6379')}",
                ASPNET_IMAGE, "--urls", f"http://127.0.0.1:{port}"]
    if kind == "flpit-stoop":
        code = ("from apps import stoop_app; from flpit.stoop.server import Server; "
                f"Server(stoop_app(), port={port}, runtime_threads={args.runtime_threads}, "
                f"backlog=4096).serve_forever()")
        return [*_pin(args.server_cpus), py, "-c", code]
    workers = args.workers if kind.endswith("workers") else 1
    if kind.startswith("FastAPI + granian"):
        # Same server as flpit-stoop, standard ASGI interface (event loop: uvloop if installed).
        return [*_pin(args.server_cpus), py, "-m", "granian", "--interface", "asgi", "--port", str(port),
                "--workers", str(workers), "--log-level", "warning", "--no-access-log", "--backlog", "4096",
                "apps:fastapi"]
    return [*_pin(args.server_cpus), py, "-m", "uvicorn", "apps:fastapi", "--port", str(port),
            "--workers", str(workers), "--log-level", "warning", "--no-access-log", "--backlog", "4096"]


def stop(process: subprocess.Popen) -> None:
    """Stop a server and its worker processes (Granian may wait for open connections on SIGTERM)."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(15)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(5)
    except ProcessLookupError:
        process.wait(5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tool", choices=("auto", "oha", "wrk", "python"), default="auto")
    parser.add_argument("--duration", type=float, default=10.0, help="seconds per measurement")
    parser.add_argument("--rounds", type=int, default=3, help="measurements per cell (median is reported)")
    parser.add_argument("--connections", type=int, default=64)
    parser.add_argument("--server-cpus", help="pin servers, e.g. 0-3 (Linux, needs taskset)")
    parser.add_argument("--client-cpus", help="pin the load generator, e.g. 4-7")
    parser.add_argument("--workers", type=int, help="uvicorn processes for the multi-worker variant "
                                                    "(default: number of server CPUs)")
    parser.add_argument("--runtime-threads", type=int, help="Granian I/O threads for flpit-stoop "
                                                            "(default: half the server CPUs, at least 1)")
    parser.add_argument("--endpoints", default=",".join(ENDPOINTS),
                        help="comma-separated subset; add redis-sync,redis-async to measure one Redis "
                             "round trip per request (needs Redis, see bench/README.md)")
    parser.add_argument("--servers", default="stoop,uvicorn,granian",
                        help="comma-separated subset of stoop, uvicorn, granian (FastAPI on each), and kestrel "
                             "(ASP.NET Core in a container, needs Docker)")
    parser.add_argument("--output", help="also write the raw results as JSON to this file")
    args = parser.parse_args()

    if (args.server_cpus or args.client_cpus) and shutil.which("taskset") is None:
        sys.exit("CPU pinning needs taskset (Linux, util-linux). Drop --server-cpus/--client-cpus elsewhere.")
    server_cpu_count = len(_expand(args.server_cpus)) if args.server_cpus else (os.cpu_count() or 2)
    args.workers = args.workers or server_cpu_count
    args.runtime_threads = args.runtime_threads or max(1, server_cpu_count // 2)
    known = {**ENDPOINTS, **REDIS_ENDPOINTS}
    unknown = [name for name in args.endpoints.split(",") if name not in known]
    if unknown:
        parser.error(f"unknown endpoints: {', '.join(unknown)} (known: {', '.join(known)})")
    endpoints = {name: known[name] for name in args.endpoints.split(",")}
    if any(name in REDIS_ENDPOINTS for name in endpoints):
        require_redis()
    tool = pick_tool(args.tool)
    measure = TOOLS[tool]

    import fastapi
    import granian
    import uvicorn
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    print(f"python {sys.version.split()[0]} (gil={'on' if gil else 'off'}), cpus={os.cpu_count()}, "
          f"server cpus={args.server_cpus or 'all'}, client cpus={args.client_cpus or 'all'}")
    print(f"flpit-stoop on granian {granian.__version__} (runtime threads {args.runtime_threads}) | "
          f"fastapi {fastapi.__version__} on uvicorn {uvicorn.__version__} or granian | load: {tool}, "
          f"{args.connections} connections, {args.duration}s x {args.rounds} rounds")

    servers = set(args.servers.split(","))
    kinds = ["flpit-stoop"] if "stoop" in servers else []
    for server in ("uvicorn", "granian"):
        if server in servers:
            kinds.append(f"FastAPI + {server}")
            if args.workers > 1:
                kinds.append(f"FastAPI + {server}, {args.workers} workers")
    if "kestrel" in servers:
        print(f"ASP.NET Core {build_aspnet_image()} on Kestrel, in a container ({ASPNET_IMAGE})")
        kinds.append(KESTREL)
    results: dict[str, dict[str, Sample]] = {}
    for kind in kinds:
        port = free_port()
        process = subprocess.Popen(server_command(kind, port, args), cwd=HERE, start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait(port)
            time.sleep(0.5)
            # Warm every endpoint before the first measurement: .NET compiles its hot paths again,
            # optimized, during the first seconds under load (tiered compilation), which would leave
            # the first endpoint measured too low. The Python servers are not affected.
            for path in endpoints.values():
                measure(f"http://127.0.0.1:{port}{path}", min(3.0, args.duration), args.connections, args.client_cpus)
            results[kind] = {}
            for name, path in endpoints.items():
                url = f"http://127.0.0.1:{port}{path}"
                measure(url, min(3.0, args.duration), args.connections, args.client_cpus)  # warm-up
                samples = [measure(url, args.duration, args.connections, args.client_cpus)
                           for _ in range(args.rounds)]
                median = statistics.median(s.rps for s in samples)
                chosen = min(samples, key=lambda s: abs(s.rps - median))
                results[kind][name] = Sample(median, chosen.p50_ms, chosen.p99_ms, sum(s.errors for s in samples))
                print(f"  {kind:<32} {name:<10} {median:>12,.0f} req/s", flush=True)
        finally:
            if kind == KESTREL:
                subprocess.run(["docker", "rm", "-f", container_name(port)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            stop(process)

    names = list(endpoints)
    print("\n| req/s | " + " | ".join(names) + " |")
    print("|---|" + "---:|" * len(names))
    for kind, row in results.items():
        print(f"| {kind} | " + " | ".join(f"{row[n].rps:,.0f}" for n in names) + " |")
    if "flpit-stoop" in results:
        for kind in [k for k in results if k != "flpit-stoop"]:
            print(f"| **flpit-stoop ÷ {kind}** | " + " | ".join(
                f"**{results['flpit-stoop'][n].rps / results[kind][n].rps:.1f}×**" for n in names) + " |")
    if any(s.p99_ms is not None for row in results.values() for s in row.values()):
        print("\n| p50 / p99 latency (ms) | " + " | ".join(names) + " |")
        print("|---|" + "---:|" * len(names))
        for kind, row in results.items():
            print(f"| {kind} | " + " | ".join(
                f"{row[n].p50_ms:.2f} / {row[n].p99_ms:.2f}" if row[n].p99_ms is not None else "–"
                for n in names) + " |")
    errors = {kind: sum(s.errors for s in row.values()) for kind, row in results.items()}
    if any(errors.values()):
        print(f"\nwarning: non-200 responses or socket errors: {errors}")
    if args.output:
        with open(args.output, "w") as handle:
            json.dump({"python": sys.version, "gil": gil, "tool": tool, "args": vars(args),
                       "results": {k: {n: asdict(s) for n, s in row.items()} for k, row in results.items()}},
                      handle, indent=2)
        print(f"\nraw results written to {args.output}")


if __name__ == "__main__":
    main()

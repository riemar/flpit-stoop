"""stoop vs. standard FastAPI (fastapi[standard]: uvicorn + uvloop + httptools).

    uv run --group bench python bench/compare_fastapi.py [seconds] [rounds]

Each server runs in its own process; every cell is the median of `rounds` runs.
Access logs are off everywhere (uvicorn's default access log would cost FastAPI more).
"""
import os
import statistics
import subprocess
import sys

sys.path.insert(0, os.path.dirname(__file__))
from loadgen import run  # noqa: E402
from run import free_port, wait  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PATHS = ("/plaintext", "/json", "/async", "/items/42?q=ab&limit=3")
LABELS = ("plaintext", "json", "async", "params")


def command(kind, port):
    py = sys.executable
    if kind == "stoop (direct host)":
        return [py, "-c", "from apps import stoop_app; from flpit.stoop.server import Server; "
                          f"Server(stoop_app(), port={port}).serve_forever()"]
    workers = 2 if kind.endswith("2 workers") else 1
    return [py, "-m", "uvicorn", "apps:fastapi", "--port", str(port), "--workers", str(workers),
            "--log-level", "warning", "--no-access-log"]


def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0
    rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    import fastapi
    import uvicorn
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    print(f"python {sys.version.split()[0]} (gil={'on' if gil else 'off'}), cpus={os.cpu_count()}, "
          f"fastapi {fastapi.__version__}, uvicorn {uvicorn.__version__}, {seconds}s x {rounds} rounds, "
          "1 loadgen process x 32 keep-alive connections")
    kinds = ["stoop (direct host)", "FastAPI + uvicorn", "FastAPI + uvicorn, 2 workers"]
    results = {}
    for kind in kinds:
        port = free_port()
        proc = subprocess.Popen(command(kind, port), cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait(port)
            for path in PATHS:
                run("127.0.0.1", port, path, 1.0)  # warm-up
            results[kind] = [statistics.median(run("127.0.0.1", port, path, seconds) for _ in range(rounds))
                             for path in PATHS]
        finally:
            proc.terminate()
            proc.wait(10)
    print("\n| req/s | " + " | ".join(LABELS) + " |")
    print("|---|" + "---:|" * len(LABELS))
    base = results["FastAPI + uvicorn"]
    for kind, row in results.items():
        print(f"| {kind} | " + " | ".join(f"{v:,.0f}" for v in row) + " |")
    print("| **stoop ÷ FastAPI (1 worker)** | " + " | ".join(
        f"**{a / b:.1f}×**" for a, b in zip(results['stoop (direct host)'], base, strict=True)) + " |")


if __name__ == "__main__":
    main()

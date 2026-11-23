"""Compare hosts: uv run --group bench python bench/run.py [seconds]"""
import os
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from loadgen import run  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait(port):
    for _ in range(200):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("server did not start")


def serve(kind, port):
    code = {
        "stoop-direct": "from apps import stoop_app; from flpit.stoop.server import Server; "
                        f"Server(stoop_app(), port={port}).serve_forever()",
        "stoop-rsgi": "from apps import stoop_app; from flpit.stoop.rsgi_host import serve_rsgi; "
                      f"serve_rsgi(stoop_app(), port={port})",
        "fastapi-granian-asgi": "import asyncio; from apps import fastapi; from granian.server.embed import Server; "
                                "from granian.constants import Interfaces; "
                                f"asyncio.run(Server(fastapi, port={port}, interface=Interfaces.ASGINL, "
                                "log_enabled=False).serve())",
    }[kind]
    return subprocess.Popen([sys.executable, "-c", code], cwd=HERE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0
    kinds = ["stoop-direct", "stoop-rsgi"]
    try:
        import fastapi  # noqa: F401
        kinds.append("fastapi-granian-asgi")
    except ImportError:
        pass
    print(f"python {sys.version.split()[0]} gil={getattr(sys, '_is_gil_enabled', lambda: True)()} "
          f"cpus={os.cpu_count()} duration={seconds}s, 1 loadgen process x 32 connections")
    print(f"{'host':<22}{'/plaintext':>12}{'/json':>12}{'/async':>12}")
    for kind in kinds:
        port = free_port()
        proc = serve(kind, port)
        try:
            wait(port)
            run("127.0.0.1", port, "/json", 1.0)  # warm-up
            row = [run("127.0.0.1", port, path, seconds) for path in ("/plaintext", "/json", "/async")]
            print(f"{kind:<22}" + "".join(f"{r:>12.0f}" for r in row))
        finally:
            proc.terminate()
            proc.wait(10)


if __name__ == "__main__":
    main()

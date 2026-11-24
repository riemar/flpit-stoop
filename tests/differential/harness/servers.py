"""Start and stop the servers under test: stoop direct, stoop RSGI, and the ASP.NET Core oracle when available.

ASP.NET Core runs if ``dotnet`` is on PATH (built once per session), or if ``STOOP_DIFF_ASPNET_URL`` points at an
oracle you started yourself (``http://127.0.0.1:5099``). Otherwise it is reported as not run.
"""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent.parent
REPO = HERE.parent.parent
ASPNET_PROJECT = HERE / "oracles" / "aspnet" / "Web"


@dataclass
class Server:
    name: str
    host: str
    port: int
    process: subprocess.Popen | None = None
    version: str = ""

    def stop(self) -> None:
        if self.process is None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(5)
        except ProcessLookupError:
            pass


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait(port: int, process: subprocess.Popen | None, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"server exited with {process.returncode} before listening on {port}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/_trace/ready", timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(f"no server on port {port} after {timeout}s")


def _spawn(command: list[str], port: int, timeout: float = 20.0, env: dict[str, str] | None = None,
           cwd: Path = REPO) -> subprocess.Popen:
    process = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait(port, process, timeout)
    except BaseException:
        os.killpg(process.pid, signal.SIGKILL)
        raise
    return process


def stoop_direct() -> Server:
    port = _free_port()
    code = ("import sys; sys.path.insert(0, 'tests/differential/apps'); import stoop_app; "
            "from flpit.stoop.server import Server; "
            f"Server(stoop_app.build(), port={port}).serve_forever()")
    return Server("stoop-direct", "127.0.0.1", port, _spawn([sys.executable, "-c", code], port))


def stoop_rsgi() -> Server:
    port = _free_port()
    command = [sys.executable, "-m", "granian", "--interface", "rsgi", "--factory", "--port", str(port),
               "--log-level", "error", "stoop_app:build"]
    return Server("stoop-rsgi", "127.0.0.1", port, _spawn(command, port, cwd=HERE / "apps"))


def aspnet() -> Server | None:
    """The gold standard, or None when neither dotnet nor STOOP_DIFF_ASPNET_URL is available."""
    url = os.environ.get("STOOP_DIFF_ASPNET_URL")
    if url:
        parsed = urlparse(url)
        return Server("aspnet", parsed.hostname or "127.0.0.1", parsed.port or 80, version="external")
    dotnet = shutil.which("dotnet")
    if dotnet is None:
        return None
    subprocess.run([dotnet, "build", str(ASPNET_PROJECT), "-c", "Release", "-nologo", "-v", "q"], check=True,
                   stdout=subprocess.DEVNULL)
    version = subprocess.run([dotnet, "--version"], capture_output=True, text=True).stdout.strip()
    port = _free_port()
    env = dict(os.environ, ASPNETCORE_URLS=f"http://127.0.0.1:{port}", DOTNET_NOLOGO="1")
    command = [dotnet, "run", "--no-build", "-c", "Release", "--project", str(ASPNET_PROJECT)]
    return Server("aspnet", "127.0.0.1", port, _spawn(command, port, timeout=60, env=env), version=f"dotnet {version}")

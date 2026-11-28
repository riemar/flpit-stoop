"""Start and stop the servers under test: stoop direct, stoop RSGI, and the ASP.NET Core oracle.

The oracle targets .NET 10 or newer (``STOOP_DIFF_DOTNET``, default ``10.0``). Where it comes from
(``STOOP_DIFF_ASPNET``):

- ``auto`` (default): Docker if the daemon answers, else a local .NET SDK of that version or newer, else not run;
- ``docker`` or ``dotnet``: only that, and an error if it can't start;
- ``off``: not run.

``STOOP_DIFF_ASPNET_URL`` uses an oracle you started yourself (``http://127.0.0.1:5099``) instead.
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
ASPNET_ROOT = HERE / "oracles" / "aspnet"
ASPNET_PROJECT = ASPNET_ROOT / "Web"
MIN_DOTNET = (10, 0)


@dataclass
class Server:
    name: str
    host: str
    port: int
    process: subprocess.Popen | None = None
    version: str = ""
    container: str | None = None

    def stop(self) -> None:
        if self.container is not None:
            subprocess.run(["docker", "stop", "-t", "2", self.container], capture_output=True)
            return
        if self.process is None:
            return
        try:
            _kill(self.process, signal.SIGTERM)
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            _kill(self.process, signal.SIGKILL)
            self.process.wait(5)
        except ProcessLookupError:
            pass


def _kill(process: subprocess.Popen, sig: int) -> None:
    """Signal the server's process group (it may have started children); Windows has no process groups to signal."""
    if sys.platform == "win32":
        process.terminate() if sig == signal.SIGTERM else process.kill()
    else:
        os.killpg(process.pid, sig)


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
        _kill(process, signal.SIGKILL)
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


class OracleUnavailable(RuntimeError):
    """The requested ASP.NET Core oracle could not be started (set STOOP_DIFF_ASPNET=off to skip it)."""


def _dotnet_version() -> str:
    version = os.environ.get("STOOP_DIFF_DOTNET", "10.0")
    major, _, minor = version.partition(".")
    if not (major.isdigit() and minor.isdigit()) or (int(major), int(minor)) < MIN_DOTNET:
        raise OracleUnavailable(f"STOOP_DIFF_DOTNET={version!r}: the oracle needs .NET 10.0 or newer (like 10.0)")
    return version


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def _run(command: list[str], what: str) -> str:
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode != 0:
        raise OracleUnavailable(f"{what} failed:\n{(done.stdout + done.stderr)[-3000:]}")
    return done.stdout


def aspnet_docker(version: str) -> Server:
    image = f"stoop-diff-aspnet:net{version}"
    _run(["docker", "build", "-q", "-t", image, "--build-arg", f"DOTNET_VERSION={version}", str(ASPNET_ROOT)],
         f"docker build of {image}")
    env = _run(["docker", "image", "inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", image],
               "docker image inspect")
    runtime = next((line.split("=", 1)[1] for line in env.splitlines() if line.startswith("ASPNET_VERSION=")), version)
    port = _free_port()
    name = f"stoop-diff-aspnet-{port}"
    _run(["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:8080", image],
         f"docker run of {image}")
    server = Server("aspnet", "127.0.0.1", port, version=f"ASP.NET Core {runtime} (docker {image})", container=name)
    try:
        _wait(port, None, timeout=60)
    except TimeoutError as error:
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
        server.stop()
        raise OracleUnavailable(f"{image} didn't answer on port {port}:\n{(logs.stdout + logs.stderr)[-3000:]}") from error
    except BaseException:
        server.stop()
        raise
    return server


def _local_sdk(version: str) -> str | None:
    """The local dotnet, if it has an SDK for ``version`` or newer."""
    dotnet = shutil.which("dotnet")
    if dotnet is None:
        return None
    wanted = tuple(int(part) for part in version.split("."))
    listed = subprocess.run([dotnet, "--list-sdks"], capture_output=True, text=True).stdout.split()
    for sdk in listed:
        parts = sdk.split(".")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() and (int(parts[0]), int(parts[1])) >= wanted:
            return dotnet
    return None


def aspnet_local(version: str) -> Server:
    dotnet = _local_sdk(version)
    if dotnet is None:
        raise OracleUnavailable(f"no local .NET SDK {version} or newer (dotnet --list-sdks)")
    framework = f"-p:TargetFramework=net{version}"
    _run([dotnet, "build", str(ASPNET_PROJECT), "-c", "Release", "-nologo", "-v", "q", framework], "dotnet build")
    sdk = _run([dotnet, "--version"], "dotnet --version").strip()
    port = _free_port()
    env = dict(os.environ, ASPNETCORE_URLS=f"http://127.0.0.1:{port}", DOTNET_NOLOGO="1")
    command = [dotnet, "run", "--no-build", "-c", "Release", "--project", str(ASPNET_PROJECT), framework]
    return Server("aspnet", "127.0.0.1", port, _spawn(command, port, timeout=60, env=env),
                  version=f"ASP.NET Core net{version} (local SDK {sdk})")


def aspnet() -> Server | None:
    """The gold standard, or None when it isn't requested or not available in ``auto`` mode."""
    url = os.environ.get("STOOP_DIFF_ASPNET_URL")
    if url:
        parsed = urlparse(url)
        return Server("aspnet", parsed.hostname or "127.0.0.1", parsed.port or 80, version=f"external {url}")
    mode = os.environ.get("STOOP_DIFF_ASPNET", "auto").lower()
    if mode == "off":
        return None
    version = _dotnet_version()
    if mode == "docker":
        return aspnet_docker(version)
    if mode == "dotnet":
        return aspnet_local(version)
    if mode != "auto":
        raise OracleUnavailable(f"STOOP_DIFF_ASPNET={mode!r}: use auto, docker, dotnet or off")
    if _docker_available():
        return aspnet_docker(version)
    if _local_sdk(version) is not None:
        return aspnet_local(version)
    return None

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from flpit.stoop.cli import load_app

APP = '''
from flpit.stoop import Stoop
app = Stoop()

@app.get("/ping")
def ping():
    return {"pong": True}

def factory():
    return app
'''


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    (tmp_path / "cliapp.py").write_text(APP)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tmp_path
    sys.modules.pop("cliapp", None)


def test_load_app_instance_and_factory(app_module):
    from flpit.stoop import Stoop
    assert isinstance(load_app("cliapp:app"), Stoop)
    assert isinstance(load_app("cliapp:factory"), Stoop)
    with pytest.raises(SystemExit):
        load_app(":app")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can't send SIGINT to a child process; Ctrl+C in a "
                    "console still reaches serve_forever's handler")
@pytest.mark.parametrize("mode", ["direct", "rsgi"])
def test_cli_serves_and_stops_on_sigint(app_module, mode):
    port = free_port()
    env = {**os.environ, "PYTHONPATH": str(app_module)}
    process = subprocess.Popen(
        [sys.executable, "-m", "flpit.stoop.cli", "run", "cliapp:app", "--port", str(port), "--host-mode", mode,
         "--log-level", "warning"],
        cwd=app_module, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("GET", "/ping")
                assert json.loads(c.getresponse().read()) == {"pong": True}
                break
            except (ConnectionError, OSError) as error:
                if time.monotonic() > deadline or process.poll() is not None:
                    raise AssertionError(process.stdout.read().decode() if process.stdout else "no output") from error
                time.sleep(0.1)
    finally:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            process.kill()
            raise
    output = process.stdout.read().decode() if process.stdout else ""
    assert process.returncode == 0, output

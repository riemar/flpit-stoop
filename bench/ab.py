import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(__file__))
from loadgen import run  # noqa: E402
from run import free_port, wait  # noqa: E402

if __name__ == "__main__":
    port = free_port()
    p = subprocess.Popen([sys.executable, "-c", f"from apps import stoop_app; from flpit.stoop.server import Server; "
                          f"Server(stoop_app(), port={port}).serve_forever()"], cwd=os.path.dirname(__file__))
    try:
        wait(port)
        run("127.0.0.1", port, "/json", 1)
        print([round(run("127.0.0.1", port, x, 3)) for x in ("/plaintext", "/json", "/async")])
    finally:
        p.terminate()
        p.wait()

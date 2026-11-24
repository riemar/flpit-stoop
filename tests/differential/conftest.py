import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import servers as harness_servers  # noqa: E402


@pytest.fixture(scope="session")
def oracle_servers():
    started = [harness_servers.stoop_direct(), harness_servers.stoop_rsgi()]
    try:
        gold = harness_servers.aspnet()
        if gold is not None:
            started.append(gold)
        yield started
    finally:
        for server in started:
            server.stop()

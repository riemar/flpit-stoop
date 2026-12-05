"""Concurrent first requests for a body type must not crash the interpreter.

msgspec 0.22 builds its information for a dataclass on first use; on free-threaded Python, threads that do
that at once can crash with a segmentation fault (see ``flpit.stoop.json.warm_type_info``). A crash would
take pytest down with it, so the load runs in a child process and the test checks how that process ended.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

LOAD = textwrap.dedent("""
    import dataclasses, sys, threading
    from flpit.stoop import Stoop
    from flpit.stoop.testing import TestServer

    rounds, threads = int(sys.argv[1]), int(sys.argv[2])
    body = b'{"itemId": 7, "name": "echo", "tags": ["t"]}'
    for r in range(rounds):
        # A new type each round: every request of the burst below is a first use.
        Item = dataclasses.make_dataclass(f"Item{r}", [("item_id", int), ("name", str), ("tags", list[str])])
        app = Stoop(openapi_url=None)

        def echo(item):
            return {"name": item.name}
        echo.__annotations__ = {"item": Item}
        app.post("/echo")(echo)

        with TestServer(app) as test_server:
            client = test_server.create_client()
            start = threading.Barrier(threads)
            statuses = []

            def post():
                start.wait()
                statuses.append(client.post("/echo", content=body,
                                            headers={"content-type": "application/json"}).status_code)

            workers = [threading.Thread(target=post) for _ in range(threads)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            assert statuses == [200] * threads, statuses
    print("ok")
""")


@pytest.mark.timeout(300)
def test_concurrent_first_requests_for_a_body_type_do_not_crash() -> None:
    done = subprocess.run([sys.executable, "-X", "faulthandler", "-c", LOAD, "60", "16"],
                          capture_output=True, text=True, timeout=280)
    assert done.returncode == 0, f"exit {done.returncode}\n{done.stderr[-3000:]}"
    assert done.stdout.strip() == "ok"


def test_body_types_are_prepared_before_the_first_request():
    """The protection itself, deterministically: after startup, before any request, msgspec has already built its
    information for the body type and every type in it. ``__msgspec_cache__`` is where msgspec 0.22 keeps it (an
    internal: if msgspec renames it, this test fails rather than passing wrongly)."""
    import dataclasses

    from flpit.stoop import Stoop
    from flpit.stoop.testing import TestServer

    Inner = dataclasses.make_dataclass("Inner", [("value", int)])
    Item = dataclasses.make_dataclass("Item", [("item_id", int), ("parts", list[Inner])])
    app = Stoop(openapi_url=None)

    def echo(item):
        return {"id": item.item_id}
    echo.__annotations__ = {"item": Item}
    app.post("/echo")(echo)

    assert "__msgspec_cache__" not in Item.__dict__
    with TestServer(app):
        assert "__msgspec_cache__" in Item.__dict__
        assert "__msgspec_cache__" in Inner.__dict__

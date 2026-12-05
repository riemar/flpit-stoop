"""The TestServer itself: what a client that hung up can and can't see."""
import time

import pytest

from flpit.stoop import Stoop
from flpit.stoop.testing import TestServer
from flpit.task import CancellationToken, OperationCanceledError, Task


def test_a_client_that_hung_up_gets_no_response():
    app = Stoop()

    @app.get("/slow")
    async def slow(token: CancellationToken) -> dict:
        await Task.delay(5, token=token)
        return {}

    with TestServer(app) as server:
        call = server.create_client().start("GET", "/slow")
        time.sleep(0.05)
        call.disconnect()
        with pytest.raises(OperationCanceledError):
            call.wait()
        assert server.wait_idle()  # the server still finishes the request
        assert not call.done  # and the client still has nothing

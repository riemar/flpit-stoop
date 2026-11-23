import asyncio
import threading

import pytest
from flpit.task import Task

from flpit.stoop._io import DIRECT, FlpitLoop, LoopBridge, Ready
from flpit.stoop.testing import _Done, _FakeFuture


async def await_it(awaitable):
    return await awaitable


def test_ready_and_completed_awaitables_do_not_suspend():
    assert Task.run(await_it(Ready(5))).result() == 5
    with pytest.raises(ValueError):
        Task.run(await_it(Ready(error=ValueError("x")))).result()
    # Granian's Empty/Done/Err awaitables (no add_done_callback) are drained inline
    assert isinstance(DIRECT.wait(_Done(3)), Ready)
    assert Task.run(await_it(DIRECT.wait(_Done(3)))).result() == 3
    with pytest.raises(KeyError):
        Task.run(await_it(DIRECT.wait(_Done(error=KeyError("k"))))).result()
    future = _FakeFuture()
    future.set_result("done")
    assert Task.run(await_it(DIRECT.wait(future))).result() == "done"


def test_direct_bridge_resumes_coroutine_when_future_completes_on_another_thread():
    future = _FakeFuture()
    task = Task.run(await_it(DIRECT.wait(future)))
    assert not task.wait(0.05)
    threading.Thread(target=future.set_result, args=(b"body",)).start()
    assert task.result() == b"body"


def test_direct_bridge_on_complete_and_cancel():
    hits = []
    future = _FakeFuture()
    DIRECT.on_complete(future, lambda: hits.append("done"))
    DIRECT.cancel(future)
    assert hits == ["done"] and future.done()
    DIRECT.on_complete(_Done(), lambda: hits.append("immediate"))
    assert hits[-1] == "immediate"


def test_loop_bridge_registers_callbacks_on_the_loop_thread():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        bridge = LoopBridge(loop)
        registered_on: list[str] = []

        class LoopFuture(_FakeFuture):
            def add_done_callback(self, callback, context=None):
                registered_on.append(threading.current_thread().name)
                super().add_done_callback(callback, context)

        future = LoopFuture()
        task = Task.run(await_it(bridge.wait(future)))
        assert not task.wait(0.05)
        loop.call_soon_threadsafe(future.set_result, 42)
        assert task.result() == 42
        assert registered_on == [thread.name]

        called = threading.Event()
        bridge.call(called.set)
        assert called.wait(2)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)
        loop.close()


def test_flpit_loop_runs_callbacks_inline_and_reports_errors():
    errors = []
    shim = FlpitLoop(on_error=errors.append)
    seen = []
    shim.call_soon_threadsafe(seen.append, 1)
    shim.call_soon(seen.append, 2)

    def boom():
        raise RuntimeError("x")

    shim.call_soon_threadsafe(boom)
    assert seen == [1, 2]
    assert isinstance(errors[0], RuntimeError)
    assert shim.is_running() and not shim.is_closed()

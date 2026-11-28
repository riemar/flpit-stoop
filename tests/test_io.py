import asyncio
import threading

import pytest
from flpit.task import Task

from flpit.stoop import _io
from flpit.stoop._io import DIRECT, FlpitLoop, LoopBridge, Ready, TransportError, _Owner, _Settle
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
    # transport errors come back as fresh TransportErrors (see test_transport_errors_are_fresh)
    with pytest.raises(TransportError, match="KeyError: 'k'"):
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


def test_transport_errors_are_fresh():
    # Granian keeps the exceptions it raised; ours must not reference them (or their tracebacks).
    original = OSError("gone")
    try:
        raise original
    except OSError:
        pass
    fresh = _io._fresh(original)
    assert isinstance(fresh, TransportError) and fresh.kind == "OSError"
    assert fresh is not original and original.__traceback__ is None
    assert fresh.__context__ is None and fresh.__cause__ is None
    stop = _io._fresh(StopAsyncIteration("end"))
    assert type(stop) is StopAsyncIteration and stop.args == ("end",)


def test_done_callback_lets_go_of_its_source_once_settled():
    # Granian keeps callbacks after they fire: the callback must not keep the task alive.
    future = _FakeFuture()
    task = DIRECT.wait(future)
    callback = future._callbacks[0]
    assert isinstance(callback, _Settle) and callback.source is not None
    future._complete("x")
    assert task.result() == "x"
    assert callback.source is None
    callback(future)  # a second call is a no-op


def test_owner_creates_on_its_thread_and_hands_the_result_over():
    owner = _Owner()
    owner.interval = 0.05
    created, holder = owner.create(lambda a, b: (threading.current_thread().name, a + b), 1, 2)
    created.wait(5)
    assert holder.pop() == ("stoop-owner", 3)
    failed, holder = owner.create(lambda: 1 / 0)
    with pytest.raises(TransportError, match="ZeroDivisionError"):
        failed.result()
    assert holder == []
    owner.release()


def test_flpit_loop_futures_complete_like_granians_on_windows():
    # Granian's Windows build asks the loop for create_future() and completes it from a Rust thread through
    # call_soon_threadsafe(future.set_result, value).
    loop = FlpitLoop()
    future = loop.create_future()
    task = Task.run(await_it(DIRECT.wait(future)))
    assert not task.wait(0.05)
    threading.Thread(target=loop.call_soon_threadsafe, args=(future.set_result, b"body")).start()
    assert task.result() == b"body"

    failed = loop.create_future()
    failing = Task.run(await_it(DIRECT.wait(failed)))
    loop.call_soon_threadsafe(failed.set_exception, ConnectionResetError("gone"))
    with pytest.raises(TransportError, match="ConnectionResetError: gone"):
        failing.result()

    done = loop.create_future()
    done.set_result(7)
    assert isinstance(DIRECT.wait(done), Ready) and done.result() == 7


def test_flpit_loop_future_cancel_and_late_results():
    loop = FlpitLoop()
    future = loop.create_future()
    seen = []
    future.add_done_callback(lambda f: seen.append(f.cancelled()))
    assert future.cancel() and future.cancelled() and seen == [True]
    future.set_result("too late")  # a completion racing the cancel is dropped, not raised on the Rust thread
    with pytest.raises(asyncio.CancelledError):
        future.result()
    assert not future.cancel()
    late = []
    future.add_done_callback(lambda f: late.append("called"))  # added after settling: runs at once
    assert late == ["called"]
    pending = loop.create_future()
    with pytest.raises(asyncio.InvalidStateError):
        pending.result()


def test_flpit_loop_future_can_be_awaited_directly():
    # Iris: awaiting a pending _Future raised AttributeError (the slot was missing). flpit's bridges use callbacks;
    # this drives __await__ the way an asyncio task does: it yields the future, then returns its result.
    loop = FlpitLoop()
    future = loop.create_future()
    awaiting = future.__await__()
    assert awaiting.send(None) is future and future._asyncio_future_blocking
    future.set_result("late")
    with pytest.raises(StopIteration) as stop:
        awaiting.send(None)
    assert stop.value.value == "late"

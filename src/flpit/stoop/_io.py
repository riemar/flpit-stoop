"""Bridges between Granian's Rust awaitables and flpit coroutines.

Granian hands Python *future-like* objects (``PyFutureAwaitable``) for anything
that completes later: reading a request body, ``client_disconnect()``, WebSocket
``accept()`` / ``receive()``. They speak the asyncio future protocol and report
completion by calling ``loop.call_soon_threadsafe(callback, future)`` on the
event loop Granian was given.

flpit coroutines cannot await those directly (the flpit runtime only accepts
its own operations), so every Granian awaitable goes through an ``IOBridge``:

* ``DirectBridge`` is used by the loop-free host. There Granian's "event loop"
  is ``FlpitLoop``, a shim whose ``call_soon*`` run the callback right away on
  the Rust thread that completed the I/O. The callback completes a flpit
  ``TaskCompletionSource``, which queues the awaiting coroutine on the pool.
  No asyncio loop is involved at any point.
* ``LoopBridge`` is used by the standard RSGI app (``app.__rsgi__``) running
  under a real asyncio loop: callbacks are registered from the loop thread.

Awaitables that are already complete (Granian returns those for cheap,
synchronous operations such as ``send_bytes`` on a stream) are unwrapped
inline without creating a task.
"""
from __future__ import annotations

from typing import Any

from flpit.task import TaskCompletionSource

__all__ = ["IOBridge", "DirectBridge", "LoopBridge", "FlpitLoop", "Ready", "TransportError"]


class TransportError(ConnectionError):
    """A Granian I/O operation failed (client gone, transport closed, read cancelled...).

    ``kind`` is the name of Granian's original exception type.
    """

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(f"{kind}: {message}" if message else kind)


def _fresh(error: BaseException) -> BaseException:
    """A new exception equivalent to one that came out of a Granian object.

    Granian's Rust objects keep a reference to the exceptions they raise, and Python's garbage
    collector cannot see that reference. If that same exception object travelled on, its
    traceback would point at our frames, those frames at the Rust object, and the Rust object
    back at the exception: a cycle the GC never frees, which kept every request with a failed
    write alive (with its Granian connection and buffers). A fresh exception never links our
    frames to an object Rust holds.
    """
    # The original has already picked up a traceback through our frames on its way out; Rust keeps
    # the original, so cut its links to our frames as well.
    error.__traceback__ = None
    error.__context__ = None
    error.__cause__ = None
    if isinstance(error, StopAsyncIteration):
        return StopAsyncIteration(*error.args)
    return TransportError(type(error).__name__, str(error))


class Ready:
    """An awaitable whose outcome is already known; awaiting it never suspends."""

    __slots__ = ("value", "error")

    def __init__(self, value: Any = None, error: BaseException | None = None) -> None:
        self.value = value
        self.error = error

    def __await__(self):
        if self.error is not None:
            raise self.error
        return self.value
        yield  # pragma: no cover - makes this a generator


def _drain(awaitable: Any) -> Ready:
    """Run a Granian awaitable that completes without suspending (Empty/Done/Err awaitables)."""
    try:
        iterator = awaitable.__await__()
        while True:
            next(iterator)
    except StopIteration as stop:
        return Ready(stop.value)
    except BaseException as error:  # noqa: BLE001 - re-raised in the awaiting coroutine
        return Ready(error=_fresh(error))


class _Settle:
    """One-shot done-callback for a Granian future.

    Granian keeps its callbacks after they fire, and Rust references are invisible to
    the GC: holding the source past settling would pin source -> task -> exception ->
    traceback -> frames -> the future itself, an uncollectable cycle. So let go first.
    """

    __slots__ = ("source",)

    def __init__(self, source: TaskCompletionSource[Any]) -> None:
        self.source: TaskCompletionSource[Any] | None = source

    def __call__(self, future: Any) -> None:
        source, self.source = self.source, None
        if source is None:
            return
        try:
            source.try_set_result(future.result())
        except BaseException as error:  # noqa: BLE001
            fresh = _fresh(error)
            source.try_set_exception(fresh if isinstance(fresh, Exception) else RuntimeError(repr(fresh)))


class IOBridge:
    """Turns a Granian awaitable into something a flpit coroutine can await."""

    __slots__ = ()

    def wait(self, awaitable: Any) -> Any:  # pragma: no cover - interface
        raise NotImplementedError

    def cancel(self, awaitable: Any) -> None:  # pragma: no cover - interface
        raise NotImplementedError


    def on_complete(self, awaitable: Any, callback: Any) -> None:  # pragma: no cover - interface
        """Call ``callback()`` when ``awaitable`` completes (any outcome)."""
        raise NotImplementedError

    def call(self, function: Any, *args: Any) -> None:  # pragma: no cover - interface
        """Invoke a Granian protocol method that must run where Granian expects it."""
        raise NotImplementedError


class DirectBridge(IOBridge):
    __slots__ = ()

    def wait(self, awaitable: Any) -> Any:
        add_done_callback = getattr(awaitable, "add_done_callback", None)
        if add_done_callback is None:
            return _drain(awaitable)
        if awaitable.done():
            try:
                return Ready(awaitable.result())
            except BaseException as error:  # noqa: BLE001
                return Ready(error=_fresh(error))
        source: TaskCompletionSource[Any] = TaskCompletionSource()
        add_done_callback(_Settle(source))
        return source.task

    def cancel(self, awaitable: Any) -> None:
        cancel = getattr(awaitable, "cancel", None)
        if cancel is not None:
            cancel()

    def on_complete(self, awaitable: Any, callback: Any) -> None:
        add_done_callback = getattr(awaitable, "add_done_callback", None)
        if add_done_callback is None:
            callback()
        else:
            add_done_callback(lambda _future: callback())

    def call(self, function: Any, *args: Any) -> None:
        function(*args)


DIRECT = DirectBridge()


class LoopBridge(IOBridge):
    """Bridge for awaitables bound to a running asyncio loop (standard RSGI mode)."""

    __slots__ = ("loop",)

    def __init__(self, loop: Any) -> None:
        self.loop = loop

    def wait(self, awaitable: Any) -> Any:
        add_done_callback = getattr(awaitable, "add_done_callback", None)
        if add_done_callback is None:
            return _drain(awaitable)
        if awaitable.done():
            try:
                return Ready(awaitable.result())
            except BaseException as error:  # noqa: BLE001
                return Ready(error=_fresh(error))
        source: TaskCompletionSource[Any] = TaskCompletionSource()
        # Granian's future must only be touched from its loop thread.
        self.loop.call_soon_threadsafe(add_done_callback, _Settle(source))
        return source.task

    def cancel(self, awaitable: Any) -> None:
        cancel = getattr(awaitable, "cancel", None)
        if cancel is not None:
            self.loop.call_soon_threadsafe(cancel)

    def on_complete(self, awaitable: Any, callback: Any) -> None:
        add_done_callback = getattr(awaitable, "add_done_callback", None)
        if add_done_callback is None:
            callback()
        else:
            self.loop.call_soon_threadsafe(add_done_callback, lambda _future: callback())

    def call(self, function: Any, *args: Any) -> None:
        # Under the embedded (single-threaded tokio) runtime, work Granian spawns from a
        # foreign thread is only picked up on the next I/O event; run it on the loop thread.
        self.loop.call_soon_threadsafe(function, *args)


class FlpitLoop:
    """The 'event loop' handed to Granian by the direct host.

    Granian only ever calls ``call_soon`` / ``call_soon_threadsafe`` on it, to
    deliver completions of its future-like objects. The callbacks registered by
    ``DirectBridge`` are non-blocking (they complete a flpit task), so they run
    inline on the calling Rust thread; the awaiting coroutine itself resumes
    on the flpit pool.
    """

    __slots__ = ("_on_error",)

    def __init__(self, on_error: Any = None) -> None:
        self._on_error = on_error

    def call_soon_threadsafe(self, callback: Any, *args: Any, context: Any = None) -> None:
        try:
            if context is not None:
                context.run(callback, *args)
            else:
                callback(*args)
        except BaseException as error:  # noqa: BLE001 - never let a callback kill a Rust thread
            if self._on_error is not None:
                self._on_error(error)

    call_soon = call_soon_threadsafe

    def is_running(self) -> bool:
        return True

    def is_closed(self) -> bool:
        return False


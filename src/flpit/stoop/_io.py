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

import asyncio
import sysconfig
import threading
from queue import Empty, SimpleQueue
from typing import Any

from flpit.task import TaskCompletionSource

__all__ = ["IOBridge", "DirectBridge", "LoopBridge", "FlpitLoop", "Ready", "TransportError", "OWNER"]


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


class _Future:
    """A thread-safe future in asyncio's shape, for Granian builds that create futures on the loop.

    On Linux and macOS Granian brings its own future type (``PyFutureAwaitable``) and only calls
    ``call_soon*`` on the loop. The Windows build asks the loop for ``create_future()`` instead and
    completes it later from a Rust thread through ``call_soon_threadsafe(future.set_result, value)``.
    ``DirectBridge.wait`` then treats it like any other Granian future.
    """

    __slots__ = ("_loop", "_lock", "_state", "_value", "_callbacks", "_asyncio_future_blocking")

    _PENDING, _DONE, _CANCELLED = 0, 1, 2

    def __init__(self, loop: Any) -> None:
        self._loop = loop
        self._lock = threading.Lock()
        self._state = self._PENDING
        self._value: Any = None
        self._callbacks: list[tuple[Any, Any]] = []
        self._asyncio_future_blocking = False  # asyncio's protocol for awaiting a future from a task

    def get_loop(self) -> Any:
        return self._loop

    def done(self) -> bool:
        return self._state != self._PENDING

    def cancelled(self) -> bool:
        return self._state == self._CANCELLED

    def result(self) -> Any:
        if self._state == self._CANCELLED:
            raise asyncio.CancelledError()
        if self._state == self._PENDING:
            raise asyncio.InvalidStateError("Result is not ready.")
        if isinstance(self._value, BaseException):
            raise self._value
        return self._value

    def exception(self) -> BaseException | None:
        if self._state == self._CANCELLED:
            raise asyncio.CancelledError()
        if self._state == self._PENDING:
            raise asyncio.InvalidStateError("Exception is not set.")
        return self._value if isinstance(self._value, BaseException) else None

    def _settle(self, state: int, value: Any) -> bool:
        with self._lock:
            if self._state != self._PENDING:
                return False  # already settled: a completion racing a cancel loses quietly
            self._state, self._value = state, value
            callbacks, self._callbacks = self._callbacks, []
        for callback, context in callbacks:
            self._loop.call_soon_threadsafe(callback, self, context=context)
        return True

    def set_result(self, value: Any) -> None:
        self._settle(self._DONE, value)

    def set_exception(self, error: BaseException) -> None:
        self._settle(self._DONE, error() if isinstance(error, type) else error)

    def cancel(self, msg: Any = None) -> bool:
        return self._settle(self._CANCELLED, None)

    def add_done_callback(self, callback: Any, *, context: Any = None) -> None:
        with self._lock:
            if self._state == self._PENDING:
                self._callbacks.append((callback, context))
                return
        self._loop.call_soon_threadsafe(callback, self, context=context)

    def remove_done_callback(self, callback: Any) -> int:
        with self._lock:
            before = len(self._callbacks)
            self._callbacks = [(c, ctx) for c, ctx in self._callbacks if c != callback]
            return before - len(self._callbacks)

    def __await__(self):
        if not self.done():
            self._asyncio_future_blocking = True
            yield self
        return self.result()

    __iter__ = __await__


class FlpitLoop:
    """The 'event loop' handed to Granian by the direct host.

    Granian calls ``call_soon`` / ``call_soon_threadsafe`` on it, to deliver completions
    of its future-like objects, and on Windows also ``create_future``. The callbacks registered by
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

    def create_future(self) -> _Future:
        return _Future(self)

    def is_running(self) -> bool:
        return True

    def is_closed(self) -> bool:
        return False


class _Owner:
    """A thread that owns Granian objects whose *deallocation* has an effect.

    Granian ends a streamed response body when its transport object is freed; there is
    no explicit close. On free-threaded CPython, a reference taken on the creating
    thread and dropped on another one is handed back to the creating thread, which
    frees the object only the next time it runs Python code. A parked flpit worker
    may not do that for many seconds, leaving the client waiting for the end of the
    body. So such objects are created here, and ``release()`` wakes this thread after
    the last reference is gone, which frees them immediately. A periodic wake bounds
    whatever is released without a ``release()`` call (an aborted stream, say).
    """

    interval = 1.0

    def __init__(self) -> None:
        self._queue: SimpleQueue[Any] = SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def create(self, function: Any, *args: Any) -> tuple[Any, list[Any]]:
        """Call ``function(*args)`` on the owner thread.

        Returns a task that completes when the call is done, and a list that then
        holds the result: the caller pops it, so no task or frame keeps it alive.
        """
        if self._thread is None:
            self._start()
        source: TaskCompletionSource[None] = TaskCompletionSource()
        holder: list[Any] = []
        self._queue.put((function, args, holder, source))
        return source.task, holder

    def release(self) -> None:
        """Wake the owner thread: references dropped elsewhere are freed now."""
        self._queue.put(None)

    def _start(self) -> None:
        with self._lock:
            if self._thread is None:
                thread = threading.Thread(target=self._run, name="stoop-owner", daemon=True)
                thread.start()
                self._thread = thread

    def _run(self) -> None:
        get = self._queue.get
        interval = self.interval
        while True:
            try:
                item = get(timeout=interval)
            except Empty:
                continue  # running bytecode is what frees objects handed back to this thread
            if item is None:
                continue
            function, args, holder, source = item
            del item
            try:
                holder.append(function(*args))
            except BaseException as error:  # noqa: BLE001 - reported to the caller
                fresh = _fresh(error)
                source.try_set_exception(fresh if isinstance(fresh, Exception) else RuntimeError(repr(fresh)))
            else:
                source.try_set_result(None)
            del function, args, holder, source


#: Only needed where objects are freed by their owning thread (free-threaded builds).
OWNER: _Owner | None = _Owner() if sysconfig.get_config_var("Py_GIL_DISABLED") else None

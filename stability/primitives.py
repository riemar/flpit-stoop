"""Soak endpoints for flpit's coordination primitives, under load with cancellations and disconnects.

Each primitive keeps state that a cancelled or timed-out operation must clean up: semaphore waiter queues, channel
backlogs, collection entries, token registrations, scheduled timers. ``snapshot()`` reports that state so the soak
can check it is back to zero once the load stops.

- ``SemaphoreSlim``: async waits with a timeout and the request token, sync waits, contended (``/sem/*``).
- ``ManualResetEvent``: a sync handler waits on an event another task sets (``/event``).
- Channels: a bounded channel with backpressure and a consumer service (``/chan/produce``), and request-reply over
  an unbounded channel with a ``TaskCompletionSource`` per request (``/chan/rpc``).
- Concurrent collections: dictionary, queue, stack and bag used from parallel tasks (``/coll``).
- ``AsyncLocal``: flows into child tasks, child changes don't reach the parent, nothing leaks between requests
  (``/local``).
- ``when_all`` / ``when_any``: the losing branch is cancelled through a linked token source, a faulting branch is
  observed (``/combine``).
- Linked token sources on a long-lived token: disposal must remove the registration (``/combine``, ``/chan/rpc``).
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable

from flpit.channels import BoundedChannelFullMode, BoundedChannelOptions, Channel
from flpit.concurrent import ConcurrentBag, ConcurrentDictionary, ConcurrentQueue, ConcurrentStack
from flpit.task import AggregateError, CancellationTokenSource, TaskCompletionSource
from flpit.threading import AsyncLocal, ManualResetEvent, SemaphoreSlim

from flpit import task as flpit_task
from flpit.stoop import CancellationToken, HTTPException, OperationCanceledError, Stoop, Task
from flpit.stoop.hosting import BackgroundService

SEM_SIZE = 2  # small, so held slots (200 ms from disconnecting clients) force real queueing
CHANNEL_CAPACITY = 8

COUNTERS = (
    "sem_entered", "sem_released", "sem_timeouts", "sem_cancelled_waiting", "sem_cancelled_holding",
    "sem_sync_entered", "sem_sync_released", "sem_sync_timeouts",
    "event_waits", "event_signalled", "event_timeouts",
    "chan_written", "chan_read", "chan_write_cancelled",
    "rpc_sent", "rpc_handled", "rpc_done", "rpc_cancelled",
    "coll_added", "coll_removed",
    "local_checks", "local_mismatches",
    "combine_runs", "combine_losers", "combine_losers_cancelled", "combine_faults_seen",
    "linked_created", "linked_disposed",
)

_lock = threading.Lock()
counters: dict[str, int] = dict.fromkeys(COUNTERS, 0)


def bump(name: str, amount: int = 1) -> None:
    with _lock:
        counters[name] += amount


gate = SemaphoreSlim(SEM_SIZE)
produced: Channel[int] = Channel.create_bounded(BoundedChannelOptions(CHANNEL_CAPACITY, full_mode=BoundedChannelFullMode.WAIT))
requests: Channel[tuple[int, float, TaskCompletionSource[int]]] = Channel.create_unbounded()
#: Lives as long as the app and is never cancelled: per-request linked sources register on it.
app_lifetime = CancellationTokenSource()
request_id: AsyncLocal[str] = AsyncLocal()

table = ConcurrentDictionary[str, int]()
fifo = ConcurrentQueue[int]()
lifo = ConcurrentStack[int]()
bag = ConcurrentBag[int]()

_next = iter(range(1, 1 << 62))
_next_lock = threading.Lock()


def next_id() -> int:
    with _next_lock:
        return next(_next)


def _async_waiters(semaphore: SemaphoreSlim) -> int:
    count, node = 0, semaphore._async_head  # diagnostics: the waiter queue must drain
    while node is not None:
        count, node = count + 1, node.next
    return count


def _live_timers() -> int:
    queues = {id(q): q for q in (flpit_task._timers, getattr(flpit_task._get_runtime(), "_timers", None)) if q}
    live = 0
    for queue in queues.values():
        with queue._condition:
            live += sum(1 for entry in queue._heap if entry[2]._callback is not None)
    return live


def snapshot() -> dict[str, int]:
    with _lock:
        values = dict(counters)
    values.update(
        sem_count=gate.current_count,
        sem_async_waiters=_async_waiters(gate),
        sem_sync_waiters=gate._wait_count,
        chan_backlog=produced.reader.count,
        rpc_backlog=requests.reader.count,
        coll_table=table.count,
        coll_fifo=len(fifo.to_array()),
        coll_lifo=len(lifo.to_array()),
        coll_bag=len(bag.to_array()),
        lifetime_registrations=len(app_lifetime.token._state.callbacks),
        live_timers=_live_timers(),
    )
    return values


class ChannelConsumer(BackgroundService):
    """Reads the bounded channel slowly enough that producers hit backpressure."""

    async def execute(self, stopping_token: CancellationToken) -> None:
        try:
            async for _item in produced.reader.read_all_async(stopping_token):
                bump("chan_read")
                await Task.delay(0.0005)
        except OperationCanceledError:
            pass


async def _answer(value: int, delay: float, reply: TaskCompletionSource[int]) -> None:
    await Task.delay(delay)
    reply.try_set_result(value * 2)  # False if the waiter gave up: its request was cancelled
    bump("rpc_handled")


class RpcWorker(BackgroundService):
    """Answers request-reply messages, each in its own task (a slow one doesn't hold up the others)."""

    async def execute(self, stopping_token: CancellationToken) -> None:
        try:
            async for value, delay, reply in requests.reader.read_all_async(stopping_token):
                Task.run(_answer, value, delay, reply)
        except OperationCanceledError:
            pass


def register(app: Stoop) -> Callable[[], dict[str, int]]:
    app.add_hosted_service(ChannelConsumer())
    app.add_hosted_service(RpcWorker())

    # -- SemaphoreSlim -----------------------------------------------------------------------------------------

    @app.get("/sem/hold")
    async def sem_hold(token: CancellationToken, ms: int = 5) -> dict:
        try:
            entered = await gate.wait_async(0.25, token)
        except OperationCanceledError:
            bump("sem_cancelled_waiting")  # cancelled while queued: the waiter must leave the queue
            raise
        if not entered:
            bump("sem_timeouts")
            raise HTTPException(503, "busy")
        bump("sem_entered")
        try:
            await Task.delay(ms / 1000, token=token)
        except OperationCanceledError:
            bump("sem_cancelled_holding")  # cancelled while holding: the release below must still happen
            raise
        finally:
            gate.release()
            bump("sem_released")
        return {"held": ms}

    @app.get("/sem/sync")
    def sem_sync() -> dict:
        # A blocking waiter among async ones (it queues behind them); holds a pool worker meanwhile.
        if not gate.wait(0.25):
            bump("sem_sync_timeouts")
            raise HTTPException(503, "busy")
        bump("sem_sync_entered")
        try:
            time.sleep(0.001)
        finally:
            gate.release()
            bump("sem_sync_released")
        return {"ok": True}

    # -- ManualResetEvent -------------------------------------------------------------------------------------

    @app.get("/event")
    def event() -> dict:
        signal = ManualResetEvent(False)
        try:
            bump("event_waits")
            Task.delay(0.002).continue_with(lambda _task: signal.set())  # set from a timer continuation
            if signal.wait_one(2.0):
                bump("event_signalled")
                return {"signalled": True}
            bump("event_timeouts")
            raise HTTPException(500, "event never set")
        finally:
            signal.dispose()

    # -- Channels ---------------------------------------------------------------------------------------------

    @app.post("/chan/produce")
    async def chan_produce(token: CancellationToken, n: int = 4) -> dict:
        written = 0
        try:
            for _ in range(n):
                await produced.writer.write_async(next_id(), token)  # waits while the channel is full
                written += 1
                bump("chan_written")
        except OperationCanceledError:
            bump("chan_write_cancelled")
            raise
        return {"written": written}

    @app.get("/chan/rpc")
    async def chan_rpc(token: CancellationToken, delay_ms: int = 1) -> dict:
        reply: TaskCompletionSource[int] = TaskCompletionSource()
        value = next_id()
        # Linked to the app lifetime and the request: disposal must drop the registration on app_lifetime.
        linked = CancellationTokenSource.create_linked_token_source(app_lifetime.token, token)
        bump("linked_created")
        registration = linked.token.register(lambda: reply.try_set_canceled())
        try:
            requests.writer.try_write((value, delay_ms / 1000, reply))
            bump("rpc_sent")
            try:
                result = await reply.task
            except OperationCanceledError:
                bump("rpc_cancelled")
                raise
            bump("rpc_done")
            if result != value * 2:
                raise HTTPException(500, "wrong reply")
            return {"reply": result}
        finally:
            registration.dispose()
            linked.dispose()
            bump("linked_disposed")

    # -- Concurrent collections -----------------------------------------------------------------------------

    @app.get("/coll")
    async def coll() -> dict:
        key = f"k{next_id()}"

        def work(i: int) -> None:
            table.add_or_update(key, 1, lambda _k, old: old + 1)
            fifo.enqueue(i)
            lifo.push(i)
            bag.add(i)
            bump("coll_added", 3)

        await Task.when_all([Task.run(work, i) for i in range(4)])
        bump("coll_added")  # the key, updated four times
        if table.get(key) != 4:
            raise HTTPException(500, f"lost updates: {table.get(key)}")
        # Take back as many items as this request added (any request's: the totals must balance).
        removed = 0
        for _ in range(4):
            removed += fifo.try_dequeue()[0] + lifo.try_pop()[0] + bag.try_take()[0]
        removed += table.try_remove(key)[0]
        bump("coll_removed", removed)
        if removed != 13:
            raise HTTPException(500, f"only {removed} of 13 items could be taken back")
        return {"removed": removed}

    # -- AsyncLocal -----------------------------------------------------------------------------------------

    @app.get("/local")
    async def local() -> dict:
        mismatches = 0
        if request_id.value is not None:
            mismatches += 1  # a value leaked in from another request
        mine = f"r{next_id()}"
        request_id.value = mine

        async def child(i: int) -> bool:
            ok = request_id.value == mine  # inherited from the parent
            request_id.value = f"{mine}.{i}"  # must not reach the parent
            await Task.delay(0.001)  # resume, possibly on another worker
            return ok and request_id.value == f"{mine}.{i}"

        results = await Task.when_all([Task.run(child, i) for i in range(3)])
        await Task.delay(0.001)
        mismatches += results.count(False) + (request_id.value != mine)
        bump("local_checks")
        if mismatches:
            bump("local_mismatches", mismatches)
            raise HTTPException(500, "AsyncLocal mismatch")
        return {"ok": True}

    # -- when_all / when_any --------------------------------------------------------------------------------

    @app.get("/combine")
    async def combine(token: CancellationToken) -> dict:
        bump("combine_runs")
        losers = CancellationTokenSource.create_linked_token_source(app_lifetime.token, token)
        bump("linked_created")
        slow = Task.delay(30, token=losers.token)
        bump("combine_losers")
        try:
            fast = Task.delay(0.001)
            winner = await Task.when_any(fast, slow)
            if winner is not fast and not token.is_cancellation_requested:
                raise HTTPException(500, "the slow branch won")

            async def faulty() -> int:
                await Task.delay(0.001)
                raise ValueError("branch failed")

            try:
                await Task.when_all(Task.delay(0.001), Task.run(faulty))
            except (ValueError, AggregateError):
                bump("combine_faults_seen")
            return {"ok": True}
        finally:
            losers.cancel()  # cancel the loser, as one does after when_any (also when the request was cancelled)
            try:
                await slow
            except OperationCanceledError:
                bump("combine_losers_cancelled")
            losers.dispose()
            bump("linked_disposed")

    return snapshot

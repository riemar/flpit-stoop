"""Fan-out to an upstream service with real I/O: one shared sync httpx.Client, several calls per request.

The pattern of a data pipeline step that calls a few HTTP services per item: start each call with
``Task.run`` and wait with ``Task.when_all(...).result()``. Blocking calls hold a pool worker each, so this
also exercises flpit's worker replacement (more workers while they wait, fewer again afterwards).

Each call waits 20-500 ms upstream. Faults: a call that outlasts the client's read timeout, and a
connection the upstream drops mid-response. A client that disconnects cannot stop blocking calls: they
finish, and the counters show that none is lost.
"""
from __future__ import annotations

import random
import threading
from collections.abc import Callable

import httpx
from flpit.task import AggregateError

from flpit.stoop import JSONResponse, Stoop, Task

CALLS_PER_REQUEST = 4
POOL_SIZE = 128
READ_TIMEOUT = 1.0  # a call slower than this fails with httpx.ReadTimeout

_lock = threading.Lock()
counters = {
    "fan_calls_started": 0, "fan_calls_finished": 0, "fan_calls_ok": 0,
    "fan_timeouts": 0, "fan_drops": 0, "fan_pool_timeouts": 0, "fan_other_errors": 0, "fan_httpcore_race": 0,
}


class HttpcoreRace(Exception):
    """httpcore 1.0.9's known free-threading race, counted apart from real failures.

    ``HTTP11Connection.has_expired`` reads ``self._expire_at`` twice; another thread can set it to None in
    between: ``TypeError: '>' not supported between instances of 'float' and 'NoneType'``. Not seen with the
    GIL; httpcore2 (httpx2) reads it once.
    """


def is_httpcore_race(error: BaseException) -> bool:
    if not isinstance(error, TypeError):
        return False
    frame = error.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    code = frame.tb_frame.f_code if frame is not None else None
    return code is not None and code.co_name == "has_expired" and code.co_filename.endswith("http11.py")


other_errors: list[str] = []  # the first few unprovoked failures, for the soak summary


def bump(name: str) -> None:
    with _lock:
        counters[name] += 1


def register(app: Stoop, upstream: str) -> Callable[[], dict[str, int]]:
    client = httpx.Client(
        base_url=upstream,
        timeout=httpx.Timeout(READ_TIMEOUT, connect=2.0, pool=5.0),
        limits=httpx.Limits(max_connections=POOL_SIZE, max_keepalive_connections=POOL_SIZE),
        trust_env=False,
    )

    def call(path: str) -> int:
        bump("fan_calls_started")
        try:
            response = client.get(path)
            response.raise_for_status()
            bump("fan_calls_ok")
            return len(response.content)
        except httpx.ReadTimeout:
            bump("fan_timeouts")
            raise
        except httpx.PoolTimeout:
            bump("fan_pool_timeouts")
            raise
        except httpx.RemoteProtocolError:
            bump("fan_drops")
            raise
        except TypeError as error:
            if not is_httpcore_race(error):
                bump("fan_other_errors")
                raise
            bump("fan_httpcore_race")
            raise HttpcoreRace(str(error)) from error
        except Exception as error:
            bump("fan_other_errors")
            with _lock:
                if len(other_errors) < 5:
                    other_errors.append(f"{path}: {type(error).__module__}.{type(error).__qualname__}: {error}"[:300])
            raise
        finally:
            bump("fan_calls_finished")

    def paths(fault: str) -> list[str]:
        result = [f"/work?ms={random.randint(20, 500)}" for _ in range(CALLS_PER_REQUEST)]
        if fault in ("timeout", "both"):
            result[0] = f"/work?ms={int(READ_TIMEOUT * 1000) + 500}"
        if fault in ("drop", "both"):
            result[1] = f"/drop?ms={random.randint(20, 200)}"
        return result

    def failed(error: Exception) -> JSONResponse:
        # when_all has waited for every call either way, so none is left running. flpit up to 0.4.2.dev10
        # raises an AggregateError from result()/await when several calls failed and the failure itself when
        # one did; later versions raise the first failure (exception() holds all). Handle both.
        failures = error.exceptions if isinstance(error, AggregateError) else (error,)
        if any(isinstance(failure, HttpcoreRace) for failure in failures):
            return JSONResponse({"failed": "httpcore-race"}, status_code=503)
        status = 504 if any(isinstance(failure, httpx.TimeoutException) for failure in failures) else 502
        return JSONResponse({"failed": [type(failure).__name__ for failure in failures]}, status_code=status)

    @app.get("/fanout")
    def fanout(fault: str = "none"):
        """Sync handler: the calls run on the thread pool and the handler blocks on when_all()."""
        calls = [Task.run(call, path) for path in paths(fault)]
        try:
            sizes = Task.when_all(*calls).result()
        except (httpx.HTTPError, HttpcoreRace, AggregateError) as error:
            return failed(error)
        return {"bytes": sum(sizes)}

    @app.get("/fanout_async")
    async def fanout_async(fault: str = "none"):
        """The same from an async handler: the request's own worker is free while the calls run."""
        calls = [Task.run(call, path) for path in paths(fault)]
        try:
            sizes = await Task.when_all(*calls)
        except (httpx.HTTPError, HttpcoreRace, AggregateError) as error:
            return failed(error)
        return {"bytes": sum(sizes)}

    def snapshot() -> dict[str, object]:
        with _lock:
            return {**counters, "fan_other_examples": list(other_errors)}

    return snapshot

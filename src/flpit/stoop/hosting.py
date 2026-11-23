"""Hosted services and health checks (.NET ``IHostedService`` / ``BackgroundService`` / HealthChecks)."""
from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from flpit.task import CancellationToken, CancellationTokenSource, Task

__all__ = [
    "HostedService",
    "BackgroundService",
    "HealthStatus",
    "HealthCheckResult",
    "HealthReport",
    "run_health_checks",
]

_LOG = logging.getLogger("flpit.stoop.hosting")


@runtime_checkable
class HostedService(Protocol):
    """Started after application startup, stopped before shutdown, in reverse order."""

    def start(self, token: CancellationToken) -> Any: ...

    def stop(self, token: CancellationToken) -> Any: ...


class BackgroundService:
    """Long-running work: override ``async def execute(self, stopping_token)``.

    ``execute`` runs as a flpit task. ``stop`` cancels ``stopping_token`` and
    waits (bounded by the host's shutdown timeout) for ``execute`` to finish.
    """

    def __init__(self) -> None:
        self._stopping: CancellationTokenSource | None = None
        self._task: Task[Any] | None = None

    async def execute(self, stopping_token: CancellationToken) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    @property
    def execute_task(self) -> Task[Any] | None:
        return self._task

    def start(self, token: CancellationToken) -> None:
        self._stopping = CancellationTokenSource()
        self._task = Task.run(self.execute, self._stopping.token)

    def stop(self, token: CancellationToken) -> None:
        if self._stopping is None or self._task is None:
            return
        self._stopping.cancel()
        task = self._task
        while not task.done() and not token.is_cancellation_requested:
            task.wait(0.01)
        if task.done() and not task.cancelled() and task.exception() is not None:
            _LOG.error("background service %s failed", type(self).__name__, exc_info=task.exception())


class HealthStatus(StrEnum):
    HEALTHY = "Healthy"
    DEGRADED = "Degraded"
    UNHEALTHY = "Unhealthy"


@dataclass(slots=True)
class HealthCheckResult:
    status: HealthStatus
    description: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def healthy(cls, description: str | None = None, **data: Any) -> HealthCheckResult:
        return cls(HealthStatus.HEALTHY, description, data)

    @classmethod
    def degraded(cls, description: str | None = None, **data: Any) -> HealthCheckResult:
        return cls(HealthStatus.DEGRADED, description, data)

    @classmethod
    def unhealthy(cls, description: str | None = None, **data: Any) -> HealthCheckResult:
        return cls(HealthStatus.UNHEALTHY, description, data)


@dataclass(slots=True)
class HealthReport:
    status: HealthStatus
    total_duration_ms: float
    entries: dict[str, dict[str, Any]]


_ORDER = {HealthStatus.HEALTHY: 0, HealthStatus.DEGRADED: 1, HealthStatus.UNHEALTHY: 2}


async def run_health_checks(
        checks: dict[str, Callable[..., Any]], token: CancellationToken, timeout: float | None = None,
) -> HealthReport:
    """Run all checks concurrently on the flpit pool (``Task.when_all``)."""
    started = time.perf_counter()
    names = list(checks)

    def run_one(check: Callable[..., Any]) -> Task[Any]:
        # Sync and async checks alike run on the pool; a 'token' parameter receives the request token.
        return Task.run(check, token=token, pass_token=True) if _takes_token(check) else Task.run(check)

    tasks = [run_one(checks[name]) for name in names]
    entries: dict[str, dict[str, Any]] = {}
    worst = HealthStatus.HEALTHY
    for name, task in zip(names, tasks, strict=True):
        check_started = time.perf_counter()
        try:
            if timeout is not None:
                outcome = await Task.when_any(task, Task.delay(timeout, token=token))
                if outcome is not task:
                    raise TimeoutError(f"health check timed out after {timeout}s")
            result = await task
            if isinstance(result, bool):
                result = HealthCheckResult.healthy() if result else HealthCheckResult.unhealthy()
            elif result is None:
                result = HealthCheckResult.healthy()
        except Exception as error:  # noqa: BLE001 - a failing check is an unhealthy result
            result = HealthCheckResult.unhealthy(f"{type(error).__name__}: {error}")
        entry: dict[str, Any] = {
            "status": result.status.value,
            "durationMs": round((time.perf_counter() - check_started) * 1000, 3),
        }
        if result.description:
            entry["description"] = result.description
        if result.data:
            entry["data"] = result.data
        entries[name] = entry
        if _ORDER[result.status] > _ORDER[worst]:
            worst = result.status
    return HealthReport(worst, round((time.perf_counter() - started) * 1000, 3), entries)


def _takes_token(check: Callable[..., Any]) -> bool:
    try:
        return "token" in inspect.signature(check).parameters
    except (TypeError, ValueError):
        return False

"""Periodic process-lifetime ownership for reconciliation rounds."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Final

from ci_coordinator.kernel import MonotonicClock
from ci_coordinator.observability import (
    BackgroundHealth,
    BackgroundHealthState,
    RuntimeDiagnosticObserver,
    RuntimeMetrics,
)
from ci_coordinator.reconciliation import ReconciliationScheduler, RoundCompletion
from ci_coordinator.reconciliation.scheduler import TickResult

# The server ends a responsive transaction after 60 seconds; this bound covers a silent one.
ROUND_TRANSACTION_TIMEOUT_SECONDS: Final = 90


class InitialReconciliationError(RuntimeError):
    """The runtime did not establish its initial reconciliation invariant."""


class ReconciliationRoundProgress:
    """Bound every transaction of a round and detect a round that completes none of them."""

    def __init__(
        self, *, transaction_seconds: float, stall_seconds: float, clock: MonotonicClock
    ) -> None:
        if not 0 < transaction_seconds < stall_seconds:
            raise ValueError("round transaction bound must be positive and below the stall bound")
        self._transaction_seconds = transaction_seconds
        self._stall_seconds = stall_seconds
        self._clock = clock
        self._advanced_at: float | None = None

    @asynccontextmanager
    async def transaction[T](
        self, unit_of_work: AbstractAsyncContextManager[T]
    ) -> AsyncIterator[T]:
        """Run one complete transaction, including its commit, inside the client-side bound."""
        async with asyncio.timeout(self._transaction_seconds), unit_of_work as transaction:
            yield transaction
        if self._advanced_at is not None:
            self._advanced_at = self._clock.now()

    def begin_round(self) -> None:
        self._advanced_at = self._clock.now()

    def end_round(self) -> None:
        self._advanced_at = None

    @property
    def stalled(self) -> bool:
        return (
            self._advanced_at is not None
            and self._clock.now() - self._advanced_at > self._stall_seconds
        )


class PeriodicReconciliationService:
    """Tick one single-flight scheduler until process shutdown."""

    def __init__(
        self,
        scheduler: ReconciliationScheduler,
        *,
        interval_seconds: float,
        startup_timeout_seconds: float,
        drain_timeout_seconds: float,
        progress: ReconciliationRoundProgress | None = None,
        metrics: RuntimeMetrics | None = None,
        diagnostics: RuntimeDiagnosticObserver | None = None,
    ) -> None:
        for value, name in (
            (interval_seconds, "reconciliation interval"),
            (startup_timeout_seconds, "reconciliation startup timeout"),
            (drain_timeout_seconds, "reconciliation drain timeout"),
        ):
            if type(value) not in {int, float} or value <= 0:
                raise ValueError(f"{name} must be positive")
        self._scheduler = scheduler
        self._interval_seconds = float(interval_seconds)
        self._startup_timeout_seconds = float(startup_timeout_seconds)
        self._drain_timeout_seconds = float(drain_timeout_seconds)
        self._progress = progress
        self._metrics = metrics
        self._diagnostics = diagnostics
        self._stop_signal = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._terminal_failure = False
        self._startup_complete = asyncio.Event()
        self._initial_completion = RoundCompletion.ABSENT
        self._round_healthy = False

    async def start(self) -> None:
        if self._loop_task is not None:
            raise RuntimeError("periodic reconciliation service cannot be restarted")
        self._loop_task = asyncio.create_task(self._run())
        try:
            async with asyncio.timeout(self._startup_timeout_seconds):
                await self._startup_complete.wait()
        except TimeoutError as error:
            self._round_healthy = False
            if self._diagnostics is not None:
                self._diagnostics.unexpected_failure("reconciliation_startup", error)
            raise InitialReconciliationError("initial reconciliation timed out") from None
        if self._initial_completion is not RoundCompletion.SUCCEEDED:
            raise InitialReconciliationError("initial reconciliation failed")

    async def stop(self) -> bool:
        self._stop_signal.set()
        shutdown = await self._scheduler.stop_and_drain(self._drain_timeout_seconds)
        if not shutdown.persistence_may_close:
            return False
        if self._loop_task is not None:
            await self._loop_task
        return True

    def background_health(self) -> BackgroundHealth:
        if self._terminal_failure:
            return BackgroundHealth(BackgroundHealthState.TERMINAL_FAILURE)
        if self._loop_task is None:
            return BackgroundHealth(BackgroundHealthState.STARTING)
        if self._stop_signal.is_set() or self._loop_task.done():
            return BackgroundHealth(BackgroundHealthState.STOPPED)
        stalled = self._progress is not None and self._progress.stalled
        return BackgroundHealth(
            BackgroundHealthState.HEALTHY
            if self._round_healthy and not stalled
            else BackgroundHealthState.DEGRADED
        )

    async def _run(self) -> None:
        first_round = True
        try:
            while not self._stop_signal.is_set():
                result = await self._scheduler.tick()
                if result is TickResult.STOPPED:
                    break
                if self._progress is not None:
                    self._progress.begin_round()
                completion = await self._scheduler.wait_for_active()
                if self._progress is not None:
                    self._progress.end_round()
                if first_round and self._stop_signal.is_set():
                    self._round_healthy = False
                    self._startup_complete.set()
                    return
                self._round_healthy = completion is RoundCompletion.SUCCEEDED
                if self._metrics is not None:
                    self._metrics.reconciliation_round(
                        "succeeded" if self._round_healthy else "failed"
                    )
                if first_round:
                    self._initial_completion = completion
                    self._startup_complete.set()
                    if not self._round_healthy:
                        return
                    first_round = False
                if self._stop_signal.is_set():
                    break
                try:
                    await asyncio.wait_for(
                        self._stop_signal.wait(),
                        timeout=self._interval_seconds,
                    )
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            self._terminal_failure = not self._stop_signal.is_set()
            self._startup_complete.set()
            raise
        except Exception as error:
            self._terminal_failure = True
            self._round_healthy = False
            if self._diagnostics is not None:
                self._diagnostics.unexpected_failure("reconciliation_loop", error)
        finally:
            self._startup_complete.set()

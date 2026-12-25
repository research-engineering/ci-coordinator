"""Bounded process isolation for GitHub webhook identity and payload admission."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from threading import Lock
from typing import Final, Literal

from anyio import BrokenWorkerProcess, CapacityLimiter
from anyio import to_process as _to_process

from ci_coordinator.api.http.webhook_ingress import (
    WebhookAdmissionUnavailable,
    WebhookHeaderLines,
    WebhookIngressCommand,
    WebhookIngressResult,
    WebhookPreparationOffered,
    WebhookRepositoryNotAdmitted,
)
from ci_coordinator.github_ingestion import (
    DeliveryUnavailable,
    IngestionRejection,
    PingDelivery,
    PreparedWebhookIngestion,
    SeedIngestion,
    WebhookIngestionProfile,
    WebhookIngestionStore,
    complete_webhook_ingestion,
    prepare_trusted_webhook_ingestion,
)
from ci_coordinator.github_ingestion.seeds import DynamicCiSeed
from ci_coordinator.identity_admission import (
    RejectedIdentity,
    RepositoryAdmission,
    verify_webhook_at,
)
from ci_coordinator.kernel import Clock, NoQueueAdmission

type _WorkerResult = PreparedWebhookIngestion | IngestionRejection | RejectedIdentity
type WebhookRefusalReason = Literal["busy", "store_unavailable", "worker_failed"]
# GitHub sends up to a few dozen deliveries for one push and does not retry a refused one.
MAXIMUM_WAITING_DELIVERIES: Final = 32
# Waiting deliveries must not take more database connections than one body lane used to hold.
_MAXIMUM_CONCURRENT_COMMITS: Final = 8
_WORKER_START_SECONDS: Final = 10.0
# One queue belongs to one instance; the gate keeps one worker for the whole process.
_PROCESS_ADMISSION_GATE = Lock()


def _start_worker() -> None:
    """Importing this module in the worker is the whole cost of a cold start."""


def _prepare_webhook_in_worker(
    headers: WebhookHeaderLines,
    raw_body: bytes,
    secret: str,
    verified_at: datetime,
    profile: WebhookIngestionProfile,
) -> _WorkerResult:
    trusted_webhook = verify_webhook_at(
        dict(headers),
        raw_body,
        secret,
        verified_at,
    )
    if isinstance(trusted_webhook, RejectedIdentity):
        return trusted_webhook
    return prepare_trusted_webhook_ingestion(trusted_webhook, raw_body, profile)


class ProcessWebhookAdmission:
    """Run one cancellable webhook admission at a time behind a bounded, timed queue."""

    def __init__(
        self,
        *,
        secret: str,
        profile: WebhookIngestionProfile,
        ingestion_store: WebhookIngestionStore,
        clock: Clock,
        maximum_wait_seconds: float,
        offer_preparation: Callable[[DynamicCiSeed], bool] | None = None,
        observe_refusal: Callable[[WebhookRefusalReason], None] | None = None,
        repository_admission: RepositoryAdmission | None = None,
        observe_unadmitted: Callable[[], None] | None = None,
    ) -> None:
        if type(secret) is not str or not secret:
            raise ValueError("webhook admission requires a non-empty secret")
        if type(maximum_wait_seconds) not in {int, float} or not 0 < maximum_wait_seconds <= 60:
            raise ValueError("webhook admission wait must be positive and bounded")
        self._secret = secret
        self._profile = profile
        self._ingestion_store = ingestion_store
        self._clock = clock
        self._maximum_wait_seconds = maximum_wait_seconds
        self._places = NoQueueAdmission(MAXIMUM_WAITING_DELIVERIES + 1)
        self._turn = asyncio.Lock()
        self._worker_capacity = CapacityLimiter(1)
        self._commit_capacity = CapacityLimiter(_MAXIMUM_CONCURRENT_COMMITS)
        self._offer_preparation = offer_preparation
        self._observe_refusal = observe_refusal
        self._repository_admission = repository_admission
        self._observe_unadmitted = observe_unadmitted

    async def prepare(self) -> None:
        """Start the worker before the first delivery; a failure leaves the start to it."""
        with suppress(BrokenWorkerProcess, OSError, TimeoutError):
            async with asyncio.timeout(_WORKER_START_SECONDS):
                await _to_process.run_sync(
                    _start_worker, cancellable=True, limiter=self._worker_capacity
                )

    async def aclose(self) -> None:
        """The event loop owns the worker process and stops it at shutdown."""

    async def __call__(self, command: WebhookIngressCommand, /) -> WebhookIngressResult:
        prepared = await self._prepared(command)
        if isinstance(
            prepared, WebhookAdmissionUnavailable | RejectedIdentity | IngestionRejection
        ):
            return prepared
        if not isinstance(prepared, PreparedWebhookIngestion):
            raise RuntimeError("webhook worker returned an unsupported admission result")
        if not self._admits_repository(prepared):
            if self._observe_unadmitted is not None:
                self._observe_unadmitted()
            return WebhookRepositoryNotAdmitted()
        async with self._commit_capacity:
            result = await complete_webhook_ingestion(prepared, self._ingestion_store)
        if isinstance(result, DeliveryUnavailable):
            self._refused("store_unavailable")
        if (
            isinstance(result, SeedIngestion)
            and self._offer_preparation is not None
            and self._offer_preparation(result.seed)
        ):
            return WebhookPreparationOffered()
        return result

    async def _prepared(
        self, command: WebhookIngressCommand
    ) -> _WorkerResult | WebhookAdmissionUnavailable:
        place = self._places.try_acquire()
        if place is None:
            return self._unavailable("busy")
        try:
            try:
                async with asyncio.timeout(self._maximum_wait_seconds):
                    await self._turn.acquire()
            except TimeoutError:
                return self._unavailable("busy")
            try:
                return await self._prepared_by_worker(command)
            finally:
                self._turn.release()
        finally:
            place.release()

    async def _prepared_by_worker(
        self, command: WebhookIngressCommand
    ) -> _WorkerResult | WebhookAdmissionUnavailable:
        if not _PROCESS_ADMISSION_GATE.acquire(blocking=False):
            return self._unavailable("busy")
        try:
            return await _to_process.run_sync(
                _prepare_webhook_in_worker,
                command.headers,
                command.raw_body,
                self._secret,
                self._clock.now(),
                self._profile,
                cancellable=True,
                limiter=self._worker_capacity,
            )
        except (BrokenWorkerProcess, OSError):
            return self._unavailable("worker_failed")
        finally:
            _PROCESS_ADMISSION_GATE.release()

    def _admits_repository(self, prepared: PreparedWebhookIngestion) -> bool:
        outcome = prepared.outcome
        if self._repository_admission is None or isinstance(outcome, PingDelivery):
            return True
        # App lifecycle events name no single repository, so no admission can cover them.
        repository = outcome.repository
        return repository is not None and self._repository_admission.admits(
            installation_id=repository.installation_id,
            repository_id=repository.repository_id,
            owner_id=prepared.repository_owner_id,
        )

    def _unavailable(self, reason: WebhookRefusalReason) -> WebhookAdmissionUnavailable:
        self._refused(reason)
        return WebhookAdmissionUnavailable()

    def _refused(self, reason: WebhookRefusalReason) -> None:
        if self._observe_refusal is not None:
            self._observe_refusal(reason)

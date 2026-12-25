from __future__ import annotations

import asyncio
import hmac
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

import pytest
from anyio import BrokenWorkerProcess, CapacityLimiter, open_process, to_process
from anyio.abc import Process
from prometheus_support import prometheus_samples

from ci_coordinator.api.http.webhook_ingress import (
    WebhookAdmissionUnavailable,
    WebhookIngressCommand,
    WebhookPreparationOffered,
    WebhookRepositoryNotAdmitted,
)
from ci_coordinator.github_ingestion import (
    DeliveryClaimed,
    DeliveryDuplicate,
    DeliveryIdempotencyResult,
    DeliveryStoreUnavailable,
    DurableWorkflowObservation,
    PingDelivery,
    PreparedWebhookIngestion,
    SeedIngestion,
    load_bundled_profile,
)
from ci_coordinator.github_ingestion.ports import PreparedDeliveryClaim
from ci_coordinator.github_ingestion.seeds import DynamicCiSeed
from ci_coordinator.identity_admission import RejectedIdentity, RepositoryAdmission
from ci_coordinator.kernel import FixedClock
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.runtime import webhook_admission
from ci_coordinator.runtime.webhook_admission import (
    _PROCESS_ADMISSION_GATE,
    MAXIMUM_WAITING_DELIVERIES,
    ProcessWebhookAdmission,
    _prepare_webhook_in_worker,
)

NOW = datetime(2026, 7, 14, 12, 0, tzinfo=UTC)
SECRET = "webhook-test-secret"
# Generous, because a worker process starts slowly on a loaded machine.
_WAIT_SECONDS = 30.0
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


@dataclass
class ClaimingDeliveries:
    claims: list[PreparedDeliveryClaim] = field(default_factory=list)

    async def commit(
        self,
        key: PreparedDeliveryClaim,
        observation: DurableWorkflowObservation | None,
    ) -> DeliveryIdempotencyResult:
        self.claims.append(key)
        assert observation is None
        return DeliveryClaimed(key.key)


def test_combined_worker_preserves_identity_and_prepares_no_durable_effect() -> None:
    command = webhook_command()

    prepared = _prepare_webhook_in_worker(
        command.headers,
        command.raw_body,
        SECRET,
        NOW,
        load_bundled_profile(),
    )

    assert isinstance(prepared, PreparedWebhookIngestion)
    assert prepared.provenance.delivery_id == "delivery-1"
    assert prepared.provenance.event_name == "push"


def test_signature_rejection_precedes_numeric_payload_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: object, **__: object) -> object:
        raise AssertionError("unauthenticated bytes must not reach payload parsing")

    monkeypatch.setattr(
        "ci_coordinator.runtime.webhook_admission.prepare_trusted_webhook_ingestion", fail
    )
    command = replace(webhook_command(), raw_body=b'{"value":1e9999999999999999999}')
    result = _prepare_webhook_in_worker(
        command.headers, command.raw_body, SECRET, NOW, load_bundled_profile()
    )
    assert isinstance(result, RejectedIdentity)


@pytest.mark.parametrize("event_name", ("push", "ping"))
def test_combined_worker_is_picklable_by_the_installed_anyio_runtime(event_name: str) -> None:
    async def scenario() -> object:
        command = webhook_command(event_name)
        return await to_process.run_sync(
            _prepare_webhook_in_worker,
            command.headers,
            command.raw_body,
            SECRET,
            NOW,
            load_bundled_profile(),
            cancellable=True,
            limiter=CapacityLimiter(1),
        )

    prepared = asyncio.run(scenario())
    assert isinstance(prepared, PreparedWebhookIngestion)
    assert prepared.provenance.event_name == event_name
    if event_name == "ping":
        assert isinstance(prepared.outcome, PingDelivery)


def test_process_admission_uses_one_cancellable_worker_then_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = webhook_command()
    profile = load_bundled_profile()
    prepared = _prepare_webhook_in_worker(command.headers, command.raw_body, SECRET, NOW, profile)
    assert isinstance(prepared, PreparedWebhookIngestion)
    calls: list[tuple[object, tuple[object, ...], bool, CapacityLimiter | None]] = []

    async def run_sync(
        function: object,
        *args: object,
        cancellable: bool = False,
        limiter: CapacityLimiter | None = None,
    ) -> object:
        calls.append((function, args, cancellable, limiter))
        return prepared

    monkeypatch.setattr(to_process, "run_sync", run_sync)
    deliveries = ClaimingDeliveries()
    admission = ProcessWebhookAdmission(
        secret=SECRET,
        profile=profile,
        ingestion_store=deliveries,
        clock=FixedClock(NOW),
        maximum_wait_seconds=_WAIT_SECONDS,
    )

    result = asyncio.run(admission(command))

    assert isinstance(result, SeedIngestion)
    assert len(deliveries.claims) == 1
    assert len(calls) == 1
    function, args, cancellable, limiter = calls[0]
    assert function is _prepare_webhook_in_worker
    assert args == (command.headers, command.raw_body, SECRET, NOW, profile)
    assert cancellable is True
    assert limiter is not None
    assert limiter.total_tokens == 1


def test_another_admission_of_the_process_is_refused_instead_of_starting_a_second_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        command = webhook_command()
        profile = load_bundled_profile()
        prepared = _prepare_webhook_in_worker(
            command.headers, command.raw_body, SECRET, NOW, profile
        )
        assert isinstance(prepared, PreparedWebhookIngestion)
        started = asyncio.Event()
        release = asyncio.Event()

        async def run_sync(*_: object, **__: object) -> object:
            started.set()
            await release.wait()
            return prepared

        monkeypatch.setattr(to_process, "run_sync", run_sync)
        first = asyncio.create_task(_admission(ClaimingDeliveries())(command))
        await started.wait()

        rejected = await _admission(ClaimingDeliveries())(command)

        assert isinstance(rejected, WebhookAdmissionUnavailable)
        release.set()
        assert isinstance(await first, SeedIngestion)

    asyncio.run(scenario())


def test_overlapping_deliveries_wait_in_order_up_to_the_declared_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _HeldWorker()
    monkeypatch.setattr(to_process, "run_sync", worker)
    deliveries = ClaimingDeliveries()
    refusals: list[str] = []
    admission = _admission(deliveries, observe_refusal=refusals.append)
    admitted = 1 + MAXIMUM_WAITING_DELIVERIES

    async def scenario() -> None:
        tasks = [
            asyncio.create_task(admission(webhook_command(delivery_id=f"delivery-{index}")))
            for index in range(admitted)
        ]
        await worker.started.wait()

        for _ in range(2):
            overflow = await asyncio.wait_for(
                admission(webhook_command(delivery_id="overflow")), timeout=10
            )
            assert isinstance(overflow, WebhookAdmissionUnavailable)
        assert refusals == ["busy", "busy"]

        worker.release.set()
        assert all(isinstance(result, SeedIngestion) for result in await asyncio.gather(*tasks))

        after = await admission(webhook_command(delivery_id="after"))
        assert isinstance(after, SeedIngestion)

    asyncio.run(scenario())
    assert worker.maximum_active == 1
    assert [claim.key.delivery_id for claim in deliveries.claims] == [
        *(f"delivery-{index}" for index in range(admitted)),
        "after",
    ]
    assert refusals == ["busy", "busy"]


def test_a_waiting_delivery_is_refused_as_busy_when_its_wait_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _HeldWorker()
    monkeypatch.setattr(to_process, "run_sync", worker)
    refusals: list[str] = []
    admission = _admission(
        ClaimingDeliveries(), maximum_wait_seconds=0.01, observe_refusal=refusals.append
    )

    async def scenario() -> None:
        active = asyncio.create_task(admission(webhook_command()))
        await worker.started.wait()

        expired = await asyncio.wait_for(admission(webhook_command()), timeout=10)
        assert isinstance(expired, WebhookAdmissionUnavailable)
        assert refusals == ["busy"]

        # The limit covers waiting only: the delivery that runs is not interrupted.
        worker.release.set()
        assert isinstance(await active, SeedIngestion)
        assert isinstance(await admission(webhook_command()), SeedIngestion)

    asyncio.run(scenario())
    assert refusals == ["busy"]


def test_a_cancelled_waiting_delivery_returns_its_place_and_reaches_no_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _HeldWorker()
    monkeypatch.setattr(to_process, "run_sync", worker)
    deliveries = ClaimingDeliveries()
    refusals: list[str] = []
    admission = _admission(deliveries, observe_refusal=refusals.append)

    async def scenario() -> None:
        tasks = [
            asyncio.create_task(admission(webhook_command(delivery_id=f"delivery-{index}")))
            for index in range(1 + MAXIMUM_WAITING_DELIVERIES)
        ]
        await worker.started.wait()
        cancelled = tasks.pop(1)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled

        tasks.append(asyncio.create_task(admission(webhook_command(delivery_id="successor"))))
        await asyncio.sleep(0)
        worker.release.set()
        assert all(isinstance(result, SeedIngestion) for result in await asyncio.gather(*tasks))

    asyncio.run(scenario())
    assert refusals == []
    delivered = [claim.key.delivery_id for claim in deliveries.claims]
    assert "delivery-1" not in delivered
    assert delivered[-1] == "successor"


def test_waiting_deliveries_do_not_widen_the_concurrent_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inline(function: Callable[..., object], *arguments: object, **_: object) -> object:
        return function(*arguments)

    class SlowStore(ClaimingDeliveries):
        active = 0
        maximum_active = 0

        async def commit(
            self, key: PreparedDeliveryClaim, observation: DurableWorkflowObservation | None
        ) -> DeliveryIdempotencyResult:
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
            for _ in range(100):
                await asyncio.sleep(0)
            self.active -= 1
            return await super().commit(key, observation)

    monkeypatch.setattr(to_process, "run_sync", inline)
    store = SlowStore()
    admission = _admission(store)

    async def scenario() -> None:
        results = await asyncio.gather(
            *(admission(webhook_command(delivery_id=f"delivery-{index}")) for index in range(24))
        )
        assert all(isinstance(result, SeedIngestion) for result in results)

    asyncio.run(scenario())
    assert store.maximum_active == 8


def test_prepared_worker_process_serves_the_first_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[object] = []

    async def observed_open_process(*arguments: Any, **options: Any) -> Process:
        started.append(arguments)
        return await open_process(*arguments, **options)

    monkeypatch.setattr("anyio.to_process.open_process", observed_open_process)
    admission = _admission(ClaimingDeliveries())

    async def scenario() -> None:
        await admission.prepare()
        assert len(started) == 1
        assert isinstance(await admission(webhook_command()), SeedIngestion)
        assert len(started) == 1
        await admission.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [BrokenWorkerProcess, OSError, None])
def test_a_worker_that_cannot_start_early_leaves_admission_available(
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception] | None
) -> None:
    async def fail(*_: object, **__: object) -> object:
        if failure is not None:
            raise failure
        return await asyncio.Event().wait()

    async def inline(function: Callable[..., object], *arguments: object, **_: object) -> object:
        return function(*arguments)

    monkeypatch.setattr(webhook_admission, "_WORKER_START_SECONDS", 0.01)
    monkeypatch.setattr(to_process, "run_sync", fail)
    refusals: list[str] = []
    admission = _admission(ClaimingDeliveries(), observe_refusal=refusals.append)

    async def scenario() -> None:
        await admission.prepare()
        monkeypatch.setattr(to_process, "run_sync", inline)
        assert isinstance(await admission(webhook_command()), SeedIngestion)

    asyncio.run(scenario())
    assert refusals == []


@pytest.mark.parametrize("wait", [0, -1, 61, float("nan"), True, "4"])
def test_the_wait_of_a_delivery_must_be_positive_and_bounded(wait: Any) -> None:
    with pytest.raises(ValueError, match="wait must be positive and bounded"):
        _admission(ClaimingDeliveries(), maximum_wait_seconds=wait)


@pytest.mark.parametrize("cause", ["busy", "worker_failed", "store_unavailable", None])
def test_each_unavailable_delivery_is_counted_under_its_own_cause(
    monkeypatch: pytest.MonkeyPatch, cause: str | None
) -> None:
    command = webhook_command()
    profile = load_bundled_profile()
    prepared = _prepare_webhook_in_worker(command.headers, command.raw_body, SECRET, NOW, profile)

    async def run_sync(*_: object, **__: object) -> object:
        if cause == "worker_failed":
            raise BrokenWorkerProcess
        return prepared

    class Store(ClaimingDeliveries):
        async def commit(
            self, key: PreparedDeliveryClaim, observation: DurableWorkflowObservation | None
        ) -> DeliveryIdempotencyResult:
            if cause == "store_unavailable":
                return DeliveryStoreUnavailable()
            return await super().commit(key, observation)

    monkeypatch.setattr(to_process, "run_sync", run_sync)
    metrics = RuntimeMetrics()
    admission = ProcessWebhookAdmission(
        secret=SECRET,
        profile=profile,
        ingestion_store=Store(),
        clock=FixedClock(NOW),
        maximum_wait_seconds=_WAIT_SECONDS,
        observe_refusal=metrics.webhook_refused,
    )

    with _PROCESS_ADMISSION_GATE if cause == "busy" else nullcontext():
        result = asyncio.run(admission(command))

    assert isinstance(result, SeedIngestion) is (cause is None)
    samples = prometheus_samples(metrics)
    assert {
        reason: samples[("ci_coordinator_webhook_refusals_total", (("reason", reason),))]
        for reason in ("busy", "worker_failed", "store_unavailable", "other")
    } == {
        reason: int(reason == cause)
        for reason in ("busy", "worker_failed", "store_unavailable", "other")
    }


def test_cancelled_admission_releases_the_process_gate_for_the_next_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        command = webhook_command()
        prepared = _prepare_webhook_in_worker(
            command.headers, command.raw_body, SECRET, NOW, load_bundled_profile()
        )
        started = asyncio.Event()
        cancelled_deliveries = ClaimingDeliveries()

        async def run_until_cancelled(*_: object, **__: object) -> object:
            started.set()
            return await asyncio.Event().wait()

        async def run_sync(*_: object, **__: object) -> object:
            return prepared

        monkeypatch.setattr(to_process, "run_sync", run_until_cancelled)
        cancelled = asyncio.create_task(_admission(cancelled_deliveries)(command))
        await started.wait()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert cancelled_deliveries.claims == []

        monkeypatch.setattr(to_process, "run_sync", run_sync)
        accepted = ClaimingDeliveries()
        assert isinstance(await _admission(accepted)(command), SeedIngestion)
        assert len(accepted.claims) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_type", [BrokenWorkerProcess, OSError])
def test_worker_failure_is_typed_unavailability(
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[Exception],
) -> None:
    async def run_sync(*_: object, **__: object) -> object:
        raise failure_type

    monkeypatch.setattr(to_process, "run_sync", run_sync)

    result = asyncio.run(_admission(ClaimingDeliveries())(webhook_command()))

    assert isinstance(result, WebhookAdmissionUnavailable)


class _HeldWorker:
    """Replace the worker process and hold its first admission until the test releases it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.active = 0
        self.maximum_active = 0

    async def __call__(
        self, function: Callable[..., object], *arguments: object, **_: object
    ) -> object:
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        try:
            self.started.set()
            await self.release.wait()
            await asyncio.sleep(0)
            return function(*arguments)
        finally:
            self.active -= 1


def _admission(
    deliveries: ClaimingDeliveries,
    *,
    maximum_wait_seconds: float = _WAIT_SECONDS,
    observe_refusal: Callable[[str], None] | None = None,
) -> ProcessWebhookAdmission:
    return ProcessWebhookAdmission(
        secret=SECRET,
        profile=load_bundled_profile(),
        ingestion_store=deliveries,
        clock=FixedClock(NOW),
        maximum_wait_seconds=maximum_wait_seconds,
        observe_refusal=observe_refusal,
    )


def webhook_command(
    event_name: str = "push",
    *,
    owner: bytes = b'{"login":"example"}',
    delivery_id: str = "delivery-1",
) -> WebhookIngressCommand:
    body = (
        b'{"installation":{"id":1},"repository":{"id":2,"name":"ci","owner":'
        + owner
        + b'},"ref":"refs/heads/main","before":"'
        + BASE_SHA.encode()
        + b'","after":"'
        + HEAD_SHA.encode()
        + b'","deleted":false}'
    )
    if event_name == "ping":
        body = b'{"zen":"bounded","hook_id":7,"hook":{"type":"App","id":7}}'
    digest = hmac.new(SECRET.encode(), body, sha256).hexdigest()
    return WebhookIngressCommand(
        headers=(
            ("x-github-delivery", (delivery_id,)),
            ("x-github-event", (event_name,)),
            ("x-hub-signature-256", (f"sha256={digest}",)),
        ),
        raw_body=body,
    )


@pytest.mark.parametrize("storage", ["committed", "duplicate", "unavailable"])
@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("event_name", ["push", "ping"])
def test_preparation_is_offered_only_after_successful_delivery_commit(
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    accepted: bool,
    event_name: str,
) -> None:
    command = webhook_command(event_name)
    profile = load_bundled_profile()
    prepared = _prepare_webhook_in_worker(command.headers, command.raw_body, SECRET, NOW, profile)
    assert isinstance(prepared, PreparedWebhookIngestion)
    order: list[str] = []

    async def run_sync(*_: object, **__: object) -> object:
        return prepared

    class Store:
        async def commit(
            self, key: PreparedDeliveryClaim, observation: DurableWorkflowObservation | None
        ) -> DeliveryIdempotencyResult:
            del observation
            order.append("commit")
            if storage == "duplicate":
                return DeliveryDuplicate(key.key)
            if storage == "unavailable":
                return DeliveryStoreUnavailable()
            return DeliveryClaimed(key.key)

    def offer(_: DynamicCiSeed) -> bool:
        assert order == ["commit"]
        order.append("offer")
        return accepted

    monkeypatch.setattr(to_process, "run_sync", run_sync)
    ingress = ProcessWebhookAdmission(
        secret=SECRET,
        profile=profile,
        ingestion_store=Store(),
        clock=FixedClock(NOW),
        maximum_wait_seconds=_WAIT_SECONDS,
        offer_preparation=offer,
    )
    result = asyncio.run(ingress(command))
    offered = storage == "committed" and event_name == "push"
    assert order == (["commit", "offer"] if offered else ["commit"])
    assert isinstance(result, WebhookPreparationOffered) is (offered and accepted)
    if storage == "committed" and event_name == "ping":
        assert isinstance(result, PingDelivery)
    elif storage == "committed" and not accepted:
        assert isinstance(result, SeedIngestion)


@pytest.mark.parametrize(
    ("owner", "admission", "admitted"),
    [
        (b'{"login":"example","id":9}', RepositoryAdmission(frozenset(), frozenset({9})), True),
        (b'{"login":"example","id":8}', RepositoryAdmission(frozenset(), frozenset({9})), False),
        (b'{"login":"example","id":"9"}', RepositoryAdmission(frozenset(), frozenset({9})), False),
        (b'{"login":"example"}', RepositoryAdmission(frozenset(), frozenset({9})), False),
        (b'{"login":"example"}', RepositoryAdmission(frozenset({(1, 2)}), frozenset()), True),
        (b'{"login":"example"}', RepositoryAdmission(frozenset({(2, 1)}), frozenset()), False),
    ],
    ids=["owner", "other-owner", "text-owner", "no-owner", "scope", "swapped-scope"],
)
def test_repository_admission_uses_only_signed_identities_and_precedes_the_store(
    monkeypatch: pytest.MonkeyPatch,
    owner: bytes,
    admission: RepositoryAdmission,
    admitted: bool,
) -> None:
    async def inline(function: Callable[..., object], *arguments: object, **_: object) -> object:
        return function(*arguments)

    monkeypatch.setattr(to_process, "run_sync", inline)
    deliveries = ClaimingDeliveries()
    offers: list[DynamicCiSeed] = []

    def offer(seed: DynamicCiSeed) -> bool:
        offers.append(seed)
        return True

    unadmitted: list[None] = []
    refusals: list[str] = []
    ingress = ProcessWebhookAdmission(
        secret=SECRET,
        profile=load_bundled_profile(),
        ingestion_store=deliveries,
        clock=FixedClock(NOW),
        maximum_wait_seconds=_WAIT_SECONDS,
        offer_preparation=offer,
        observe_refusal=refusals.append,
        repository_admission=admission,
        observe_unadmitted=lambda: unadmitted.append(None),
    )

    result = asyncio.run(ingress(webhook_command(owner=owner)))

    assert isinstance(
        result, WebhookPreparationOffered if admitted else WebhookRepositoryNotAdmitted
    )
    assert len(deliveries.claims) == len(offers) == int(admitted)
    assert (len(unadmitted), refusals) == (int(not admitted), [])

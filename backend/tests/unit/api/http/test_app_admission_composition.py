"""Overload and deadline bounds of the composed application, not of one middleware."""

from __future__ import annotations

import asyncio
import hmac
import json
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Never
from unittest.mock import AsyncMock

import pytest
from anyio import to_process
from control_plane_http_support import (
    StaticControlPlaneAuthenticator,
    StaticMutationAdmission,
    StaticRoleAdmission,
    human_principal,
)
from fastapi import FastAPI, Request
from http_edge_support import every_http_route_dependency
from prometheus_support import prometheus_samples
from starlette.types import Message, Scope

from ci_coordinator.api.http.app import (
    CONFIG_MUTATION_REQUEST_CONCURRENCY_LIMIT,
    PROVIDER_QUERY_REQUEST_CONCURRENCY_LIMIT,
    READINESS_REQUEST_CONCURRENCY_LIMIT,
    WORKBENCH_QUERY_REQUEST_CONCURRENCY_LIMIT,
    create_app,
)
from ci_coordinator.api.http.body_limits import MAX_CONCURRENT_BODY_REQUESTS
from ci_coordinator.api.http.dependencies import (
    ConfigManagementRouteDependencies,
    GitHubWebhookRouteDependencies,
    GovernanceBaselineRouteDependencies,
    GovernanceComparisonRouteDependencies,
    GovernanceObservationRouteDependencies,
    HttpRouteDependencies,
    InvalidCredential,
    ObservabilityRouteDependencies,
    OperatorControlsRouteDependencies,
    ProviderInventoryRouteDependencies,
    WorkbenchRouteDependencies,
)
from ci_coordinator.api.http.routers import github_webhooks
from ci_coordinator.api.http.routers.config_management import (
    CONFIG_EPOCHS_PATH,
    CONFIG_VALIDATIONS_PATH,
)
from ci_coordinator.api.http.routers.control_plane_identity import KEYCLOAK_BACK_CHANNEL_LOGOUT_PATH
from ci_coordinator.api.http.routers.github_webhooks import github_webhook_body_limit
from ci_coordinator.api.http.routers.observability import READINESS_PATH, VERSIONED_READINESS_PATH
from ci_coordinator.api.http.routers.operator_controls import (
    MAX_OPERATOR_OVERRIDE_BODY_BYTES,
    OPERATOR_OVERRIDE_PATH,
)
from ci_coordinator.api.http.webhook_ingress import (
    WebhookAdmissionUnavailable,
    WebhookIngressCommand,
    WebhookIngressResult,
)
from ci_coordinator.control_plane_identity import KeycloakEvidenceRejected
from ci_coordinator.github_ingestion import (
    DeliveryClaimed,
    DeliveryIdempotencyResult,
    DurableWorkflowObservation,
    load_bundled_profile,
)
from ci_coordinator.github_ingestion.ports import PreparedDeliveryClaim
from ci_coordinator.kernel import FixedClock
from ci_coordinator.observability import ReadinessStatus, RuntimeMetrics
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable
from ci_coordinator.runtime import webhook_admission

type _Response = tuple[int, object]
type _HttpRequest = tuple[str, str, bytes | None]

_VALIDATION = (
    "POST",
    CONFIG_VALIDATIONS_PATH,
    b'{"schemaVersion":"ci-config-epoch-validation/v1","sourceFormat":"json","source":"{}"}',
)
_REGISTRATION = (
    "POST",
    CONFIG_EPOCHS_PATH,
    b'{"schemaVersion":"ci-config-epoch-registration/v1","sourceFormat":"json","source":"{}",'
    b'"operationId":"register"}',
)
_OVERRIDE = (
    "POST",
    OPERATOR_OVERRIDE_PATH,
    b'{"schemaVersion":"operator-override/v1","kind":"disable_omission","installationId":1,'
    b'"repositoryId":2,"operationId":"override","reason":"reason"}',
)
_WEBHOOK_SIGNATURE = (b"x-hub-signature-256", b"sha256=" + b"a" * 64)
_REPOSITORY = "/api/v1/workbench/repositories/1/2"
_WORKBENCH_QUERIES = (
    ("GET", _REPOSITORY, b""),
    ("GET", f"{_REPOSITORY}/governance-baselines", b""),
)
_PROVIDER_QUERIES = (
    ("GET", "/api/v1/workbench/installations", b""),
    ("GET", "/api/v1/workbench/installations/1/repositories", b""),
    ("GET", f"{_REPOSITORY}/governance-observation", b""),
    ("GET", f"{_REPOSITORY}/governance-comparison", b""),
)


class _HeldWork:
    """One admitted unit of downstream work that ends only when the test releases it."""

    def __init__(self) -> None:
        self.entered: asyncio.Queue[None] = asyncio.Queue()
        self.release = asyncio.Event()

    async def authenticate(self, request: Request) -> InvalidCredential:
        del request
        await self._hold()
        return InvalidCredential()

    async def __call__(self) -> ReadinessStatus:
        await self._hold()
        return ReadinessStatus(True, ())

    async def verify_back_channel_logout(self, token: str) -> Never:
        await self._hold()
        raise KeycloakEvidenceRejected(token)

    async def admit_webhook(self, command: WebhookIngressCommand, /) -> WebhookIngressResult:
        del command
        await self._hold()
        return WebhookAdmissionUnavailable()

    async def _hold(self) -> None:
        self.entered.put_nowait(None)
        await self.release.wait()


def test_composed_application_bounds_concurrent_readiness_probes() -> None:
    work = _HeldWork()
    app = create_app(
        HttpRouteDependencies(
            observability=ObservabilityRouteDependencies(work, RuntimeMetrics()),
        ),
        request_timeout_seconds=30,
        include_operator_ui=False,
    )
    probes = (("GET", READINESS_PATH, b""), ("GET", VERSIONED_READINESS_PATH, b""))

    rejected, completed = asyncio.run(
        _request_during_held_work(app, work, held=probes * 2, extra=probes[0])
    )

    assert len(probes) * 2 == READINESS_REQUEST_CONCURRENCY_LIMIT
    assert rejected == (503, {"ok": False, "status": "not_ready"})
    assert completed == [(200, {"ok": True, "status": "ready"})] * 4


def test_composed_application_bounds_concurrent_config_mutations() -> None:
    work = _HeldWork()
    app = create_app(
        HttpRouteDependencies(
            config_management=ConfigManagementRouteDependencies(
                authenticator=work,
                role_admission=StaticRoleAdmission(),
                mutation_admission=StaticMutationAdmission(),
                admission=AsyncMock(),
                queries=AsyncMock(),
                use_case=AsyncMock(),
            )
        ),
        request_timeout_seconds=30,
        include_operator_ui=False,
    )
    mutations = (_VALIDATION, _REGISTRATION)

    rejected, completed = asyncio.run(
        _request_during_held_work(app, work, held=mutations, extra=_VALIDATION)
    )

    assert len(mutations) == CONFIG_MUTATION_REQUEST_CONCURRENCY_LIMIT
    assert rejected == (503, {"ok": False, "error": "overloaded", "diagnostics": []})
    assert [status for status, _ in completed] == [401, 401]


@pytest.mark.parametrize("extra", _WORKBENCH_QUERIES, ids=lambda request: request[1])
def test_composed_application_bounds_concurrent_workbench_queries(extra: _HttpRequest) -> None:
    work = _HeldWork()

    rejected, completed = asyncio.run(
        _request_during_held_work(
            _operator_query_app(work), work, held=_WORKBENCH_QUERIES * 2, extra=extra
        )
    )

    assert len(_WORKBENCH_QUERIES) * 2 == WORKBENCH_QUERY_REQUEST_CONCURRENCY_LIMIT
    assert rejected == (503, {"ok": False, "error": "overloaded"})
    assert completed == [(401, {"ok": False, "error": "unauthenticated"})] * 4


@pytest.mark.parametrize("extra", _PROVIDER_QUERIES, ids=lambda request: request[1])
def test_composed_application_bounds_concurrent_provider_queries(extra: _HttpRequest) -> None:
    work = _HeldWork()

    rejected, completed = asyncio.run(
        _request_during_held_work(
            _operator_query_app(work), work, held=_PROVIDER_QUERIES, extra=extra
        )
    )

    assert len(_PROVIDER_QUERIES) == PROVIDER_QUERY_REQUEST_CONCURRENCY_LIMIT
    assert rejected == (503, {"ok": False, "error": "overloaded", "retryAfterSeconds": None})
    assert (
        completed
        == [(401, {"ok": False, "error": "unauthenticated", "retryAfterSeconds": None})] * 4
    )


def test_composed_application_keeps_operator_query_classes_independent() -> None:
    work = _HeldWork()

    admitted, _ = asyncio.run(
        _request_during_held_work(
            _operator_query_app(work), work, held=_PROVIDER_QUERIES, extra=_WORKBENCH_QUERIES[0]
        )
    )

    assert admitted == (401, {"ok": False, "error": "unauthenticated"})


@pytest.mark.parametrize("query", _PROVIDER_QUERIES, ids=lambda request: request[1])
def test_composed_application_reports_provider_failures_in_the_route_contract(
    query: _HttpRequest,
) -> None:
    unavailable = (503, {"ok": False, "error": "unavailable", "retryAfterSeconds": None})
    provider = _FailedProvider()
    failed = _operator_query_app(
        StaticControlPlaneAuthenticator(human_principal()), use_case=provider
    )
    expired = _operator_query_app(_HeldWork(), request_timeout_seconds=1)

    async def scenario() -> tuple[_Response, _Response]:
        return await _send(failed, query), await asyncio.wait_for(_send(expired, query), 1.5)

    assert asyncio.run(scenario()) == (unavailable, unavailable)
    assert provider.calls == 1


def test_composed_application_bounds_concurrent_back_channel_logouts() -> None:
    work = _HeldWork()
    app = create_app(
        every_http_route_dependency({"back_channel_logout_tokens": work}),
        request_timeout_seconds=30,
        include_operator_ui=False,
    )
    logout = ("POST", KEYCLOAK_BACK_CHANNEL_LOGOUT_PATH, b"logout_token=signed-token")

    rejected, completed = asyncio.run(
        _request_during_held_work(
            app,
            work,
            held=(logout,) * MAX_CONCURRENT_BODY_REQUESTS,
            extra=logout,
            content_type=b"application/x-www-form-urlencoded",
        )
    )

    assert rejected == (503, {"ok": False, "error": "overloaded"})
    assert (
        completed
        == [(400, {"ok": False, "error": "invalid_logout"})] * MAX_CONCURRENT_BODY_REQUESTS
    )


def test_composed_application_applies_its_retained_body_budget() -> None:
    work = _HeldWork()
    app = _override_app(work, maximum_retained_body_bytes=MAX_OPERATOR_OVERRIDE_BODY_BYTES)
    method, path, body = _OVERRIDE
    largest = (method, path, body.ljust(MAX_OPERATOR_OVERRIDE_BODY_BYTES))

    rejected, completed = asyncio.run(
        _request_during_held_work(app, work, held=(largest,), extra=_OVERRIDE)
    )

    assert rejected == (503, {"ok": False, "error": "overloaded"})
    assert completed == [(401, {"ok": False, "error": "unauthenticated"})]


def test_composed_application_deadline_covers_body_reception() -> None:
    work = _HeldWork()
    app = _override_app(work, request_timeout_seconds=1)
    method, path, _ = _OVERRIDE

    async def scenario() -> _Response:
        return await asyncio.wait_for(_send(app, (method, path, None)), timeout=1.5)

    assert asyncio.run(scenario()) == (503, {"ok": False, "error": "unavailable"})
    assert work.entered.empty()


def test_composed_webhook_deadline_ends_while_github_still_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert github_webhooks.GITHUB_WEBHOOK_TIMEOUT_SECONDS < 10
    monkeypatch.setattr(github_webhooks, "GITHUB_WEBHOOK_TIMEOUT_SECONDS", 1)

    async def stalled(_: WebhookIngressCommand, /) -> WebhookIngressResult:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    app = create_app(
        HttpRouteDependencies(webhook=GitHubWebhookRouteDependencies(webhook_ingress=stalled)),
        request_timeout_seconds=15,
        include_operator_ui=False,
    )

    async def scenario() -> _Response:
        return await asyncio.wait_for(
            _send(app, ("POST", "/webhooks/github", b"{}"), headers=(_WEBHOOK_SIGNATURE,)),
            timeout=3,
        )

    assert asyncio.run(scenario()) == (
        503,
        {"ok": False, "error": "webhook ingestion unavailable"},
    )


def test_composed_webhook_lane_is_wider_than_the_queue_worker_and_running_commits() -> None:
    limit = github_webhooks.GITHUB_WEBHOOK_MAXIMUM_CONCURRENT_REQUESTS
    commits = webhook_admission._MAXIMUM_CONCURRENT_COMMITS
    # While commits keep up, a delivery over the queue reaches the admission and is counted.
    assert 1 + webhook_admission.MAXIMUM_WAITING_DELIVERIES + commits < limit
    work = _HeldWork()
    delivery = ("POST", "/webhooks/github", b"{}")

    rejected, completed = asyncio.run(
        _request_during_held_work(
            _webhook_app(work),
            work,
            held=(delivery,) * limit,
            extra=delivery,
            headers=(_WEBHOOK_SIGNATURE,),
        )
    )

    assert rejected == (503, {"ok": False, "error": "webhook ingestion overloaded"})
    assert completed == [(503, {"ok": False, "error": "webhook ingestion unavailable"})] * limit


def test_composed_webhooks_that_wait_for_a_commit_fill_the_lane_without_a_busy_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _HeldWork()

    async def prepare(function: Callable[..., object], *arguments: object, **_: object) -> object:
        work.entered.put_nowait(None)
        return function(*arguments)

    class SlowStore:
        async def commit(
            self, claim: PreparedDeliveryClaim, observation: DurableWorkflowObservation | None
        ) -> DeliveryIdempotencyResult:
            del observation
            await work.release.wait()
            return DeliveryClaimed(claim.key)

    monkeypatch.setattr(to_process, "run_sync", prepare)
    metrics = RuntimeMetrics()
    secret = "webhook-test-secret"
    app = create_app(
        HttpRouteDependencies(
            observability=ObservabilityRouteDependencies(work, metrics),
            webhook=GitHubWebhookRouteDependencies(
                webhook_ingress=webhook_admission.ProcessWebhookAdmission(
                    secret=secret,
                    profile=load_bundled_profile(),
                    ingestion_store=SlowStore(),
                    clock=FixedClock(datetime(2026, 7, 14, 12, 0, tzinfo=UTC)),
                    maximum_wait_seconds=4,
                    observe_refusal=metrics.webhook_refused,
                )
            ),
        ),
        request_timeout_seconds=30,
        include_operator_ui=False,
    )
    limit = github_webhooks.GITHUB_WEBHOOK_MAXIMUM_CONCURRENT_REQUESTS
    body = b'{"zen":"bounded","hook_id":7,"hook":{"type":"App","id":7}}'
    delivery = ("POST", "/webhooks/github", body)
    signature = "sha256=" + hmac.new(secret.encode(), body, sha256).hexdigest()

    rejected, completed = asyncio.run(
        _request_during_held_work(
            app,
            work,
            held=(delivery,) * limit,
            extra=delivery,
            headers=(
                (b"x-github-delivery", b"delivery-1"),
                (b"x-github-event", b"ping"),
                (b"x-hub-signature-256", signature.encode()),
            ),
        )
    )

    assert rejected == (503, {"ok": False, "error": "webhook ingestion overloaded"})
    assert [status for status, _ in completed] == [200] * limit
    samples = prometheus_samples(metrics)
    refusals = "ci_coordinator_webhook_refusals_total"
    # The alert for unavailable deliveries watches the 5xx answers that are not busy.
    assert {labels: value for (name, labels), value in samples.items() if name == refusals} == {
        (("reason", reason),): 0
        for reason in ("busy", "other", "store_unavailable", "worker_failed")
    }
    failed = (("method", "POST"), ("route", "/webhooks/github"), ("status_class", "5xx"))
    assert samples[("ci_coordinator_http_requests_total", failed)] == 1


def test_composed_waiting_webhooks_leave_body_memory_to_the_other_routes() -> None:
    work = _HeldWork()
    app = _webhook_app(work)
    share = github_webhook_body_limit().maximum_body_bytes
    quarter = ("POST", "/webhooks/github", b" " * (share // 4))
    method, path, body = _OVERRIDE
    other = (method, path, body.ljust(MAX_OPERATOR_OVERRIDE_BODY_BYTES))

    async def scenario() -> tuple[_Response, _Response, list[_Response]]:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            held = [
                group.create_task(_send(app, quarter, headers=(_WEBHOOK_SIGNATURE,)))
                for _ in range(4)
            ]
            for _ in held:
                await work.entered.get()
            excess = await _send(app, quarter, headers=(_WEBHOOK_SIGNATURE,))
            admitted = group.create_task(_send(app, other))
            await work.entered.get()
            work.release.set()
        return excess, admitted.result(), [task.result() for task in held]

    excess, admitted, held = asyncio.run(scenario())

    assert excess == (503, {"ok": False, "error": "webhook ingestion overloaded"})
    assert admitted == (401, {"ok": False, "error": "unauthenticated"})
    assert held == [(503, {"ok": False, "error": "webhook ingestion unavailable"})] * 4


class _FailedProvider:
    """An operator query whose provider-backed repository access cannot be observed."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, **_: object) -> None:
        self.calls += 1
        raise RepositoryAccessUnavailable()

    list_installations = __call__
    list_repositories = __call__


def _operator_query_app(
    authenticator: Any,
    *,
    use_case: Any = None,
    request_timeout_seconds: int = 30,
) -> FastAPI:
    roles = StaticRoleAdmission()
    return create_app(
        HttpRouteDependencies(
            workbench=WorkbenchRouteDependencies(authenticator, roles, use_case),
            provider_inventory=ProviderInventoryRouteDependencies(authenticator, roles, use_case),
            governance_observation=GovernanceObservationRouteDependencies(
                authenticator, roles, use_case
            ),
            governance_baseline=GovernanceBaselineRouteDependencies(
                authenticator, roles, StaticMutationAdmission(), use_case
            ),
            governance_comparison=GovernanceComparisonRouteDependencies(
                authenticator, roles, use_case
            ),
        ),
        request_timeout_seconds=request_timeout_seconds,
        include_operator_ui=False,
    )


def _webhook_app(work: _HeldWork) -> FastAPI:
    return create_app(
        HttpRouteDependencies(
            webhook=GitHubWebhookRouteDependencies(webhook_ingress=work.admit_webhook),
            operator_controls=OperatorControlsRouteDependencies(
                authenticator=work,
                role_admission=StaticRoleAdmission(),
                mutation_admission=StaticMutationAdmission(),
                override_use_case=AsyncMock(),
            ),
        ),
        request_timeout_seconds=30,
        include_operator_ui=False,
    )


def _override_app(
    work: _HeldWork,
    *,
    request_timeout_seconds: int = 30,
    maximum_retained_body_bytes: int = 2 * MAX_OPERATOR_OVERRIDE_BODY_BYTES,
) -> FastAPI:
    return create_app(
        HttpRouteDependencies(
            operator_controls=OperatorControlsRouteDependencies(
                authenticator=work,
                role_admission=StaticRoleAdmission(),
                mutation_admission=StaticMutationAdmission(),
                override_use_case=AsyncMock(),
            )
        ),
        request_timeout_seconds=request_timeout_seconds,
        maximum_retained_body_bytes=maximum_retained_body_bytes,
        include_operator_ui=False,
    )


async def _request_during_held_work(
    app: FastAPI,
    work: _HeldWork,
    *,
    held: tuple[_HttpRequest, ...],
    extra: _HttpRequest,
    content_type: bytes = b"application/json",
    headers: tuple[tuple[bytes, bytes], ...] = (),
) -> tuple[_Response, list[_Response]]:
    """Fill one bound with held requests, then send one more before releasing them."""
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(_send(app, request, content_type=content_type, headers=headers))
            for request in held
        ]
        for _ in held:
            await work.entered.get()
        overflow = group.create_task(_send(app, extra, content_type=content_type, headers=headers))
        admitted = group.create_task(work.entered.get())
        await asyncio.wait((overflow, admitted), return_when=asyncio.FIRST_COMPLETED)
        admitted.cancel()
        work.release.set()
    return overflow.result(), [task.result() for task in tasks]


async def _send(
    app: FastAPI,
    request: _HttpRequest,
    *,
    content_type: bytes = b"application/json",
    headers: tuple[tuple[bytes, bytes], ...] = (),
) -> _Response:
    """Send one ASGI request; a body of None never arrives."""
    method, path, body = request
    status = 0
    content = b""
    delivered = False

    async def receive() -> Message:
        nonlocal delivered
        if body is None or delivered:
            await asyncio.Event().wait()
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: Message) -> None:
        nonlocal status, content
        if message["type"] == "http.response.start":
            status = message["status"]
        else:
            content += message.get("body", b"")

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", content_type), *headers],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)
    return status, json.loads(content)

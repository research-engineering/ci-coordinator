from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import traceback
from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import StringIO
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Never, cast
from unittest.mock import Mock

import jwt
import pytest
from anyio import to_process
from app import test_capacity_planning as capacity_fixture
from app import test_dynamic_plan_service as planning_fixture
from app.test_candidate_planning import _active_epoch
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient, Response
from jwt.algorithms import RSAAlgorithm
from package_b_support import make_execution_projection
from production_admission_support import (
    ARTIFACT_DIGEST,
    PRODUCTION_KEY_ID,
    RELEASE_IDENTITY,
    ROLLOUT_PROFILE_ID,
    SOURCE_COMMIT,
    make_production_admission_fixture,
)
from prometheus_support import prometheus_samples

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.dependencies import ForbiddenIdentity, HttpRouteDependencies
from ci_coordinator.api.http.plan_authentication import RequestBoundActionsOidcAuthenticator
from ci_coordinator.app import (
    DurablePlanningOverrideResolver,
    DurableReconciliationRegistrar,
    DynamicPlanCommand,
    DynamicPlanService,
    ReconciliationRoundService,
)
from ci_coordinator.app.ci_economics import (
    CiEconomicsCollectionService,
    CiEconomicsRetentionService,
)
from ci_coordinator.app.ci_history_administration import CiHistoryAdministrationService
from ci_coordinator.app.ci_history_analytics import CiHistoryAnalyticsService
from ci_coordinator.app.ci_history_collection import CiHistoryCollectionService
from ci_coordinator.app.ci_history_delivery import CiHistoryDeliveryService
from ci_coordinator.app.ci_history_read import CiHistoryReadService
from ci_coordinator.app.ci_observation_scanning import CiObservationScanningService
from ci_coordinator.app.repository_attestation import RepositoryAttestationService
from ci_coordinator.ci_economics import load_bundled_ci_economics_profile
from ci_coordinator.ci_economics.observation_ports import ObservationClaimStore, ObservationProvider
from ci_coordinator.ci_economics.report_ingestion import measurement_report_audience
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.config_control.contracts import ScopeAuthorizer
from ci_coordinator.control_plane_identity import MachineIdentityService
from ci_coordinator.control_plane_identity.activity_query import ActivityReadService
from ci_coordinator.github_ingestion import (
    DeliveryClaimed,
    DeliveryIdempotencyResult,
    DurableWorkflowObservation,
)
from ci_coordinator.github_ingestion.ports import PreparedDeliveryClaim
from ci_coordinator.identity_admission import (
    ActionsOidcJwkSet,
    JwksProvider,
    RepositoryAdmission,
    TrustedActionsRun,
)
from ci_coordinator.identity_admission import (
    is_workflow_path_identity as identity_workflow_path_is_admitted,
)
from ci_coordinator.integrations import outbound_tls
from ci_coordinator.integrations.github import GitHubReviewerProviderAdapter
from ci_coordinator.integrations.github.ci_economics_provider import GitHubCiEconomicsProvider
from ci_coordinator.integrations.github.ci_economics_sources import GitHubCiEconomicsSources
from ci_coordinator.integrations.github.ci_history_provider import GitHubHistoryProvider
from ci_coordinator.integrations.github.installation_pauses import (
    GitHubInstallationPauses,
    ScheduledGitHubTransportFactory,
)
from ci_coordinator.integrations.github.repository_membership import GitHubRepositoryAccess
from ci_coordinator.kernel import Clock, FixedClock, SystemClock
from ci_coordinator.observability import (
    MaintenanceOperationName,
    RuntimeDiagnosticObserver,
    RuntimeMetrics,
    StructuredEventLogger,
)
from ci_coordinator.operator_controls import OperatorOverrideService
from ci_coordinator.operator_controls.auth import (
    ControlPlaneScopeAuthorizer,
    RepositoryAccessReader,
)
from ci_coordinator.persistence import (
    DatabaseReadinessProbe,
    PostgresShadowReconciliationUnitOfWork,
    PostgresUnitOfWork,
    TransactionalCiEconomicsStore,
)
from ci_coordinator.persistence.activity_capability import ADMINISTRATOR_ACTIVITY
from ci_coordinator.persistence.activity_repository import PostgresActivityStore
from ci_coordinator.persistence.ci_history_adapters import TransactionalHistoryStore
from ci_coordinator.persistence.ci_observation_adapters import TransactionalObservationStore
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.errors import (
    CommitCancelledOutcomeUnknown,
    CommitOutcomeUnknown,
    CommittedButCleanupFailed,
    DatabaseCompatibilityError,
    PersistenceError,
)
from ci_coordinator.persistence.governance_baseline_unit_of_work import (
    PostgresGovernanceBaselineUnitOfWork,
)
from ci_coordinator.persistence.operator_override_repository import (
    operator_override_state_requirements,
)
from ci_coordinator.persistence.proposal_review_unit_of_work import (
    PostgresProposalReviewUnitOfWork,
)
from ci_coordinator.persistence.schema_capabilities import (
    ci_history_delivery_source_requirements,
    control_plane_identity_state_requirements,
    workbench_read_requirements,
)
from ci_coordinator.plan_issuance import (
    InMemoryIssuanceStore,
    IssuanceSaveResult,
    IssuedPlanRecord,
    PlanRequest,
    SignedPlanSigner,
)
from ci_coordinator.production_admission import (
    ProductionAdmissionGrant,
    ProductionIssuanceGuard,
    ProductionScopeSubject,
)
from ci_coordinator.production_admission.request_authority import PreparedProductionAuthority
from ci_coordinator.runtime import composition as runtime_composition
from ci_coordinator.runtime import control_plane_composition as runtime_control_plane_composition
from ci_coordinator.runtime.activity import ActivityCleanup
from ci_coordinator.runtime.application import (
    RuntimeCompositionRejection,
    compose_runtime_application,
)
from ci_coordinator.runtime.background_services import RuntimeBackgroundGroup
from ci_coordinator.runtime.history_collection_worker import HistoryCollectionWorker
from ci_coordinator.runtime.history_detail_cleanup import (
    HISTORY_DETAIL_CLEANUP_TIMEOUT_SECONDS,
    HistoryDetailCleanup,
)
from ci_coordinator.runtime.maintenance_round import (
    BoundedMaintenanceOperation,
    MaintenanceOperation,
    RuntimeMaintenanceRound,
)
from ci_coordinator.runtime.readiness import RuntimeReadiness
from ci_coordinator.runtime.reconciliation_service import (
    ROUND_TRANSACTION_TIMEOUT_SECONDS,
    PeriodicReconciliationService,
    ReconciliationRoundProgress,
)
from ci_coordinator.runtime.shutdown_budget import partition_shutdown_budget
from ci_coordinator.runtime.webhook_admission import ProcessWebhookAdmission
from ci_coordinator.runtime.workflow_analysis import analyze_workflow_snapshot_in_worker
from ci_coordinator.runtime_settings import (
    BuildIdentity,
    EnforcingRuntimeSettings,
    NonEnforcingRuntimeSettings,
    admit_runtime_settings,
)
from ci_coordinator.runtime_settings.contracts import (
    SecretValue,
)
from ci_coordinator.runtime_settings.contracts import (
    is_workflow_path_identity as settings_workflow_path_is_admitted,
)
from ci_coordinator.workflow_discovery import WorkflowDiscoveryService
from ci_coordinator.workflow_discovery.ports import (
    WorkflowSnapshotAnalysis,
    WorkflowSnapshotReader,
)

EXAMPLE_KEYCLOAK_ISSUER = "https://auth.example.test/realms/coordinator"
GITHUB_REVIEWER_CLIENT_ID = "Iv1SyntheticClient01"


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        ("example/ci-coordinator/.github/workflows/ci.yml", True),
        ("example-platform/repository.name/.github/workflows/full-check.yaml", True),
        ("", False),
        ("-example/repository/.github/workflows/ci.yml", False),
        ("example/repository/.github/workflows/nested/ci.yml", False),
        (r"example/repository/.github/workflows\\ci.yml", False),
        ("example/repository/.github/workflows/ci.json", False),
        ("example/repository/.github/workflows/" + "a" * 480 + ".yml", False),
    ],
)
def test_workflow_path_identity_admission_remains_semantically_equal_across_boundaries(
    identity: str,
    expected: bool,
) -> None:
    assert identity_workflow_path_is_admitted(identity) is expected
    assert settings_workflow_path_is_admitted(identity) is expected


def test_ci_economics_collection_uses_the_single_composed_metrics_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_metrics: list[RuntimeMetrics] = []
    collection_metrics: list[RuntimeMetrics] = []

    def create_metrics() -> RuntimeMetrics:
        metrics = RuntimeMetrics()
        created_metrics.append(metrics)
        return metrics

    class CollectionOperation:
        async def __call__(self, _: asyncio.Event, /) -> None:
            return None

    def capture_collection(
        *_: object,
        runtime_metrics: RuntimeMetrics,
        **__: object,
    ) -> CollectionOperation:
        collection_metrics.append(runtime_metrics)
        return CollectionOperation()

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "RuntimeMetrics", create_metrics)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "CiEconomicsCollectionService",
        capture_collection,
    )

    _, resources = runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())
    asyncio.run(resources.aclose())

    assert len(created_metrics) == 1
    assert collection_metrics == created_metrics


def test_observation_composes_background_membership_and_independent_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}
    bounded: dict[str, tuple[int, object]] = {}
    native_scanning = CiObservationScanningService
    native_bounded = BoundedMaintenanceOperation
    worker_factory = Mock(wraps=HistoryCollectionWorker)

    def capture_scanning(
        *,
        store: ObservationClaimStore,
        provider: ObservationProvider,
        repository_access: RepositoryAccessReader,
        worker_id: str,
        metrics: RuntimeMetrics,
        diagnostics: RuntimeDiagnosticObserver | None = None,
    ) -> CiObservationScanningService:
        observed.update(
            store=store,
            provider=provider,
            repository_access=repository_access,
            worker_id=worker_id,
            metrics=metrics,
        )
        return native_scanning(
            store=store,
            provider=provider,
            repository_access=repository_access,
            worker_id=worker_id,
            metrics=metrics,
            diagnostics=diagnostics,
        )

    def capture_bounded(
        name: MaintenanceOperationName, deadline: int, operation: MaintenanceOperation
    ) -> BoundedMaintenanceOperation:
        bounded[name] = (deadline, operation)
        return native_bounded(name, deadline, operation)

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "CiObservationScanningService", capture_scanning)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "BoundedMaintenanceOperation", capture_bounded)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "HistoryCollectionWorker", worker_factory)
    reconciliation_poller = Mock(wraps=ReconciliationRoundService)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "ReconciliationRoundService", reconciliation_poller)
    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    _, resources = runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())
    asyncio.run(resources.aclose())
    assert factory.call_count == 1
    routes = factory.call_args.args[0]
    assert type(routes) is HttpRouteDependencies
    assert routes.webhook is not None
    webhook_admission = routes.webhook.webhook_ingress
    assert type(webhook_admission) is ProcessWebhookAdmission
    metrics = observed["metrics"]
    assert type(metrics) is RuntimeMetrics
    assert webhook_admission._observe_refusal == metrics.webhook_refused
    assert type(observed["store"]) is TransactionalObservationStore
    assert type(observed["provider"]) is GitHubCiEconomicsSources
    assert type(observed["repository_access"]) is GitHubRepositoryAccess
    assert len(str(observed["worker_id"])) == 64
    assert bounded["ci_observation_discovery"][0] == 55
    assert bounded["ci_observation_gap_cleanup"][0] == 10
    assert "ci_history_collection" not in bounded
    assert bounded["ci_history_delivery"][0] == 55
    cleanup_timeout, cleanup = bounded["ci_history_detail_cleanup"]
    assert cleanup_timeout == HISTORY_DETAIL_CLEANUP_TIMEOUT_SECONDS
    assert type(cleanup) is HistoryDetailCleanup
    assert worker_factory.call_count == 1
    history_collection = worker_factory.call_args.args[0].__self__
    assert worker_factory.call_args.args[0] == history_collection.collect_next
    assert type(resources.background) is RuntimeBackgroundGroup
    assert type(resources.background._services[1]) is HistoryCollectionWorker
    primary = resources.background._primary
    assert type(primary) is PeriodicReconciliationService
    assert primary._diagnostics is history_collection._diagnostics
    assert type(primary._diagnostics) is RuntimeDiagnosticObserver
    assert worker_factory.call_args.kwargs["idle_seconds"] == primary._interval_seconds
    assert worker_factory.call_args.kwargs["drain_seconds"] == primary._drain_timeout_seconds
    assert worker_factory.call_args.kwargs["metrics"] is observed["metrics"]
    history_delivery = bounded["ci_history_delivery"][1]
    assert type(history_collection) is CiHistoryCollectionService
    assert type(history_delivery) is CiHistoryDeliveryService
    assert type(history_collection._store) is TransactionalHistoryStore
    assert history_collection._store is history_delivery._store
    assert routes.ci_history is not None
    administration = routes.ci_history.use_case
    assert type(administration) is CiHistoryAdministrationService
    assert administration._store is history_collection._store
    assert routes.ci_observation is not None
    assert routes.ci_history.authenticator is routes.ci_observation.authenticator
    assert routes.ci_history.role_admission is routes.ci_observation.role_admission
    assert routes.ci_history.mutation_admission is routes.ci_observation.mutation_admission
    assert routes.ci_history_read is not None and routes.ci_history_analytics is not None
    assert type(routes.ci_history_read.use_case) is CiHistoryReadService
    assert type(routes.ci_history_analytics.use_case) is CiHistoryAnalyticsService
    assert routes.ci_history_read.authenticator is routes.ci_history.authenticator
    assert routes.ci_history_read.role_admission is routes.ci_history.role_admission
    assert routes.ci_history_read.mutation_admission is routes.ci_history.mutation_admission
    assert routes.ci_history_analytics.authenticator is routes.ci_history.authenticator
    assert routes.ci_history_analytics.role_admission is routes.ci_history.role_admission
    assert routes.ci_history_read.use_case._authorizer is administration._authorizer
    assert routes.ci_history_analytics.use_case._authorizer is administration._authorizer
    assert type(history_collection._attempts) is GitHubHistoryProvider
    assert type(history_collection._access) is GitHubRepositoryAccess
    assert history_collection._access is observed["repository_access"]
    pauses = history_collection._pauses
    assert type(pauses) is GitHubInstallationPauses
    assert resources.github is not None and resources.github._installation_pauses is pauses
    provider = observed["provider"]
    assert type(provider) is GitHubCiEconomicsSources
    assert type(history_collection._discovery) is GitHubCiEconomicsSources
    economics = bounded["ci_economics_collection"][1]
    assert type(economics) is CiEconomicsCollectionService
    assert type(economics._provider) is GitHubCiEconomicsProvider
    assert reconciliation_poller.call_args.kwargs["poller"] is economics._provider._observer
    for scheduled in (
        provider._transport_factory,
        history_collection._discovery._transport_factory,
        history_collection._attempts._transport_factory,
        history_collection._access._inventory._transport_factory,
        economics._provider._observer._transport_factory,
    ):
        assert type(scheduled) is ScheduledGitHubTransportFactory
        assert scheduled._pauses is pauses and scheduled._factory is resources.github
    assert history_collection._metrics is observed["metrics"]
    assert set(bounded) == {
        "activity_cleanup",
        "ci_economics_collection",
        "ci_economics_expiry",
        "ci_economics_observation_cleanup",
        "ci_economics_tombstone_purge",
        "ci_observation_discovery",
        "ci_observation_gap_cleanup",
        "ci_history_delivery",
        "ci_history_detail_cleanup",
    }
    cleanup = bounded["activity_cleanup"][1]
    assert type(cleanup) is ActivityCleanup
    assert bounded["activity_cleanup"][0] == 3
    assert routes.activity is not None
    assert isinstance(routes.activity.service, ActivityReadService)
    assert type(cleanup._store) is PostgresActivityStore
    assert routes.activity.service._reader is cleanup._store
    assert routes.activity.service._observer is cleanup._store
    assert routes.activity.authenticator is routes.ci_history.authenticator
    assert routes.activity.role_admission is routes.ci_history.role_admission


def test_reviewer_step_up_shares_the_control_plane_scope_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    _, resources = runtime_composition.compose_non_enforcing_dependencies(
        _non_enforcing_settings(control_plane_identity=True)
    )
    asyncio.run(resources.aclose())
    routes = factory.call_args.args[0]
    assert type(routes) is HttpRouteDependencies
    assert routes.repository_attestation is not None and routes.workflow_discovery is not None
    step_up = routes.repository_attestation.service
    discovery = routes.workflow_discovery.use_case
    assert type(step_up) is RepositoryAttestationService
    assert type(discovery) is WorkflowDiscoveryService
    assert type(step_up._authorizer) is ControlPlaneScopeAuthorizer
    assert step_up._authorizer is discovery._authorizer


def test_only_round_transactions_carry_the_round_bound_and_its_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    round_service = Mock(wraps=ReconciliationRoundService)
    registrar = Mock(wraps=DurableReconciliationRegistrar)
    bounded = Mock(wraps=BoundedMaintenanceOperation)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "ReconciliationRoundService", round_service)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "DurableReconciliationRegistrar", registrar)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "BoundedMaintenanceOperation", bounded)
    settings = _non_enforcing_settings()
    _, resources = runtime_composition.compose_non_enforcing_dependencies(settings)
    asyncio.run(resources.aclose())

    assert type(resources.background) is RuntimeBackgroundGroup
    primary = resources.background._primary
    assert type(primary) is PeriodicReconciliationService
    progress = primary._progress
    assert type(progress) is ReconciliationRoundProgress
    assert progress._transaction_seconds == ROUND_TRANSACTION_TIMEOUT_SECONDS
    server_bound = load_bundled_profile().participant_timeouts.transaction_timeout_ms / 1_000
    assert progress._transaction_seconds > server_bound
    policy = round_service.call_args.kwargs["convergence_policy"]
    longest_step = policy.poll_timeout_seconds + progress._transaction_seconds
    longest_maintenance = max(call.args[1] for call in bounded.call_args_list)
    assert progress._stall_seconds > max(longest_step, longest_maintenance) + 60

    monkeypatch.setattr(progress, "transaction", lambda unit: ("bounded", type(unit)))
    parts = round_service.call_args.kwargs
    assert parts["startup_bound_seconds"] == primary._startup_timeout_seconds
    assert parts["startup_bound_seconds"] == settings.reconciliation_startup_timeout_seconds
    for part in (parts["source"], parts["persistence"], parts["terminal_persistence"]):
        assert part._unit_of_work() == ("bounded", PostgresShadowReconciliationUnitOfWork)
    registration = registrar.call_args.args[0]._unit_of_work()
    assert type(registration) is PostgresShadowReconciliationUnitOfWork


def test_each_maintenance_name_schedules_its_own_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bounded = Mock(wraps=BoundedMaintenanceOperation)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "BoundedMaintenanceOperation", bounded)
    _, resources = runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())
    asyncio.run(resources.aclose())

    profile = load_bundled_ci_economics_profile()
    scheduled = {call.args[0]: call.args[1:] for call in bounded.call_args_list}
    retention = scheduled["ci_economics_expiry"][1].__self__
    assert type(retention) is CiEconomicsRetentionService
    assert type(retention._store) is TransactionalCiEconomicsStore
    assert scheduled["ci_economics_expiry"] == (
        profile.expiry_deadline_seconds,
        retention.expire_evidence,
    )
    assert scheduled["ci_economics_tombstone_purge"] == (
        profile.purge_deadline_seconds,
        retention.purge_tombstones,
    )
    assert scheduled["ci_economics_observation_cleanup"] == (
        profile.observation_cleanup_deadline_seconds,
        retention.delete_expired_observations,
    )
    collection_deadline, collection = scheduled["ci_economics_collection"]
    assert collection_deadline == profile.collection_deadline_seconds
    assert type(collection) is CiEconomicsCollectionService
    assert collection._store is retention._store
    scanning = scheduled["ci_observation_discovery"][1]
    assert type(scanning) is CiObservationScanningService
    assert scheduled["ci_observation_gap_cleanup"][1] == scanning.purge_gaps
    history_store = scheduled["ci_history_delivery"][1]._store
    assert type(history_store) is TransactionalHistoryStore
    assert scheduled["ci_history_detail_cleanup"][1]._expire == history_store.expire_details


@pytest.mark.parametrize("control_plane_identity", [False, True])
def test_readiness_requires_every_capability_of_the_wired_operations(
    control_plane_identity: bool,
) -> None:
    _, resources = runtime_composition.compose_non_enforcing_dependencies(
        _non_enforcing_settings(control_plane_identity=control_plane_identity)
    )
    asyncio.run(resources.aclose())
    probe = cast(RuntimeReadiness, resources._readiness)._database_probe
    assert type(probe) is DatabaseReadinessProbe
    required = {capability.capability_id for capability in probe._runtime_requirements}

    operations: list[type[PostgresUnitOfWork]] = [PostgresUnitOfWork]
    for operation in operations:
        operations.extend(
            child
            for child in operation.__subclasses__()
            if child.__module__.startswith("ci_coordinator.")
        )
    assert len(operations) > 10
    identity_only = {PostgresProposalReviewUnitOfWork, PostgresGovernanceBaselineUnitOfWork}
    if not control_plane_identity:
        operations = [operation for operation in operations if operation not in identity_only]
    assert required == {
        ADMINISTRATOR_ACTIVITY.capability_id,
        *(
            capability.capability_id
            for operation in operations
            for capability in operation(resources.engine)._required_capabilities
        ),
        *(
            capability.capability_id
            for requirements in (
                ci_history_delivery_source_requirements,
                control_plane_identity_state_requirements,
                operator_override_state_requirements,
                workbench_read_requirements,
            )
            for capability in requirements(load_bundled_profile())
        ),
    }


def test_planner_resolves_overrides_from_the_store_operators_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override_resolver = Mock(wraps=DurablePlanningOverrideResolver)
    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "DurablePlanningOverrideResolver", override_resolver)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    _, resources = runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())
    asyncio.run(resources.aclose())

    routes = factory.call_args.args[0]
    assert type(routes) is HttpRouteDependencies
    assert routes.plan is not None and routes.operator_controls is not None
    planner = routes.plan.use_case
    assert type(planner) is DynamicPlanService
    assert type(planner._overrides) is DurablePlanningOverrideResolver
    operator_service = routes.operator_controls.override_use_case
    assert type(operator_service) is OperatorOverrideService
    assert override_resolver.call_count == 1
    assert override_resolver.call_args.args[0] is operator_service._store


def test_connected_composition_uses_the_github_runner_snapshot_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[object, Clock]] = []

    class SnapshotProvider:
        pass

    def capture_provider(github: object, *, clock: Clock) -> SnapshotProvider:
        captured.append((github, clock))
        return SnapshotProvider()

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "GitHubRunnerSnapshotProvider",
        capture_provider,
    )

    _, resources = runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())
    asyncio.run(resources.aclose())

    assert len(captured) == 1
    github, clock = captured[0]
    assert github is resources.github
    assert type(clock) is SystemClock


def test_connected_composition_isolates_workflow_analysis_from_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    analyses: list[WorkflowSnapshotAnalysis] = []

    def capture_service(
        *,
        authorizer: ScopeAuthorizer,
        reader: WorkflowSnapshotReader,
        analysis: WorkflowSnapshotAnalysis,
    ) -> WorkflowDiscoveryService:
        analyses.append(analysis)
        return WorkflowDiscoveryService(authorizer=authorizer, reader=reader, analysis=analysis)

    monkeypatch.setattr(runtime_composition, "WorkflowDiscoveryService", capture_service)

    _, resources = runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())
    asyncio.run(resources.aclose())

    assert analyses == [analyze_workflow_snapshot_in_worker]


def test_oidc_claim_namespaces_flow_from_settings_through_composition_to_authentication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class Jwks:
        async def get_key_set(self, _: str) -> ActionsOidcJwkSet:
            return _oidc_key_set(private_key)

        async def probe(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

    authenticators: list[RequestBoundActionsOidcAuthenticator] = []
    authenticator_type = RequestBoundActionsOidcAuthenticator

    def capture_authenticator(
        *,
        jwks_provider: JwksProvider,
        clock: Clock,
        audience: str,
        allowed_workflow_refs: tuple[str, ...],
        allowed_job_workflow_refs: tuple[str, ...] = (),
        allowed_workflow_paths: tuple[str, ...] = (),
        allowed_job_workflow_paths: tuple[str, ...] = (),
        runtime_metrics: RuntimeMetrics | None = None,
        repository_admission: RepositoryAdmission | None = None,
    ) -> RequestBoundActionsOidcAuthenticator:
        authenticator = authenticator_type(
            jwks_provider=jwks_provider,
            clock=clock,
            audience=audience,
            allowed_workflow_refs=allowed_workflow_refs,
            allowed_job_workflow_refs=allowed_job_workflow_refs,
            allowed_workflow_paths=allowed_workflow_paths,
            allowed_job_workflow_paths=allowed_job_workflow_paths,
            runtime_metrics=runtime_metrics,
            repository_admission=repository_admission,
        )
        authenticators.append(authenticator)
        return authenticator

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "GitHubActionsJwksProvider",
        lambda _, **__: Jwks(),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "RequestBoundActionsOidcAuthenticator",
        capture_authenticator,
    )
    _, resources = runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())
    request = _oidc_plan_request()

    foreign_caller_token = _oidc_token(
        private_key,
        request,
        workflow_ref="workflow-foreign",
        job_workflow_ref="job-workflow-a",
    )

    async def exercise() -> tuple[object, object, object]:
        try:
            admitted = await authenticators[0].authenticate(
                f"Bearer {_oidc_token(private_key, request, job_workflow_ref='job-workflow-a')}",
                request,
            )
            cross_namespace = await authenticators[0].authenticate(
                f"Bearer {_oidc_token(private_key, request, job_workflow_ref='workflow-a')}",
                request,
            )
            foreign_caller = await authenticators[0].authenticate(
                f"Bearer {foreign_caller_token}",
                request,
            )
            return admitted, cross_namespace, foreign_caller
        finally:
            await resources.aclose()

    admitted, cross_namespace, foreign_caller = asyncio.run(exercise())

    assert isinstance(admitted, TrustedActionsRun)
    assert admitted.job_workflow_ref == "job-workflow-a"
    assert isinstance(cross_namespace, ForbiddenIdentity)
    assert isinstance(foreign_caller, ForbiddenIdentity)


def test_plan_and_report_routes_keep_workflow_authority_and_distinct_audiences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    caller_path = "example/ci/.github/workflows/caller.yml"
    called_path = "example/ci/.github/workflows/called.yml"
    foreign_path = "example/ci/.github/workflows/foreign.yml"

    class Jwks:
        async def get_key_set(self, _: str) -> ActionsOidcJwkSet:
            return _oidc_key_set(private_key)

        async def probe(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: Jwks())
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    settings = replace(
        _non_enforcing_settings(),
        oidc_allowed_workflow_paths=frozenset({caller_path}),
        oidc_allowed_job_workflow_paths=frozenset({called_path}),
    )
    _, resources = runtime_composition.compose_non_enforcing_dependencies(settings)
    routes = factory.call_args.args[0]
    assert type(routes) is HttpRouteDependencies
    assert routes.plan is not None and routes.ci_measurement_report_ingestion is not None
    plan = routes.plan.authenticator
    report = routes.ci_measurement_report_ingestion.authenticator
    plan_audience = settings.oidc_audience
    report_audience = measurement_report_audience(plan_audience)
    assert report_audience != plan_audience
    for authenticator, audience in ((plan, plan_audience), (report, report_audience)):
        assert type(authenticator) is RequestBoundActionsOidcAuthenticator
        assert authenticator._audience == audience
        assert authenticator._allowed_workflow_refs == ("workflow-a", "workflow-b")
        assert authenticator._allowed_job_workflow_refs == ("job-workflow-a",)
        assert authenticator._allowed_workflow_paths == (caller_path,)
        assert authenticator._allowed_job_workflow_paths == (called_path,)
    request = _oidc_plan_request()

    async def outcomes(audience: str, caller: str, called: str) -> tuple[type, ...]:
        token = _oidc_token(
            private_key,
            request,
            audience=audience,
            workflow_ref=f"{caller}@refs/heads/master",
            job_workflow_ref=f"{called}@refs/heads/master",
        )
        return tuple(
            [
                type(await authenticator.authenticate(f"Bearer {token}", request))
                for authenticator in (plan, report)
                if isinstance(authenticator, RequestBoundActionsOidcAuthenticator)
            ]
        )

    async def exercise() -> None:
        try:
            assert await outcomes(plan_audience, caller_path, called_path) == (
                TrustedActionsRun,
                ForbiddenIdentity,
            )
            assert await outcomes(report_audience, caller_path, called_path) == (
                ForbiddenIdentity,
                TrustedActionsRun,
            )
            for audience in (plan_audience, report_audience):
                for caller, called in ((foreign_path, called_path), (caller_path, foreign_path)):
                    assert await outcomes(audience, caller, called) == (
                        ForbiddenIdentity,
                        ForbiddenIdentity,
                    )
        finally:
            await resources.aclose()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "stage",
    [
        "planning_override",
        "active_config_epoch",
        "candidate_context",
        "production_preauthorization",
        "capacity_inputs",
        "runner_snapshot",
        "capacity_projection",
        "production_authorization",
        "reconciliation_registration",
    ],
)
def test_every_planning_diagnostic_carries_the_identity_of_its_response(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    output = StringIO()
    sink = logging.Logger("planning-identity-test")
    sink.addHandler(logging.StreamHandler(output))
    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    monkeypatch.setattr(
        runtime_composition,
        "runtime_event_logger",
        lambda observe: StructuredEventLogger(sink, observe_failure=observe),
    )
    app, resources = runtime_composition.compose_non_enforcing_dependencies(
        _non_enforcing_settings()
    )
    service = factory.call_args.args[0].plan.use_case
    assert type(service) is DynamicPlanService

    def fail_now(*_: object, **__: object) -> Never:
        raise LookupError("private planning detail")

    async def fail(*_: object, **__: object) -> Never:
        fail_now()

    identity = replace(planning_fixture._identity(), workflow_sha=capacity_fixture.WORKFLOW_SHA)

    async def authenticate(*_: object) -> TrustedActionsRun:
        return identity

    async def admit_candidate(*_: object) -> PreparedProductionAuthority:
        return PreparedProductionAuthority(_production_grant(), None)

    verified = planning_fixture._verified_plan()
    projection = make_execution_projection(verified, free_slots=2, now=planning_fixture.NOW)
    candidates, capacity = cast(Any, service._candidates), cast(Any, service._capacity)
    collaborators: dict[str, object] = {
        "_overrides": None,
        "_active_epochs": planning_fixture._ActiveEpochs(_active_epoch()),
        "_candidates": planning_fixture._Candidates(verified),
        "_enforcement_authority": planning_fixture._authority(verified, identity=identity),
        "_capacity": planning_fixture._Capacity(planning_fixture._planning(projection)),
        "_reconciliation": planning_fixture._Reconciliation(True),
        "_issuer": planning_fixture._RecordingIssuer(),
    }
    if stage == "planning_override":
        collaborators["_overrides"] = SimpleNamespace(resolve=fail)
    elif stage == "active_config_epoch":
        collaborators["_active_epochs"] = SimpleNamespace(load_active=fail)
    elif stage == "candidate_context":
        candidates._contexts = SimpleNamespace(load=fail)
        collaborators["_candidates"] = candidates
    elif stage == "production_preauthorization":
        collaborators["_enforcement_authority"] = SimpleNamespace(prepare=fail)
    elif stage == "capacity_projection":
        collaborators["_capacity"] = SimpleNamespace(project=fail)
    elif stage in {"capacity_inputs", "runner_snapshot"}:
        sharded = capacity_fixture._verified_plan()
        collaborators["_candidates"] = planning_fixture._Candidates(sharded)
        collaborators["_enforcement_authority"] = SimpleNamespace(prepare=admit_candidate)
        capacity._inputs = capacity_fixture.StaticInputs(capacity_fixture._trusted_inputs(sharded))
        broken = "_inputs" if stage == "capacity_inputs" else "_snapshots"
        setattr(capacity, broken, SimpleNamespace(load=fail, capture=fail))
        collaborators["_capacity"] = capacity
    elif stage == "production_authorization":
        monkeypatch.setattr(PreparedProductionAuthority, "authorize", fail_now)
    else:
        collaborators["_reconciliation"] = SimpleNamespace(register=fail)
    for name, collaborator in collaborators.items():
        monkeypatch.setattr(service, name, collaborator)
    monkeypatch.setattr(RequestBoundActionsOidcAuthenticator, "authenticate", authenticate)

    async def exercise() -> list[str]:
        request = planning_fixture._request()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="https://example.test"
            ) as client:
                responses = [
                    await client.post(
                        "/api/v1/dynamic-ci/plan",
                        json=request.identity_mapping(),
                        headers={"authorization": "Bearer token"},
                    )
                    for _ in range(2)
                ]
            assert resources.diagnostics is not None
            resources.diagnostics.unexpected_failure("reconciliation_round", LookupError())
            assert [response.status_code for response in responses] == [503, 503]
            return [response.headers["x-correlation-id"] for response in responses]
        finally:
            await resources.aclose()

    first, second = asyncio.run(exercise())
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    failures = [
        (row["stage"], row["exceptionType"], row["correlationId"])
        for row in rows
        if row["event"] == "unexpected_failure"
    ]
    assert first != second
    assert failures[:2] == [(stage, "LookupError", first), (stage, "LookupError", second)]
    assert [name for name, *_ in failures[2:]] == ["reconciliation_round"]
    assert failures[2][2] not in {first, second}
    assert [row["correlationId"] for row in rows if row["event"] == "http_request_completed"] == [
        first,
        second,
    ]
    assert "private planning detail" not in output.getvalue()


def test_configured_identity_limits_reach_browser_and_machine_policies() -> None:
    settings = _non_enforcing_settings(control_plane_identity=True)
    assert settings.control_plane_identity is not None
    identity = replace(
        settings.control_plane_identity,
        maximum_session_seconds=600,
        workload_client_ids=frozenset({"example-workload"}),
    )

    async def scenario() -> None:
        dependencies = runtime_control_plane_composition.compose_control_plane_runtime_dependencies(
            settings=replace(settings, control_plane_identity=identity),
            engine=object(),  # type: ignore[arg-type]
            clock=SystemClock(),
        )
        assert dependencies.browser_identity is not None and dependencies.keycloak is not None
        try:
            browser = dependencies.browser_identity._policy
            assert browser.session_maximum_seconds == 600
            assert browser.issuer == EXAMPLE_KEYCLOAK_ISSUER
            assert browser.authority_profile_digest == identity.profile_digest
            machine = dependencies.authenticator._machine
            assert type(machine) is MachineIdentityService
            assert machine._policy.allowed_workload_client_ids == {"example-workload"}
            assert machine._policy.audience == identity.api_client_id
            assert machine._policy.authority_profile_digest == identity.profile_digest
        finally:
            await dependencies.keycloak.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("remaining_seconds", "admitted"), [(80, False), (81, True)])
def test_production_receipt_must_outlive_one_request_and_its_issued_plan(
    remaining_seconds: int,
    admitted: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 7, 17, 12, tzinfo=UTC)
    admission = make_production_admission_fixture(
        _production_subject(),
        now=now,
        expires_at=now + timedelta(seconds=remaining_seconds),
    )
    receipt_path = tmp_path / "production-admission.json"
    receipt_path.write_bytes(admission.content)
    base = _non_enforcing_settings()
    assert base.request_timeout_seconds + base.plan_ttl_seconds == 80
    settings = EnforcingRuntimeSettings(
        **{
            **{item.name: getattr(base, item.name) for item in fields(base) if item.init},
            "shadow_rollout_profile_id": ROLLOUT_PROFILE_ID,
        },
        production_admission_receipt_path=receipt_path,
        production_admission_key_id=PRODUCTION_KEY_ID,
        production_admission_public_key_pem=admission.public_key_pem.decode("ascii"),
        deployed_artifact_digest=ARTIFACT_DIGEST,
        environment_id="production",
        enforcement_scope_allowlist=frozenset({"100:200"}),
    )

    class ReceiptAdmitted(Exception):
        pass

    def stop_after_admission(*_: object, **__: object) -> None:
        raise ReceiptAdmitted

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "SystemClock", lambda: FixedClock(now))
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "load_bundled_build_identity",
        lambda: BuildIdentity(RELEASE_IDENTITY, SOURCE_COMMIT, True),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition, "_compose_connected_dependencies", stop_after_admission
    )

    with pytest.raises(
        ReceiptAdmitted if admitted else runtime_composition.ProductionAdmissionConfigurationError
    ):
        runtime_composition.compose_enforcing_dependencies(settings)


_APP_SCOPE_MODE = {
    "CI_COORDINATOR_CONTROL_PLANE_SCOPE_ALLOWLIST": "",
    "CI_COORDINATOR_CONTROL_PLANE_INVENTORY_MODE": "app",
    "CI_COORDINATOR_CONTROL_PLANE_SCOPE_MODE": "app",
}
_OWNERS = "CI_COORDINATOR_REPOSITORY_OWNER_ALLOWLIST"
_REQUESTER_PATH = "example/shared/.github/workflows/plan-request.yml"
_REPOSITORY_ADMISSIONS = {
    "restricted-unset": {},
    "app-unset": _APP_SCOPE_MODE,
    "restricted-scopes": {_OWNERS: ""},
    "restricted-scopes-and-owner": {_OWNERS: "900"},
    "app-owner": {**_APP_SCOPE_MODE, _OWNERS: "900"},
}


@pytest.mark.parametrize(
    ("admission", "admitted_repositories"),
    [
        ("restricted-unset", {"listed", "owned", "foreign"}),
        ("app-unset", {"listed", "owned", "foreign"}),
        ("restricted-scopes", {"listed"}),
        ("restricted-scopes-and-owner", {"listed", "owned"}),
        ("app-owner", {"owned"}),
    ],
)
def test_only_admitted_repositories_reach_the_delivery_store(
    monkeypatch: pytest.MonkeyPatch,
    admission: str,
    admitted_repositories: set[str],
) -> None:
    commits, app, metrics, close = _composed_webhook_runtime(monkeypatch, admission)
    repositories = {"listed": (100, 200, 901), "owned": (101, 201, 900), "foreign": (100, 202, 902)}
    client = TestClient(app)
    events = ("push", "pull_request", "workflow_run", "issues")
    for event_name, (name, identity) in product(events, repositories.items()):
        before = len(commits)
        response = _deliver(client, event_name, _webhook_body(event_name, *identity))
        assert response.status_code == 200
        assert len(commits) == before + (name in admitted_repositories), (event_name, name)
        if name not in admitted_repositories:
            assert response.json() == {
                "ok": True,
                "duplicate": False,
                "ignored": True,
                "reason": "repository_not_admitted",
            }
    close()
    unadmitted = prometheus_samples(metrics)[
        ("ci_coordinator_webhook_unadmitted_deliveries_total", ())
    ]
    assert unadmitted == len(events) * (len(repositories) - len(admitted_repositories))


@pytest.mark.parametrize(
    "requester",
    [
        {"CI_COORDINATOR_OIDC_ALLOWED_JOB_WORKFLOW_REFS": f"{_REQUESTER_PATH}@refs/heads/main"},
        {"CI_COORDINATOR_OIDC_ALLOWED_JOB_WORKFLOW_PATHS": _REQUESTER_PATH},
    ],
    ids=["refs", "paths"],
)
@pytest.mark.parametrize(
    ("admission", "admitted_repositories"),
    [
        ("restricted-unset", {"listed", "owned", "foreign", "foreign-installation"}),
        ("restricted-scopes", {"listed"}),
        ("app-owner", {"owned"}),
    ],
)
def test_only_admitted_repositories_receive_a_plan_through_a_shared_requester(
    monkeypatch: pytest.MonkeyPatch,
    requester: Mapping[str, str],
    admission: str,
    admitted_repositories: set[str],
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    consulted: list[int] = []
    saved: list[int] = []

    class Jwks:
        def __init__(self, *_: object, **__: object) -> None:
            return None

        async def get_key_set(self, _: str) -> ActionsOidcJwkSet:
            return _oidc_key_set(private_key)

        async def aclose(self) -> None:
            return None

    class Store(InMemoryIssuanceStore):
        def __init__(self, _: object) -> None:
            super().__init__()

        async def save(
            self, attempted: IssuedPlanRecord, guard: ProductionIssuanceGuard | None = None
        ) -> IssuanceSaveResult:
            saved.append(attempted.envelope.payload.repository.repository_id)
            return await super().save(attempted, guard)

    class NothingStored:
        def __init__(self, *_: object) -> None:
            return None

        async def load_active(self, scope: RepositoryScope) -> None:
            consulted.append(scope.repository_id)

        async def resolve(self, command: DynamicPlanCommand) -> None:
            consulted.append(command.request.repository_id)

    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", Jwks)
    monkeypatch.setattr(runtime_composition, "TransactionalIssuanceStore", Store)
    monkeypatch.setattr(runtime_composition, "TransactionalConfigEpochResolver", NothingStored)
    monkeypatch.setattr(runtime_composition, "DurablePlanningOverrideResolver", NothingStored)
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    app, resources = runtime_composition.compose_non_enforcing_dependencies(
        _non_enforcing_settings(
            overrides={
                "CI_COORDINATOR_OIDC_ALLOWED_WORKFLOW_REFS": "",
                "CI_COORDINATOR_OIDC_ALLOWED_JOB_WORKFLOW_REFS": "",
                **requester,
                **_REPOSITORY_ADMISSIONS[admission],
            }
        )
    )
    client = TestClient(app)
    callers = {
        "listed": (100, 200, 901),
        "owned": (101, 201, 900),
        "foreign": (999, 202, 902),
        "foreign-installation": (100, 203, 902),
    }
    for name, (installation_id, repository_id, owner_id) in callers.items():
        plan_request = replace(
            _oidc_plan_request(), installation_id=installation_id, repository_id=repository_id
        )
        token = _oidc_token(
            private_key,
            plan_request,
            job_workflow_ref=f"{_REQUESTER_PATH}@refs/heads/main",
            owner_id=owner_id,
        )
        response = client.post(
            "/api/v1/dynamic-ci/plan",
            json=plan_request.identity_mapping(),
            headers={"authorization": f"Bearer {token}"},
        )
        admitted = name in admitted_repositories
        assert response.status_code == (200 if admitted else 403), name
        # A refused repository reaches neither the planning reads nor the signed plan store.
        assert (repository_id in consulted) is admitted, name
        assert (repository_id in saved) is admitted, name
        if not admitted:
            assert response.json() == {"code": "forbidden"}
    asyncio.run(resources.aclose())
    rejections = prometheus_samples(factory.call_args.args[0].observability.metrics)[
        ("ci_coordinator_invalid_oidc_total", (("reason", "repository_not_admitted"),))
    ]
    assert rejections == len(callers) - len(admitted_repositories)


@pytest.mark.parametrize("admission", ["restricted-unset", "app-owner"])
def test_events_without_a_repository_are_recorded_only_without_admission_except_ping(
    monkeypatch: pytest.MonkeyPatch, admission: str
) -> None:
    commits, app, _, close = _composed_webhook_runtime(monkeypatch, admission)
    client = TestClient(app)

    lifecycle = _deliver(client, "installation", {"action": "created", "installation": {"id": 5}})
    assert (lifecycle.status_code, len(commits)) == (200, int(admission == "restricted-unset"))
    assert lifecycle.json()["reason"] == (
        "unsupported_event" if admission == "restricted-unset" else "repository_not_admitted"
    )
    commits.clear()
    ping = _deliver(client, "ping", {"zen": "bounded", "hook_id": 7, "hook": {"id": 7}})
    assert (ping.status_code, ping.json()["reason"], len(commits)) == (200, "ignored_webhook", 1)
    close()


@pytest.mark.parametrize("admission", list(_REPOSITORY_ADMISSIONS))
def test_startup_warns_once_only_while_repository_admission_is_unset(
    monkeypatch: pytest.MonkeyPatch, admission: str
) -> None:
    output = StringIO()
    sink = logging.Logger("repository-admission-test", logging.INFO)
    sink.addHandler(logging.StreamHandler(output))
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition, "runtime_event_logger", lambda _: StructuredEventLogger(sink)
    )
    _, resources = runtime_composition.compose_non_enforcing_dependencies(
        _non_enforcing_settings(overrides=_REPOSITORY_ADMISSIONS[admission])
    )
    asyncio.run(resources.aclose())

    events = [json.loads(line) for line in output.getvalue().splitlines()]
    warnings = [
        (event["level"], event["setting"])
        for event in events
        if event["event"] == "repository_admission_unrestricted"
    ]
    assert warnings == ([("WARNING", _OWNERS)] if admission.endswith("unset") else [])


@pytest.mark.parametrize("unsupported_algorithm", (False, True))
def test_non_enforcing_runtime_rejects_invalid_cryptographic_material_without_leaking_it(
    unsupported_algorithm: bool,
) -> None:
    github_private_key = "github-private-key"
    if unsupported_algorithm:
        # The algorithm identifier 1.2.3.4 names no key algorithm.
        github_private_key = _private_key_pem(ed25519.Ed25519PrivateKey.generate()).replace(
            "K2Vw", "KgME", 1
        )
    settings = _non_enforcing_settings(github_private_key=github_private_key)

    result = compose_runtime_application(settings)

    assert result == RuntimeCompositionRejection(
        "runtime_dependencies_unavailable",
        ("runtime_configuration",),
    )
    assert github_private_key not in repr(result)


@pytest.mark.parametrize("key_field", ["github_private_key", "plan_signing_private_key"])
@pytest.mark.parametrize("key_kind", ["encrypted", "unsupported-curve", "wrong-algorithm"])
def test_unusable_private_keys_are_a_documented_composition_rejection(
    key_field: str, key_kind: str
) -> None:
    signing = key_field == "plan_signing_private_key"
    own_key: rsa.RSAPrivateKey | ed25519.Ed25519PrivateKey
    other_key: rsa.RSAPrivateKey | ed25519.Ed25519PrivateKey
    own_key = (
        ed25519.Ed25519PrivateKey.generate() if signing else rsa.generate_private_key(65537, 2048)
    )
    other_key = (
        rsa.generate_private_key(65537, 2048) if signing else ed25519.Ed25519PrivateKey.generate()
    )
    key_pem = {
        "encrypted": own_key.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"passphrase")
        ).decode("ascii"),
        "unsupported-curve": _unsupported_curve_private_key_pem(),
        "wrong-algorithm": _private_key_pem(other_key),
    }[key_kind]
    settings = _non_enforcing_settings()
    settings = (
        replace(settings, plan_signing_private_key=SecretValue(key_pem))
        if signing
        else replace(settings, github_private_key=SecretValue(key_pem))
    )

    with pytest.raises(runtime_composition.RuntimeDependencyConfigurationError) as captured:
        runtime_composition.compose_non_enforcing_dependencies(settings)

    assert key_pem.splitlines()[1] not in "".join(traceback.format_exception(captured.value))
    assert compose_runtime_application(settings) == RuntimeCompositionRejection(
        "runtime_dependencies_unavailable",
        ("runtime_configuration",),
    )


def test_unusable_certificate_bundle_is_a_documented_composition_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundle = tmp_path / "ca-certificates.crt"
    bundle.touch()
    monkeypatch.setattr(outbound_tls, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(outbound_tls, "_LINUX_CA_FILES", (str(bundle),))
    outbound_tls.outbound_tls_trust.cache_clear()
    try:
        result = compose_runtime_application(_non_enforcing_settings())
    finally:
        outbound_tls.outbound_tls_trust.cache_clear()

    assert result == RuntimeCompositionRejection(
        "runtime_dependencies_unavailable",
        ("runtime_configuration",),
    )


def test_invalid_database_dsn_is_rejected_before_network_clients_are_allocated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = replace(
        _non_enforcing_settings(),
        database_dsn=SecretValue("invalid-database-dsn"),
    )

    def unexpected_client(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("network client was allocated before pure preflight completed")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubAppTransportFactory", unexpected_client)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", unexpected_client)

    assert compose_runtime_application(settings) == RuntimeCompositionRejection(
        "runtime_dependencies_unavailable",
        ("runtime_configuration",),
    )


def test_configured_limits_reach_the_objects_that_enforce_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    proxy = "http://proxy.example.test:3128"
    settings = replace(
        _non_enforcing_settings(outbound_proxy_url=proxy, control_plane_identity=True),
        reconciliation_startup_timeout_seconds=37,
        reconciliation_scan_limit=73,
        shutdown_timeout_seconds=50,
    )
    _, resources = runtime_composition.compose_non_enforcing_dependencies(settings)
    asyncio.run(resources.aclose())

    routes = factory.call_args.args[0]
    assert type(routes) is HttpRouteDependencies
    assert type(resources.background) is RuntimeBackgroundGroup
    periodic = resources.background._primary
    assert type(periodic) is PeriodicReconciliationService
    assert periodic._startup_timeout_seconds == 37
    maintenance = periodic._scheduler._round_runner
    assert type(maintenance) is RuntimeMaintenanceRound
    assert type(maintenance._primary) is ReconciliationRoundService
    assert maintenance._primary._max_claims == 73
    assert (
        resources.shutdown_timeout_seconds == partition_shutdown_budget(50).resource_cleanup_seconds
    )
    assert routes.repository_attestation is not None
    attestation = routes.repository_attestation.service
    assert type(attestation) is RepositoryAttestationService
    assert type(attestation._provider) is GitHubReviewerProviderAdapter
    assert attestation._provider._outbound_proxy_url == proxy
    assert routes.observability is not None
    readiness = routes.observability.readiness
    assert type(readiness) is RuntimeReadiness
    assert readiness._required_probes == (("oidc_jwks", resources.jwks),)
    assert resources.diagnostics is routes.observability.diagnostics


@pytest.mark.parametrize(("request_timeout_seconds", "wait"), [(20, 4), (3, 1.5)])
def test_webhook_admission_starts_with_the_service_and_waits_within_its_deadline(
    monkeypatch: pytest.MonkeyPatch, request_timeout_seconds: int, wait: float
) -> None:
    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    _, resources = runtime_composition.compose_non_enforcing_dependencies(
        replace(_non_enforcing_settings(), request_timeout_seconds=request_timeout_seconds)
    )
    asyncio.run(resources.aclose())

    webhook = factory.call_args.args[0].webhook
    assert type(webhook.webhook_ingress) is ProcessWebhookAdmission
    assert webhook.webhook_ingress._maximum_wait_seconds == wait
    assert [item for item in resources.additional_resources if item is webhook.webhook_ingress]


def test_connected_composition_routes_github_and_jwks_through_one_proxy_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    class Engine:
        async def dispose(self) -> None:
            return None

    class GitHub:
        async def aclose(self) -> None:
            return None

    class Jwks:
        async def aclose(self) -> None:
            return None

    def create_github(**kwargs: object) -> GitHub:
        observed["github"] = kwargs["outbound_proxy_url"]
        return GitHub()

    def create_jwks(_: object, **kwargs: object) -> Jwks:
        observed["jwks"] = kwargs["outbound_proxy_url"]
        return Jwks()

    def stop_after_network_construction(**_: object) -> None:
        raise ValueError("stop after network construction")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "create_postgres_engine",
        lambda _, **__: Engine(),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubAppTransportFactory", create_github)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", create_jwks)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "compose_control_plane_runtime_dependencies",
        stop_after_network_construction,
    )

    result = compose_runtime_application(
        _non_enforcing_settings(
            outbound_proxy_url="http://proxy.example.test:3128",
        )
    )

    assert result == RuntimeCompositionRejection(
        "runtime_dependencies_unavailable",
        ("runtime_configuration",),
    )
    assert observed == {
        "github": "http://proxy.example.test:3128",
        "jwks": "http://proxy.example.test:3128",
    }


def test_control_plane_composition_routes_keycloak_through_the_connected_proxy_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    class StopAfterProviderCapture(Exception):
        pass

    def capture_provider(**kwargs: object) -> None:
        observed.update(kwargs)
        raise StopAfterProviderCapture

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_control_plane_composition,
        "KeycloakIntegration",
        capture_provider,
    )

    with pytest.raises(StopAfterProviderCapture):
        runtime_control_plane_composition.compose_control_plane_runtime_dependencies(
            settings=_non_enforcing_settings(
                outbound_proxy_url="http://proxy.example.test:3128",
                control_plane_identity=True,
            ),
            engine=object(),  # type: ignore[arg-type]
            clock=SystemClock(),
        )

    assert observed["outbound_proxy_url"] == "http://proxy.example.test:3128"


@pytest.mark.parametrize(
    "public_origin",
    [
        "https://coordinator.example.test",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
    ],
)
def test_control_plane_composition_accepts_every_admitted_public_origin(public_origin: str) -> None:
    dependencies = runtime_control_plane_composition.compose_control_plane_runtime_dependencies(
        settings=_non_enforcing_settings(control_plane_identity=True, public_origin=public_origin),
        engine=object(),  # type: ignore[arg-type]
        clock=SystemClock(),
    )

    assert dependencies.keycloak is not None
    asyncio.run(dependencies.keycloak.aclose())


@pytest.mark.parametrize(
    ("failure_stage", "expected_closed"),
    [
        ("github", ["engine"]),
        ("jwks", ["github", "engine"]),
        ("downstream", ["jwks", "github", "engine"]),
    ],
)
def test_non_enforcing_composition_rolls_back_every_constructed_resource(
    failure_stage: str,
    expected_closed: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[str] = []

    class Engine:
        async def dispose(self) -> None:
            closed.append("engine")

    class GitHub:
        async def aclose(self) -> None:
            closed.append("github")

    class Jwks:
        async def aclose(self) -> None:
            closed.append("jwks")

    def create_engine(_: str, **__: object) -> Engine:
        return Engine()

    def create_github(**_: object) -> GitHub:
        if failure_stage == "github":
            raise ValueError("GitHub construction failed")
        return GitHub()

    def create_jwks(_: object, **__: object) -> Jwks:
        if failure_stage == "jwks":
            raise ValueError("JWKS construction failed")
        return Jwks()

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_postgres_engine", create_engine)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubAppTransportFactory", create_github)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", create_jwks)
    if failure_stage == "downstream":

        def reject_authenticator(**_: object) -> None:
            raise ValueError("operator authentication construction failed")

        # noinspection PyUnresolvedReferences
        monkeypatch.setattr(
            runtime_composition,
            "compose_control_plane_runtime_dependencies",
            reject_authenticator,
        )

    assert compose_runtime_application(_non_enforcing_settings()) == RuntimeCompositionRejection(
        "runtime_dependencies_unavailable",
        ("runtime_configuration",),
    )
    assert closed == expected_closed


def test_non_enforcing_composition_preserves_primary_failure_and_continues_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[str] = []

    class Engine:
        async def dispose(self) -> None:
            closed.append("engine")
            raise RuntimeError("engine cleanup failed")

    class GitHub:
        async def aclose(self) -> None:
            closed.append("github")
            raise RuntimeError("GitHub cleanup failed")

    class Jwks:
        async def aclose(self) -> None:
            closed.append("jwks")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "create_postgres_engine",
        lambda _, **__: Engine(),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "GitHubAppTransportFactory",
        lambda **_: GitHub(),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "GitHubActionsJwksProvider",
        lambda _, **__: Jwks(),
    )

    def reject_authenticator(**_: object) -> None:
        raise ValueError("primary construction failed")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "compose_control_plane_runtime_dependencies",
        reject_authenticator,
    )

    with pytest.raises(runtime_composition.RuntimeDependencyConfigurationError) as captured:
        runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())

    primary = captured.value.__cause__
    assert isinstance(primary, ValueError)
    assert str(primary) == "primary construction failed"
    assert primary.__notes__ == ["runtime composition rollback also failed"]
    assert closed == ["jwks", "github", "engine"]


@pytest.mark.parametrize(
    "error_type",
    [DatabaseCompatibilityError, CommitOutcomeUnknown, CommittedButCleanupFailed],
)
def test_production_registration_persistence_failures_precede_runtime_resource_allocation(
    error_type: type[PersistenceError],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[str] = []

    class Engine:
        async def dispose(self) -> None:
            closed.append("engine")

    async def reject_registration(*_: object) -> None:
        raise error_type("sensitive persistence detail")

    monkeypatch.setattr(
        runtime_composition,
        "create_postgres_engine",
        lambda _, **__: Engine(),
    )
    monkeypatch.setattr(
        runtime_composition,
        "_register_production_admission",
        reject_registration,
    )

    with pytest.raises(runtime_composition.RuntimeDependencyConfigurationError) as captured:
        runtime_composition._compose_connected_dependencies(
            _non_enforcing_settings(),
            _production_grant(),
            SystemClock(),
            production_verifier=lambda _: _production_grant(),
            drain_verifier=lambda _: None,
        )

    assert str(captured.value) == "runtime dependency configuration is invalid"
    assert "sensitive" not in str(captured.value)
    assert isinstance(captured.value.__cause__, error_type)
    assert closed == []


def test_production_registration_cancellation_is_preserved_after_resource_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[str] = []

    class Engine:
        async def dispose(self) -> None:
            closed.append("engine")

    async def cancel_registration(*_: object) -> None:
        raise CommitCancelledOutcomeUnknown("registration commit was cancelled")

    monkeypatch.setattr(
        runtime_composition,
        "create_postgres_engine",
        lambda _, **__: Engine(),
    )
    monkeypatch.setattr(
        runtime_composition,
        "_register_production_admission",
        cancel_registration,
    )

    with pytest.raises(CommitCancelledOutcomeUnknown):
        runtime_composition._compose_connected_dependencies(
            _non_enforcing_settings(),
            _production_grant(),
            SystemClock(),
            production_verifier=lambda _: _production_grant(),
            drain_verifier=lambda _: None,
        )

    assert closed == []


def test_production_registration_engine_is_created_used_and_disposed_in_one_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, object]] = []
    grant = _production_grant()

    class RegistrationEngine:
        async def dispose(self) -> None:
            events.append(("dispose", id(asyncio.get_running_loop())))

    engine = RegistrationEngine()

    class Registrations:
        async def register(self, registration: object) -> None:
            events.append(("register", id(asyncio.get_running_loop())))
            assert registration is grant.registration

    class UnitOfWork:
        def __init__(self, candidate: object) -> None:
            assert candidate is engine
            self.production_admissions = Registrations()

        async def __aenter__(self) -> UnitOfWork:
            events.append(("enter", id(asyncio.get_running_loop())))
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append(("exit", id(asyncio.get_running_loop())))

        async def commit(self) -> None:
            events.append(("commit", id(asyncio.get_running_loop())))

    monkeypatch.setattr(
        runtime_composition,
        "create_postgres_engine",
        lambda _, **__: engine,
    )
    monkeypatch.setattr(runtime_composition, "PostgresIngressIssuanceUnitOfWork", UnitOfWork)

    asyncio.run(
        runtime_composition._register_production_admission(
            "postgresql+psycopg://authority.invalid/database",
            grant.registration,
        )
    )

    assert [name for name, _loop in events] == ["enter", "register", "commit", "exit", "dispose"]
    assert len({loop for _name, loop in events}) == 1


def test_production_registration_cleanup_failure_does_not_retain_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Engine:
        async def dispose(self) -> None:
            raise RuntimeError("postgresql://operator:cleanup-secret@example.invalid/database")

    class Registrations:
        async def register(self, _: object) -> None:
            raise ValueError("registration failed")

    class UnitOfWork:
        def __init__(self, _: object) -> None:
            self.production_admissions = Registrations()

        async def __aenter__(self) -> UnitOfWork:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "create_postgres_engine",
        lambda _, **__: Engine(),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "PostgresIngressIssuanceUnitOfWork", UnitOfWork)

    with pytest.raises(ValueError, match="registration failed") as captured:
        asyncio.run(
            runtime_composition._register_production_admission(
                "postgresql+psycopg://authority.invalid/database",
                _production_grant().registration,
            )
        )

    rendered = "".join(traceback.format_exception(captured.value))
    assert "cleanup-secret" not in rendered
    assert captured.value.__notes__ == [
        "production admission registration engine cleanup also failed"
    ]


def test_production_registration_precedes_runtime_engine_and_provider_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class Engine:
        async def dispose(self) -> None:
            events.append("runtime-engine-dispose")

    class GitHub:
        async def aclose(self) -> None:
            events.append("github-close")

    class Jwks:
        async def aclose(self) -> None:
            events.append("jwks-close")

    async def register(*_: object) -> None:
        events.append("register")

    def create_engine(_: str, **__: object) -> Engine:
        events.append("runtime-engine")
        return Engine()

    def create_github(**_: object) -> GitHub:
        events.append("github")
        return GitHub()

    def create_jwks(_: object, **__: object) -> Jwks:
        events.append("jwks")
        return Jwks()

    def stop_after_allocation(**_: object) -> None:
        raise ValueError("stop after provider allocation")

    monkeypatch.setattr(runtime_composition, "_register_production_admission", register)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_postgres_engine", create_engine)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubAppTransportFactory", create_github)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", create_jwks)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "compose_control_plane_runtime_dependencies",
        stop_after_allocation,
    )

    with pytest.raises(runtime_composition.RuntimeDependencyConfigurationError):
        runtime_composition._compose_connected_dependencies(
            _non_enforcing_settings(),
            _production_grant(),
            SystemClock(),
            production_verifier=lambda _: _production_grant(),
            drain_verifier=lambda _: None,
        )

    assert events == [
        "register",
        "runtime-engine",
        "github",
        "jwks",
        "jwks-close",
        "github-close",
        "runtime-engine-dispose",
    ]


def test_non_enforcing_composition_rejects_an_active_event_loop_before_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_engine(_: str, **__: object) -> None:
        raise AssertionError("resource allocated inside an active event loop")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_postgres_engine", unexpected_engine)

    async def compose_inside_loop() -> None:
        runtime_composition.compose_non_enforcing_dependencies(_non_enforcing_settings())

    with pytest.raises(RuntimeError, match="before the event loop starts"):
        asyncio.run(compose_inside_loop())


@pytest.mark.parametrize("ttl_seconds", [1, 300])
def test_runtime_passes_admitted_plan_lifetime_to_the_real_signer(
    monkeypatch: pytest.MonkeyPatch,
    ttl_seconds: int,
) -> None:
    signer = Mock(wraps=SignedPlanSigner)

    def stop_before_provider_allocation(*_: object, **__: object) -> None:
        raise ValueError("composition stopped after signer construction")

    monkeypatch.setattr(runtime_composition, "SignedPlanSigner", signer)
    monkeypatch.setattr(
        runtime_composition, "create_postgres_engine", stop_before_provider_allocation
    )
    settings = replace(_non_enforcing_settings(), plan_ttl_seconds=ttl_seconds)

    with pytest.raises(runtime_composition.RuntimeDependencyConfigurationError):
        runtime_composition._compose_connected_dependencies(settings, None, SystemClock())

    signer.assert_called_once()
    assert signer.call_args.kwargs["ttl_seconds"] == ttl_seconds


@pytest.mark.parametrize("admitted", [False, True], ids=["without-receipt", "with-receipt"])
def test_only_a_process_with_a_production_receipt_exports_its_expiry(
    admitted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def register(*_: object) -> None:
        return None

    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    monkeypatch.setattr(runtime_composition, "_register_production_admission", register)
    grant = _production_grant() if admitted else None
    _, resources = runtime_composition._compose_connected_dependencies(
        _non_enforcing_settings(),
        grant,
        SystemClock(),
        production_verifier=(lambda _: _production_grant()) if admitted else None,
        drain_verifier=(lambda _: None) if admitted else None,
    )
    asyncio.run(resources.aclose())

    metrics = factory.call_args.args[0].observability.metrics
    name = "ci_coordinator_production_admission_expiry_timestamp_seconds"
    exported = {key: value for key, value in prometheus_samples(metrics).items() if key[0] == name}
    assert exported == ({} if grant is None else {(name, ()): grant.not_after.timestamp()})


@pytest.mark.parametrize(
    ("bootstrap", "receipt_verifier", "drain_verifier"),
    [
        (False, False, True),
        (False, True, False),
        (False, True, True),
        (True, False, False),
        (True, False, True),
        (True, True, False),
    ],
)
def test_production_bootstrap_and_both_verifiers_are_one_composition_requirement(
    bootstrap: bool,
    receipt_verifier: bool,
    drain_verifier: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_allocation(*_: object, **__: object) -> None:
        raise AssertionError("incomplete production composition allocated resources")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_postgres_engine", reject_allocation)
    monkeypatch.setattr(runtime_composition, "_register_production_admission", reject_allocation)
    with pytest.raises(
        runtime_composition.ProductionAdmissionConfigurationError,
        match="production bootstrap and verifier must agree",
    ):
        runtime_composition._compose_connected_dependencies(
            _non_enforcing_settings(),
            _production_grant() if bootstrap else None,
            SystemClock(),
            production_verifier=(lambda _: _production_grant()) if receipt_verifier else None,
            drain_verifier=(lambda _: None) if drain_verifier else None,
        )


def _non_enforcing_settings(
    *,
    github_private_key: str | None = None,
    outbound_proxy_url: str | None = None,
    control_plane_identity: bool = False,
    public_origin: str = "https://coordinator.example.test",
    overrides: Mapping[str, str] | None = None,
) -> NonEnforcingRuntimeSettings:
    github_key = github_private_key or _private_key_pem(rsa.generate_private_key(65537, 2048))
    signing_key = _private_key_pem(ed25519.Ed25519PrivateKey.generate())
    mapping = {
        "CI_COORDINATOR_RUNTIME_MODE": "non_enforcing",
        "CI_COORDINATOR_BIND_HOST": "127.0.0.1",
        "CI_COORDINATOR_BIND_PORT": "8080",
        "CI_COORDINATOR_SHUTDOWN_TIMEOUT_SECONDS": "30",
        "CI_COORDINATOR_REQUEST_TIMEOUT_SECONDS": "20",
        "CI_COORDINATOR_MAXIMUM_RETAINED_BODY_BYTES": "33554432",
        "CI_COORDINATOR_DATABASE_POOL_SIZE": "16",
        "CI_COORDINATOR_DATABASE_POOL_TIMEOUT_SECONDS": "5",
        "CI_COORDINATOR_PLAN_TTL_SECONDS": "60",
        "CI_COORDINATOR_RECONCILIATION_INTERVAL_SECONDS": "30",
        "CI_COORDINATOR_RECONCILIATION_STARTUP_TIMEOUT_SECONDS": "30",
        "CI_COORDINATOR_RECONCILIATION_SCAN_LIMIT": "100",
        "CI_COORDINATOR_SHADOW_ROLLOUT_PROFILE_ID": "a" * 64,
        "CI_COORDINATOR_DATABASE_DSN": (
            "postgresql+psycopg://ci_coordinator:secret@127.0.0.1:5432/ci_coordinator"
        ),
        "CI_COORDINATOR_WEBHOOK_SECRET": "w" * 32,
        "CI_COORDINATOR_GITHUB_APP_ID": "1234",
        "CI_COORDINATOR_GITHUB_PRIVATE_KEY": github_key,
        "CI_COORDINATOR_PLAN_SIGNING_KEY_ID": "plan-key",
        "CI_COORDINATOR_PLAN_SIGNING_PRIVATE_KEY": signing_key,
        "CI_COORDINATOR_OIDC_AUDIENCE": "ci-coordinator",
        "CI_COORDINATOR_OIDC_ALLOWED_WORKFLOW_REFS": "workflow-a,workflow-b",
        "CI_COORDINATOR_OIDC_ALLOWED_JOB_WORKFLOW_REFS": "job-workflow-a",
        "CI_COORDINATOR_BREAK_GLASS_ACTOR_ID": "break-glass:v1:local-development",
        "CI_COORDINATOR_BREAK_GLASS_BEARER_TOKEN": "b" * 32,
        "CI_COORDINATOR_METRICS_BEARER_TOKEN": "m" * 32,
        "CI_COORDINATOR_CONTROL_PLANE_SCOPE_ALLOWLIST": "100:200",
    }
    if outbound_proxy_url is not None:
        mapping["CI_COORDINATOR_OUTBOUND_PROXY_URL"] = outbound_proxy_url
    if control_plane_identity:
        mapping.update(
            {
                "CI_COORDINATOR_CONTROL_PLANE_AUTH_MODE": "keycloak",
                "CI_COORDINATOR_KEYCLOAK_ISSUER": EXAMPLE_KEYCLOAK_ISSUER,
                "CI_COORDINATOR_KEYCLOAK_BROWSER_CLIENT_ID": "ci-coordinator-admin-ui",
                "CI_COORDINATOR_KEYCLOAK_BROWSER_CLIENT_SECRET": "k" * 32,
                "CI_COORDINATOR_KEYCLOAK_API_CLIENT_ID": "ci-coordinator-admin-api",
                "CI_COORDINATOR_PUBLIC_ORIGIN": public_origin,
                "CI_COORDINATOR_CONTROL_PLANE_SESSION_KEY": "A" * 43,
                "CI_COORDINATOR_CONTROL_PLANE_SESSION_MAXIMUM_SECONDS": "900",
                "CI_COORDINATOR_GITHUB_APP_CLIENT_ID": GITHUB_REVIEWER_CLIENT_ID,
                "CI_COORDINATOR_GITHUB_APP_CLIENT_SECRET": "r" * 32,
            }
        )
    mapping.update(overrides or {})
    result = admit_runtime_settings(mapping)
    assert isinstance(result, NonEnforcingRuntimeSettings)
    return result


def _production_subject() -> ProductionScopeSubject:
    return ProductionScopeSubject(
        scope=RepositoryScope(100, 200),
        config_epoch_id="1" * 64,
        compiled_policy_hash="2" * 64,
        policy_hash="3" * 64,
        catalog_hash="4" * 64,
        target_registry_hash="5" * 64,
        workflow_refs=("workflow-a",),
        job_workflow_refs=(),
    )


def _production_grant() -> ProductionAdmissionGrant:
    return make_production_admission_fixture(
        _production_subject(),
        now=datetime(2026, 7, 17, 12, tzinfo=UTC),
    ).grant


def _composed_webhook_runtime(
    monkeypatch: pytest.MonkeyPatch, admission: str
) -> tuple[list[PreparedDeliveryClaim], FastAPI, RuntimeMetrics, Callable[[], None]]:
    commits: list[PreparedDeliveryClaim] = []

    class Store:
        def __init__(self, _: object) -> None:
            return None

        async def commit(
            self, claim: PreparedDeliveryClaim, _: DurableWorkflowObservation | None
        ) -> DeliveryIdempotencyResult:
            commits.append(claim)
            return DeliveryClaimed(claim.key)

    async def inline(function: Callable[..., object], *arguments: object, **_: object) -> object:
        return function(*arguments)

    factory = Mock(wraps=create_app)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "TransactionalWebhookIngestionStore", Store)
    monkeypatch.setattr(runtime_composition, "create_app", factory)
    monkeypatch.setattr(to_process, "run_sync", inline)
    app, resources = runtime_composition.compose_non_enforcing_dependencies(
        _non_enforcing_settings(overrides=_REPOSITORY_ADMISSIONS[admission])
    )
    metrics = factory.call_args.args[0].observability.metrics
    return commits, app, metrics, lambda: asyncio.run(resources.aclose())


def _webhook_body(
    event_name: str, installation_id: int, repository_id: int, owner_id: int
) -> dict[str, object]:
    sha = f"{repository_id:040x}"
    event: dict[str, dict[str, object]] = {
        "push": {"ref": "refs/heads/main", "before": "a" * 40, "after": sha, "deleted": False},
        "pull_request": {
            "action": "labeled",
            "number": 5,
            "pull_request": {"base": {"sha": "a" * 40}, "head": {"sha": sha}},
        },
        "workflow_run": {
            "action": "completed",
            "workflow_run": {
                "id": 7,
                "run_attempt": 1,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "head_sha": sha,
                "head_branch": "main",
                "event": "push",
                "workflow_id": 5,
                "status": "completed",
                "conclusion": "success",
                "created_at": "2026-07-17T12:00:00Z",
                "run_started_at": "2026-07-17T12:00:00Z",
                "updated_at": "2026-07-17T12:01:00Z",
            },
        },
        "issues": {"action": "opened", "issue": {"number": 5}},
    }
    return {
        "installation": {"id": installation_id},
        "repository": {
            "id": repository_id,
            "name": "repository",
            "owner": {"login": "example", "id": owner_id},
        },
        **event[event_name],
    }


def _deliver(client: TestClient, event_name: str, payload: Mapping[str, object]) -> Response:
    body = json.dumps(payload).encode()
    signature = hmac.new(b"w" * 32, body, sha256).hexdigest()
    return client.post(
        "/webhooks/github",
        content=body,
        headers={
            "content-type": "application/json",
            "x-github-event": event_name,
            "x-github-delivery": sha256(event_name.encode() + body).hexdigest(),
            "x-hub-signature-256": f"sha256={signature}",
        },
    )


def _private_key_pem(key: rsa.RSAPrivateKey | ed25519.Ed25519PrivateKey) -> str:
    return key.private_bytes(
        Encoding.PEM,
        PrivateFormat.PKCS8,
        NoEncryption(),
    ).decode("ascii")


def _unsupported_curve_private_key_pem() -> str:
    """Encode a well-formed PKCS#8 key on secp112r1, a curve that cryptography does not load."""
    document = bytes.fromhex(
        "302c020100301006072a8648ce3d020106052b8104000604153013020101040e" + "01" * 14
    )
    label = "PRIVATE KEY"
    body = base64.b64encode(document).decode("ascii")
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n"


def _oidc_plan_request() -> PlanRequest:
    return PlanRequest(
        schema_version="dynamic-ci-plan-request/v2",
        request_id="settings-composition-authenticator-1",
        installation_id=100,
        repository_id=200,
        owner="example",
        repository="ci",
        event_name="pull_request",
        ref="refs/pull/42/merge",
        base_sha="a" * 40,
        head_sha="b" * 40,
        workflow_run_id=7001,
        run_attempt=1,
        pull_request_number=42,
        execution_sha="c" * 40,
    )


def _oidc_token(
    private_key: rsa.RSAPrivateKey,
    request: PlanRequest,
    *,
    job_workflow_ref: str,
    workflow_ref: str = "workflow-a",
    audience: str = "ci-coordinator",
    owner_id: int = 901,
) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "iss": "https://token.actions.githubusercontent.com",
            "aud": audience,
            "exp": int((now + timedelta(minutes=5)).timestamp()),
            "nbf": int((now - timedelta(minutes=1)).timestamp()),
            "repository": f"{request.owner}/{request.repository}",
            "repository_id": str(request.repository_id),
            "repository_owner_id": str(owner_id),
            "ref": request.ref,
            "run_id": str(request.workflow_run_id),
            "run_attempt": str(request.run_attempt),
            "event_name": request.event_name,
            "sha": request.execution_sha,
            "workflow_ref": workflow_ref,
            "workflow_sha": "d" * 40,
            "job_workflow_ref": job_workflow_ref,
            "job_workflow_sha": "e" * 40,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "settings-composition-key"},
    )


def _oidc_key_set(private_key: rsa.RSAPrivateKey) -> ActionsOidcJwkSet:
    public = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    assert type(public) is dict
    return ActionsOidcJwkSet(
        (
            {
                **public,
                "kid": "settings-composition-key",
                "use": "sig",
                "alg": "RS256",
            },
        )
    )

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from control_plane_http_support import (
    StaticControlPlaneAuthenticator,
    StaticMutationAdmission,
    StaticRoleAdmission,
    human_principal,
)
from httpx2 import ASGITransport, AsyncClient
from repository_activation_support import completed_discovery
from sqlalchemy import text

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.dependencies import (
    ConfigManagementRouteDependencies,
    HttpRouteDependencies,
)
from ci_coordinator.app.config_management import ConfigManagementService
from ci_coordinator.audit_replay import AuditEventInput, prepare_audit_event
from ci_coordinator.audit_replay.replay import AllAuditReplayFilter
from ci_coordinator.config_control import (
    PolicyAdmissionResult,
    PolicySourceFormat,
    RepositoryScope,
    ValidatedEpochDraft,
    admit_policy_document,
    epoch_integrity,
)
from ci_coordinator.config_epochs import (
    ConfigEpochActivationApplied,
    ConfigEpochActivationCommand,
    ConfigEpochActivationDuplicate,
    ConfigEpochActivationOperationConflict,
    ConfigEpochActivationRevisionConflict,
    ConfigEpochRegistrationCommand,
    ConfigEpochRegistrationCommitted,
    ConfigEpochRegistrationCreated,
    ConfigEpochRegistrationDuplicate,
    ConfigEpochReplayCommand,
    prepare_config_epoch_activation,
    prepare_config_epoch_registration,
)
from ci_coordinator.kernel import FixedClock
from ci_coordinator.persistence import (
    PersistenceInvariantViolation,
    PostgresConfigEpochUnitOfWork,
    PostgresUnitOfWork,
)
from ci_coordinator.persistence.config_epoch_schema_attestation import (
    config_epoch_lifecycle_schema_matches_contract,
)
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.runtime_adapters import TransactionalConfigEpochStore
from ci_coordinator.replay_cli import ReplayCommand, execute_replay
from ci_coordinator.runtime.policy_admission import ProcessPolicyAdmission

from ._audit_replay_support import load_test_audit_records
from ._config_epoch_support import config_epoch_draft
from ._temporal_lock_support import wait_for_blocked_operation

pytestmark = pytest.mark.persistence

_PROPOSAL_MANIFEST_ID = "proposal:" + "f" * 32
_AUTHORITY_EVIDENCE_HASH = "a" * 64
_AUTHORITY_OBSERVED_AT = "2026-07-14T11:59:59.000Z"


def test_register_activate_and_exact_operation_replay(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        draft = _draft("json")
        command = _command(draft.scope, draft.epoch_id, None, "activate-a")
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                assert isinstance(
                    await unit_of_work.config_epochs.register(draft),
                    ConfigEpochRegistrationCreated,
                )
                assert await unit_of_work.config_epochs.load_active(draft.scope) is None
                result = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(command)
                )
                assert isinstance(result, ConfigEpochActivationApplied)
                await unit_of_work.commit()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                snapshot = await unit_of_work.config_epochs.load_active(draft.scope)
                registration_replay = await unit_of_work.config_epochs.register(draft)
                replay = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(command)
                )
                await unit_of_work.rollback()
            assert snapshot is not None
            assert snapshot.active.epoch_id == draft.epoch_id
            assert snapshot.active.revision == 1
            assert snapshot.draft == draft
            assert snapshot.activated_at == datetime.fromisoformat(command.occurred_at)
            assert isinstance(registration_replay, ConfigEpochRegistrationDuplicate)
            assert isinstance(replay, ConfigEpochActivationDuplicate)
            assert replay.record.active == snapshot.active
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_worker_admission_covers_registration_export_and_repeated_active_loads(
    monkeypatch: pytest.MonkeyPatch,
    runtime_postgres_database_url: str,
) -> None:
    monkeypatch.setattr(epoch_integrity, "_admission_by_draft", OrderedDict())
    admissions = _observe_admissions(monkeypatch)

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            draft = await ProcessPolicyAdmission()(_draft("json").source_bytes, "json")
            assert isinstance(draft, ValidatedEpochDraft)
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                assert isinstance(
                    await unit_of_work.config_epochs.register_operation(
                        prepare_config_epoch_registration(
                            ConfigEpochRegistrationCommand(
                                draft=draft,
                                operation_id="register-worker-admitted",
                                actor="operator:123",
                                occurred_at="2026-07-14T12:00:00.000Z",
                            )
                        )
                    ),
                    ConfigEpochRegistrationCommitted,
                )
                assert (
                    await unit_of_work.config_epochs.load_epoch(draft.scope, draft.epoch_id)
                    == draft
                )
                assert isinstance(
                    await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _command(draft.scope, draft.epoch_id, None, "activate-worker-admitted")
                        )
                    ),
                    ConfigEpochActivationApplied,
                )
                await unit_of_work.commit()
            assert admissions == []

            monkeypatch.setattr(epoch_integrity, "_admission_by_draft", OrderedDict())
            for _ in range(10):
                async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                    snapshot = await unit_of_work.config_epochs.load_active(draft.scope)
                    await unit_of_work.rollback()
                assert snapshot is not None
                assert snapshot.draft == draft
            assert admissions == [draft.source_bytes]
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("document_schema_id", "changed"),
        ("producer_feasibility_profile_id", "changed"),
        ("compiled_policy_bytes", b"{}"),
        ("source_hash", "0" * 64),
    ],
)
def test_changed_stored_epoch_is_rejected_after_its_exact_draft_was_proved(
    monkeypatch: pytest.MonkeyPatch,
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    column: str,
    value: object,
) -> None:
    monkeypatch.setattr(epoch_integrity, "_admission_by_draft", OrderedDict())

    async def scenario() -> None:
        draft = _draft("json")
        engine = create_postgres_engine(runtime_postgres_database_url)
        migration_engine = create_postgres_engine(postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                await unit_of_work.config_epochs.register(draft)
                assert (
                    await unit_of_work.config_epochs.load_epoch(draft.scope, draft.epoch_id)
                    == draft
                )
                await unit_of_work.commit()
            async with migration_engine.begin() as connection:
                await connection.execute(text("SET LOCAL session_replication_role = replica"))
                await connection.execute(
                    text(f"UPDATE ci_coordinator.config_epochs SET {column} = :value"),
                    {"value": value},
                )
            admissions = _observe_admissions(monkeypatch)
            for _ in range(3):
                async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                    with pytest.raises(
                        PersistenceInvariantViolation, match="stored config epoch is invalid"
                    ):
                        await unit_of_work.config_epochs.load_epoch(draft.scope, draft.epoch_id)
            assert admissions == [draft.source_bytes]
        finally:
            await engine.dispose()
            await migration_engine.dispose()

    asyncio.run(scenario())


def test_rollback_cas_persists_bounded_reason_and_compared_epoch_evidence(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        active = _draft("json")
        target = _draft("yaml-1.2")
        reason = "restore conservative validation"
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                await unit_of_work.config_epochs.register(active)
                await unit_of_work.config_epochs.register(target)
                for epoch_id, revision, operation_id in (
                    (target.epoch_id, None, "initial"),
                    (active.epoch_id, 1, "superseding"),
                ):
                    assert isinstance(
                        await unit_of_work.config_epochs.activate(
                            prepare_config_epoch_activation(
                                _command(active.scope, epoch_id, revision, operation_id)
                            )
                        ),
                        ConfigEpochActivationApplied,
                    )
                await unit_of_work.commit()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                loaded_target = await unit_of_work.config_epochs.load_epoch(
                    active.scope,
                    target.epoch_id,
                )
                assert loaded_target == target
                assert (
                    await unit_of_work.config_epochs.load_epoch(
                        RepositoryScope(active.scope.installation_id, 999),
                        target.epoch_id,
                    )
                    is None
                )
                stale_comparison = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        ConfigEpochActivationCommand(
                            scope=active.scope,
                            target_epoch_id=target.epoch_id,
                            expected_revision=2,
                            operation_id="stale-comparison",
                            actor="operator:123",
                            occurred_at="2026-07-14T12:00:30.000Z",
                            mutation_kind="rollback",
                            expected_active_epoch_id="f" * 64,
                            coverage_relation="equal",
                            reason=reason,
                        )
                    )
                )
                assert isinstance(stale_comparison, ConfigEpochActivationRevisionConflict)
                rollback = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        ConfigEpochActivationCommand(
                            scope=active.scope,
                            target_epoch_id=target.epoch_id,
                            expected_revision=2,
                            operation_id="rollback-to-target",
                            actor="operator:123",
                            occurred_at="2026-07-14T12:01:00.000Z",
                            mutation_kind="rollback",
                            expected_active_epoch_id=active.epoch_id,
                            coverage_relation="equal",
                            reason=reason,
                        )
                    )
                )
                assert isinstance(rollback, ConfigEpochActivationApplied)
                await unit_of_work.commit()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                replay = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        ConfigEpochActivationCommand(
                            scope=active.scope,
                            target_epoch_id=target.epoch_id,
                            expected_revision=2,
                            operation_id="rollback-to-target",
                            actor="operator:123",
                            occurred_at="2026-07-14T13:01:00.000Z",
                            mutation_kind="rollback",
                            expected_active_epoch_id=target.epoch_id,
                            coverage_relation="equal",
                            reason=reason,
                        )
                    )
                )
                snapshot = await unit_of_work.config_epochs.load_active(active.scope)
                events = await load_test_audit_records(unit_of_work.audit_events)
                await unit_of_work.rollback()
            assert isinstance(replay, ConfigEpochActivationDuplicate)
            assert snapshot is not None
            assert snapshot.active.epoch_id == target.epoch_id
            assert snapshot.active.revision == 3
            event = next(item for item in events if item.event_type == "config-epoch-rollback/v1")
            assert event.payload == {
                "schemaVersion": "config-epoch-rollback-audit/v1",
                "operationId": "rollback-to-target",
                "expectedRevision": 2,
                "activeEpochId": active.epoch_id,
                "targetEpochId": target.epoch_id,
                "coverageRelation": "equal",
                "reason": reason,
            }

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                intervening = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _command(active.scope, active.epoch_id, 3, "intervening-activation")
                    )
                )
                assert isinstance(intervening, ConfigEpochActivationApplied)
                await unit_of_work.commit()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                retained = await unit_of_work.config_epochs.resolve_operation(
                    ConfigEpochReplayCommand(
                        scope=active.scope,
                        target_epoch_id=target.epoch_id,
                        expected_revision=2,
                        operation_id="rollback-to-target",
                        actor="operator:123",
                        mutation_kind="rollback",
                        reason=reason,
                    )
                )
                divergent = await unit_of_work.config_epochs.resolve_operation(
                    ConfigEpochReplayCommand(
                        scope=active.scope,
                        target_epoch_id=target.epoch_id,
                        expected_revision=2,
                        operation_id="rollback-to-target",
                        actor="operator:123",
                        mutation_kind="rollback",
                        reason="different rollback reason",
                    )
                )
                changed_snapshot = await unit_of_work.config_epochs.load_active(active.scope)
                await unit_of_work.rollback()
            assert retained == replay
            assert isinstance(divergent, ConfigEpochActivationOperationConflict)
            assert changed_snapshot is not None
            assert changed_snapshot.active.epoch_id == active.epoch_id
            assert snapshot.activated_at == datetime.fromisoformat("2026-07-14T12:01:00.000Z")
            assert changed_snapshot.activated_at == datetime.fromisoformat(
                "2026-07-14T12:00:00.000Z"
            )
            assert changed_snapshot.active.revision == 4
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_http_rollback_restores_only_a_policy_that_was_active_before(
    runtime_postgres_database_url: str,
) -> None:
    first, second, never_active = (
        completed_discovery(signal=signal).proposal.admission
        for signal in ("Full CI", "Full CI v2", "Full CI v3")
    )
    assert isinstance(first, ValidatedEpochDraft)
    assert isinstance(second, ValidatedEpochDraft)
    assert isinstance(never_active, ValidatedEpochDraft)

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        authorizer = AsyncMock()
        authorizer.allows_scope.return_value = True
        app = create_app(
            HttpRouteDependencies(
                config_management=ConfigManagementRouteDependencies(
                    authenticator=StaticControlPlaneAuthenticator(human_principal()),
                    role_admission=StaticRoleAdmission(),
                    mutation_admission=StaticMutationAdmission(),
                    admission=AsyncMock(),
                    queries=AsyncMock(),
                    use_case=ConfigManagementService(
                        authorizer=authorizer,
                        admission=AsyncMock(),
                        store=TransactionalConfigEpochStore(
                            lambda: PostgresConfigEpochUnitOfWork(engine)
                        ),
                        clock=FixedClock(datetime(2026, 9, 2, 10, tzinfo=UTC)),
                        activation_authorizer=AsyncMock(),
                        attested_activation_store=AsyncMock(),
                    ),
                )
            ),
            include_operator_ui=False,
            request_timeout_seconds=30,
        )
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                for draft in (first, second, never_active):
                    await unit_of_work.config_epochs.register(draft)
                for draft, revision, operation_id in (
                    (first, None, "activate-first"),
                    (second, 1, "activate-second"),
                ):
                    assert isinstance(
                        await unit_of_work.config_epochs.activate(
                            prepare_config_epoch_activation(
                                _command(draft.scope, draft.epoch_id, revision, operation_id)
                            )
                        ),
                        ConfigEpochActivationApplied,
                    )
                await unit_of_work.commit()

            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="https://example.test"
            ) as client:
                refused, restored = [
                    await client.post(
                        "/api/v1/config/rollbacks",
                        json={
                            "schemaVersion": "ci-config-epoch-rollback/v1",
                            "installationId": draft.scope.installation_id,
                            "repositoryId": draft.scope.repository_id,
                            "targetEpochId": draft.epoch_id,
                            "expectedRevision": 2,
                            "operationId": f"rollback-{draft.epoch_id[:8]}",
                            "reason": "restore the earlier policy",
                        },
                    )
                    for draft in (never_active, first)
                ]
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                snapshot = await unit_of_work.config_epochs.load_active(first.scope)
                await unit_of_work.rollback()

            assert (refused.status_code, refused.json()["error"]) == (404, "target_unavailable")
            assert restored.status_code == 200, restored.text
            assert (restored.json()["epochId"], restored.json()["revision"]) == (
                first.epoch_id,
                3,
            )
            assert snapshot is not None
            assert (snapshot.active.epoch_id, snapshot.active.revision) == (first.epoch_id, 3)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "activated_at",
    ["2026-13-14T12:00:00.000Z", "2026-07-14T12:00:00.000"],
    ids=["impossible-date", "no-time-zone"],
)
@pytest.mark.parametrize("loader", ["load_active", "load_replaceable_active"])
def test_an_invalid_activation_time_never_becomes_a_loaded_or_replaceable_policy(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    loader: Literal["load_active", "load_replaceable_active"],
    activated_at: str,
) -> None:
    async def scenario() -> None:
        draft = _draft("json")
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                await unit_of_work.config_epochs.register(draft)
                await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _command(draft.scope, draft.epoch_id, None, "activate-a")
                    )
                )
                await unit_of_work.commit()
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                loaded = await getattr(unit_of_work.config_epochs, loader)(draft.scope)
                assert loaded.activated_at == datetime(2026, 7, 14, 12, tzinfo=UTC)
                await unit_of_work.commit()
            async with admin_engine.begin() as connection:
                await connection.execute(text("SET LOCAL session_replication_role = replica"))
                await connection.execute(
                    text("UPDATE ci_coordinator.audit_events SET created_at = :activated_at"),
                    {"activated_at": activated_at},
                )

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                with pytest.raises(PersistenceInvariantViolation) as raised:
                    await getattr(unit_of_work.config_epochs, loader)(draft.scope)
                assert type(raised.value) is PersistenceInvariantViolation
                with pytest.raises(RuntimeError, match="not active"):
                    await unit_of_work.commit()
        finally:
            await engine.dispose()
            await admin_engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_pair_owned_activation_event_cannot_use_the_generic_ledger_port(
    runtime_postgres_database_url: str,
    version: Literal[1, 2],
) -> None:
    async def scenario() -> None:
        draft = _draft("json")
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with PostgresUnitOfWork(engine) as unit_of_work:
                prepared = prepare_config_epoch_activation(
                    replace(
                        _command(draft.scope, draft.epoch_id, None, "generic-port"),
                        activation_version=version,
                        review_operation_id=None if version == 1 else "review-1",
                    )
                )
                with pytest.raises(PersistenceInvariantViolation, match="pair-owned"):
                    await unit_of_work.audit_events.append(prepared._take_audit_event())
                with pytest.raises(RuntimeError, match="not active"):
                    await unit_of_work.commit()
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_activation_payload_generations_replay_exactly_and_export_through_generic_cli(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        draft = _draft("json")
        old = _command(draft.scope, draft.epoch_id, None, "legacy")
        current = replace(
            _command(draft.scope, draft.epoch_id, 1, "current"),
            activation_version=2,
            review_operation_id="chosen-review",
        )
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as transaction:
                await transaction.config_epochs.register(draft)
                for value in (old, current):
                    assert isinstance(
                        await transaction.config_epochs.activate(
                            prepare_config_epoch_activation(value)
                        ),
                        ConfigEpochActivationApplied,
                    )
                await transaction.commit()
            async with PostgresConfigEpochUnitOfWork(engine) as transaction:
                for value in (old, current):
                    replay = ConfigEpochReplayCommand.from_activation(value)
                    assert isinstance(
                        await transaction.config_epochs.resolve_operation(replay),
                        ConfigEpochActivationDuplicate,
                    )
                    cross = replace(
                        replay,
                        activation_version=2 if replay.activation_version == 1 else 1,
                        review_operation_id="chosen-review"
                        if replay.activation_version == 1
                        else None,
                    )
                    assert isinstance(
                        await transaction.config_epochs.resolve_operation(cross),
                        ConfigEpochActivationOperationConflict,
                    )
                changed = replace(
                    ConfigEpochReplayCommand.from_activation(current),
                    review_operation_id="other-review",
                )
                assert isinstance(
                    await transaction.config_epochs.resolve_operation(changed),
                    ConfigEpochActivationOperationConflict,
                )
            output = StringIO()
            assert (
                await execute_replay(
                    ReplayCommand(
                        database_dsn=runtime_postgres_database_url,
                        replay_filter=AllAuditReplayFilter(),
                        include_payload=True,
                    ),
                    stdout=output,
                )
                == 0
            )
            exported = json.loads(output.getvalue())
            assert exported["status"] == "valid"
            first, second = exported["events"]
            assert first["eventType"] == second["eventType"] == "config-epoch-activation/v1"
            assert first["payload"]["schemaVersion"] == "config-epoch-activation-audit/v1"
            assert "reviewOperationId" not in first["payload"]
            assert second["payload"]["schemaVersion"] == "config-epoch-activation-audit/v2"
            assert second["payload"]["reviewOperationId"] == "chosen-review"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_concurrent_expected_revision_has_at_most_one_success(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        first = _draft("json")
        second = _draft("yaml-1.2")
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                assert isinstance(
                    await unit_of_work.config_epochs.register(first),
                    ConfigEpochRegistrationCreated,
                )
                assert isinstance(
                    await unit_of_work.config_epochs.register(second),
                    ConfigEpochRegistrationCreated,
                )
                initial = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _command(first.scope, first.epoch_id, None, "initial")
                    )
                )
                assert isinstance(initial, ConfigEpochActivationApplied)
                await unit_of_work.commit()

            async def activate(operation_id: str) -> object:
                async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                    result = await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _command(second.scope, second.epoch_id, 1, operation_id)
                        )
                    )
                    if isinstance(result, ConfigEpochActivationApplied):
                        await unit_of_work.commit()
                    else:
                        await unit_of_work.rollback()
                    return result

            left, right = await asyncio.gather(activate("race-left"), activate("race-right"))
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                snapshot = await unit_of_work.config_epochs.load_active(first.scope)
                await unit_of_work.rollback()
            assert (
                sum(isinstance(value, ConfigEpochActivationApplied) for value in (left, right)) == 1
            )
            assert (
                sum(
                    isinstance(value, ConfigEpochActivationRevisionConflict)
                    for value in (left, right)
                )
                == 1
            )
            assert snapshot is not None
            assert snapshot.active.epoch_id == second.epoch_id
            assert snapshot.active.revision == 2
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_concurrent_first_activations_yield_one_success_and_one_revision_conflict(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        first = _draft("json")
        second = _draft("yaml-1.2")
        admin = create_postgres_engine(postgres_database_url)
        engine = create_postgres_engine(runtime_postgres_database_url)
        waiting = None
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                for draft in (first, second):
                    assert isinstance(
                        await unit_of_work.config_epochs.register(draft),
                        ConfigEpochRegistrationCreated,
                    )
                await unit_of_work.commit()

            async def activate_second() -> object:
                async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                    result = await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _command(second.scope, second.epoch_id, None, "first-right")
                        )
                    )
                    await unit_of_work.rollback()
                    return result

            # No pointer row exists yet, so only the scope lock can order the two activations.
            async with PostgresConfigEpochUnitOfWork(engine) as winner:
                applied = await winner.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _command(first.scope, first.epoch_id, None, "first-left")
                    )
                )
                assert isinstance(applied, ConfigEpochActivationApplied)
                assert winner._connection is not None
                holder = await winner._connection.scalar(text("SELECT pg_backend_pid()"))
                assert type(holder) is int
                waiting = asyncio.create_task(activate_second())
                await wait_for_blocked_operation(admin, holder, waiting)
                await winner.commit()
            async with asyncio.timeout(5):
                assert await waiting == ConfigEpochActivationRevisionConflict(
                    active=applied.record.active
                )
        finally:
            if waiting is not None and not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
            await engine.dispose()
            await admin.dispose()

    asyncio.run(scenario())


def test_catalog_attestation_rejects_a_same_name_weakened_constraint(
    postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                transaction = await connection.begin()
                try:
                    assert await config_epoch_lifecycle_schema_matches_contract(connection)
                    await connection.execute(
                        text(
                            "ALTER TABLE ci_coordinator.config_epochs DROP CONSTRAINT "
                            "ck_config_epochs_source_bytes_limit"
                        )
                    )
                    await connection.execute(
                        text(
                            "ALTER TABLE ci_coordinator.config_epochs ADD CONSTRAINT "
                            "ck_config_epochs_source_bytes_limit CHECK "
                            "(octet_length(source_bytes) <= 2097153)"
                        )
                    )
                    assert not await config_epoch_lifecycle_schema_matches_contract(connection)
                finally:
                    await transaction.rollback()
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_aba_rejects_a_stale_revision_and_allows_a_new_transition(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        first = _draft("json")
        second = _draft("yaml-1.2")
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                await unit_of_work.config_epochs.register(first)
                await unit_of_work.config_epochs.register(second)
                assert isinstance(
                    await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _command(first.scope, first.epoch_id, None, "initial")
                        )
                    ),
                    ConfigEpochActivationApplied,
                )
                assert isinstance(
                    await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _command(second.scope, second.epoch_id, 1, "to-b")
                        )
                    ),
                    ConfigEpochActivationApplied,
                )
                await unit_of_work.commit()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                stale = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _command(first.scope, first.epoch_id, 1, "stale-return-to-a")
                    )
                )
                assert isinstance(stale, ConfigEpochActivationRevisionConflict)
                assert stale.active is not None and stale.active.revision == 2
                await unit_of_work.rollback()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                fresh = await unit_of_work.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _command(first.scope, first.epoch_id, 2, "fresh-return-to-a")
                    )
                )
                assert isinstance(fresh, ConfigEpochActivationApplied)
                assert fresh.record.active.revision == 3
                await unit_of_work.commit()
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_audit_conflict_commits_neither_pointer_nor_activation(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        draft = _draft("json")
        operation_id = "conflicting-operation"
        key = f"config-epoch-activation:1:2:{operation_id}"
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with PostgresUnitOfWork(engine) as unit_of_work:
                await unit_of_work.audit_events.append(
                    prepare_audit_event(
                        AuditEventInput(
                            idempotency_key=key,
                            subject_type="policy-decision",
                            subject_id="unrelated",
                            event_type="unrelated",
                            created_at="2026-07-14T12:00:00.000Z",
                            actor="operator:123",
                            payload={"unrelated": True},
                        )
                    )
                )
                await unit_of_work.commit()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                await unit_of_work.config_epochs.register(draft)
                with pytest.raises(PersistenceInvariantViolation, match="idempotency"):
                    await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _command(draft.scope, draft.epoch_id, None, operation_id)
                        )
                    )
                with pytest.raises(RuntimeError, match="not active"):
                    await unit_of_work.commit()

            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                assert await unit_of_work.config_epochs.load_active(draft.scope) is None
                await unit_of_work.rollback()
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_immutable_epoch_and_activation_rows_reject_direct_mutation(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        draft = _draft("json")
        engine = create_postgres_engine(runtime_postgres_database_url)
        migration_engine = create_postgres_engine(postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(engine) as unit_of_work:
                await unit_of_work.config_epochs.register(draft)
                assert isinstance(
                    await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _command(draft.scope, draft.epoch_id, None, "initial")
                        )
                    ),
                    ConfigEpochActivationApplied,
                )
                await unit_of_work.commit()
            async with migration_engine.begin() as connection:
                with pytest.raises(Exception, match="config epoch history is immutable"):
                    async with connection.begin_nested():
                        await connection.execute(
                            text(
                                "UPDATE ci_coordinator.config_epochs SET source_hash = :hash "
                                "WHERE epoch_id = :epoch_id"
                            ),
                            {"hash": "0" * 64, "epoch_id": draft.epoch_id},
                        )
                with pytest.raises(Exception, match="config epoch history is immutable"):
                    async with connection.begin_nested():
                        await connection.execute(
                            text("DELETE FROM ci_coordinator.config_epoch_activations")
                        )
        finally:
            await engine.dispose()
            await migration_engine.dispose()

    asyncio.run(scenario())


def _draft(source_format: PolicySourceFormat) -> ValidatedEpochDraft:
    return config_epoch_draft(source_format)


def _observe_admissions(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    admissions: list[bytes] = []

    def admit(source: bytes, source_format: str) -> PolicyAdmissionResult:
        admissions.append(source)
        return admit_policy_document(source, source_format)

    monkeypatch.setattr(epoch_integrity, "admit_policy_document", admit)
    return admissions


def _command(
    scope: RepositoryScope,
    target_epoch_id: str,
    expected_revision: int | None,
    operation_id: str,
) -> ConfigEpochActivationCommand:
    return ConfigEpochActivationCommand(
        scope=scope,
        target_epoch_id=target_epoch_id,
        expected_revision=expected_revision,
        operation_id=operation_id,
        actor="operator:123",
        occurred_at="2026-07-14T12:00:00.000Z",
        proposal_manifest_id=_PROPOSAL_MANIFEST_ID,
        authority_evidence_hash=_AUTHORITY_EVIDENCE_HASH,
        authority_observed_at=_AUTHORITY_OBSERVED_AT,
    )

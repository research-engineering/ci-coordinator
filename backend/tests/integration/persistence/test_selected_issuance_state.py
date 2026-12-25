from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, insert, select, text, update

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.config_epochs import (
    ConfigEpochActivationApplied,
    ConfigEpochActivationCommand,
    prepare_config_epoch_activation,
)
from ci_coordinator.operator_controls import (
    ActiveOverride,
    OverrideApplied,
    OverrideAuditEvent,
    OverrideCommand,
)
from ci_coordinator.operator_controls.override import OverrideKind
from ci_coordinator.operator_controls.resolution import OverrideLookupUnavailable
from ci_coordinator.persistence import (
    PostgresConfigEpochUnitOfWork,
    PostgresIngressIssuanceUnitOfWork,
)
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.operator_override_codec import _prepare_applied_event
from ci_coordinator.persistence.operator_override_repository import (
    DurableOperatorOverrideStore,
    PostgresOperatorOverrideRepository,
    PostgresOperatorOverrideUnitOfWork,
)
from ci_coordinator.persistence.operator_override_schema import operator_overrides
from ci_coordinator.persistence.schema import (
    active_config_epochs,
    audit_events,
    issued_plan_envelopes,
)
from ci_coordinator.plan_issuance import (
    IssuanceGuardRejected,
    IssuanceStoreUnavailable,
    IssuedPlanRecord,
    SelectedExecution,
)
from ci_coordinator.production_admission.current_evidence import (
    CURRENT_PRODUCTION_OBSERVATION_SECONDS,
)

from ._reconciliation_support import database_time
from ._runtime_ingress_issuance_support import (
    _config_draft,
    _initialize_selected_state,
    _insert_epoch,
    _save_selected,
    _selected_record_and_guard,
)
from ._selected_generation_support import initialize_selected_generation
from ._temporal_lock_support import wait_for_blocked_operation

pytestmark = pytest.mark.persistence


def test_selected_issuance_is_linearized_with_the_active_config_epoch(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        now = datetime.now(UTC)
        active_draft = _config_draft("main")
        replacement_draft = _config_draft("develop")
        record, guard, registration = await _selected_record_and_guard(now, active_draft)
        admin_engine = create_postgres_engine(postgres_database_url)
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with admin_engine.begin() as connection:
                await _insert_epoch(connection, active_draft)
                await connection.execute(
                    insert(active_config_epochs).values(
                        installation_id=guard.scope.installation_id,
                        repository_id=guard.scope.repository_id,
                        epoch_id=guard.config_epoch_id,
                        revision=1,
                    )
                )

            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                assert await unit_of_work.issuance.save(record, guard) == IssuanceGuardRejected(
                    "authority_generation_changed"
                )
                await unit_of_work.commit()

            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                await unit_of_work.production_admissions.register(registration)
                await unit_of_work.commit()

            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                await unit_of_work.production_admissions.register(registration)
                await unit_of_work.commit()

            await initialize_selected_generation(admin_engine, runtime_engine, guard)

            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                assert await unit_of_work.issuance.save(record, guard) is None
                await unit_of_work.commit()

            async with admin_engine.begin() as connection:
                await _insert_epoch(connection, replacement_draft)
                await connection.execute(
                    update(active_config_epochs)
                    .where(
                        active_config_epochs.c.installation_id == guard.scope.installation_id,
                        active_config_epochs.c.repository_id == guard.scope.repository_id,
                    )
                    .values(epoch_id=replacement_draft.epoch_id, revision=2)
                )

            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                rejection = await unit_of_work.issuance.save(record, guard)
                await unit_of_work.commit()
            assert rejection == IssuanceGuardRejected("config_epoch_changed")

            async with admin_engine.begin() as connection:
                await connection.execute(
                    update(active_config_epochs)
                    .where(
                        active_config_epochs.c.installation_id == guard.scope.installation_id,
                        active_config_epochs.c.repository_id == guard.scope.repository_id,
                    )
                    .values(epoch_id=guard.config_epoch_id, revision=3)
                )
            controls = DurableOperatorOverrideStore(
                lambda: PostgresOperatorOverrideUnitOfWork(runtime_engine)
            )
            control_time = datetime.now(UTC)
            disabled = ActiveOverride.create(
                OverrideCommand(
                    kind="disable_omission",
                    scope=guard.scope,
                    subject_id=None,
                    operation_id="selected-issuance-disable",
                    actor="integration-test",
                    reason="prove the issuance kill switch",
                    expires_at=None,
                ),
                control_time,
            )
            assert isinstance(
                await controls.apply(disabled, OverrideAuditEvent.applied(disabled)),
                OverrideApplied,
            )
            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                disabled_result = await unit_of_work.issuance.save(record, guard)
                await unit_of_work.commit()
            assert disabled_result == IssuanceGuardRejected("override_active")

            released = ActiveOverride.create(
                OverrideCommand(
                    kind="enable_omission",
                    scope=guard.scope,
                    subject_id=disabled.override_id,
                    operation_id="selected-issuance-enable",
                    actor="integration-test",
                    reason="prove exact audited release",
                    expires_at=None,
                ),
                control_time,
            )
            assert isinstance(
                await controls.apply(released, OverrideAuditEvent.applied(released)),
                OverrideApplied,
            )
            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                replay = await unit_of_work.issuance.save(record, guard)
                await unit_of_work.commit()
            assert replay == record
        finally:
            await runtime_engine.dispose()
            await admin_engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("completion", ["commit", "rollback"])
def test_selected_issuance_waits_for_an_uncommitted_config_rollback(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    completion: str,
) -> None:
    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        runtime = create_postgres_engine(runtime_postgres_database_url)
        save = None
        try:
            earlier, active = _config_draft("develop"), _config_draft("main")
            record, guard, registration = await _selected_record_and_guard(
                await database_time(admin), active
            )
            async with PostgresConfigEpochUnitOfWork(runtime) as unit_of_work:
                for revision, draft in enumerate((earlier, active)):
                    await unit_of_work.config_epochs.register(draft)
                    activated = await unit_of_work.config_epochs.activate(
                        prepare_config_epoch_activation(
                            ConfigEpochActivationCommand(
                                scope=guard.scope,
                                target_epoch_id=draft.epoch_id,
                                expected_revision=revision or None,
                                operation_id=f"activate-{revision}",
                                actor="operator:123",
                                occurred_at="2026-07-14T12:00:00.000Z",
                                proposal_manifest_id="proposal:" + "f" * 32,
                                authority_evidence_hash="a" * 64,
                                authority_observed_at="2026-07-14T11:59:59.000Z",
                            )
                        )
                    )
                    assert isinstance(activated, ConfigEpochActivationApplied)
                await unit_of_work.commit()
            async with PostgresIngressIssuanceUnitOfWork(runtime) as authorities:
                await authorities.production_admissions.register(registration)
                await authorities.commit()
            await initialize_selected_generation(admin, runtime, guard)

            async with PostgresConfigEpochUnitOfWork(runtime) as replacement:
                restored = await replacement.config_epochs.activate(
                    prepare_config_epoch_activation(
                        ConfigEpochActivationCommand(
                            scope=guard.scope,
                            target_epoch_id=earlier.epoch_id,
                            expected_revision=2,
                            operation_id="restore-earlier-policy",
                            actor="operator:123",
                            occurred_at="2026-07-14T12:01:00.000Z",
                            mutation_kind="rollback",
                            expected_active_epoch_id=active.epoch_id,
                            coverage_relation="equal",
                            reason="replace the policy while its selected plan is being saved",
                        )
                    )
                )
                assert isinstance(restored, ConfigEpochActivationApplied)
                assert replacement._connection is not None
                holder = await replacement._connection.scalar(select(func.pg_backend_pid()))
                assert type(holder) is int
                save = asyncio.create_task(_save_selected(runtime, record, guard))
                await wait_for_blocked_operation(admin, holder, save)
                if completion == "commit":
                    await replacement.commit()
                else:
                    await replacement.rollback()
            async with asyncio.timeout(5):
                result = await save
            async with admin.connect() as observer:
                stored = await observer.scalar(select(issued_plan_envelopes.c.record_id))
            if completion == "commit":
                assert result == IssuanceGuardRejected("config_epoch_changed")
                assert stored is None
            else:
                assert result is None
                assert stored == record.record_id
        finally:
            if save is not None and not save.done():
                save.cancel()
                await asyncio.gather(save, return_exceptions=True)
            await runtime.dispose()
            await admin.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("completion", ["commit", "rollback", "cancel"])
@pytest.mark.parametrize("kind", ["force_full_ci", "disable_omission"])
def test_future_force_is_observed_after_the_scope_holder_releases(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    completion: str,
    kind: OverrideKind,
) -> None:
    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        runtime = create_postgres_engine(runtime_postgres_database_url)
        save = None
        try:
            draft = _config_draft("main")
            record, guard, registration = await _selected_record_and_guard(
                await database_time(admin), draft
            )
            await _initialize_selected_state(admin, runtime, draft, guard, registration)
            async with PostgresIngressIssuanceUnitOfWork(runtime) as positive:
                assert await positive.issuance.save(record, guard) is None
                await positive.rollback()
            async with admin.connect() as connection:
                assert await connection.scalar(select(issued_plan_envelopes.c.record_id)) is None
                audit_before = await connection.scalar(
                    select(func.count()).select_from(audit_events)
                )
            assert type(audit_before) is int
            applied_at = await database_time(admin) + timedelta(minutes=5)
            future = ActiveOverride.create(
                OverrideCommand(
                    kind,
                    guard.scope,
                    guard.reconciliation_subject_id if kind == "force_full_ci" else None,
                    "future-control-during-selected-issuance",
                    "integration-operator",
                    "committed future control must withhold selected authority",
                    applied_at + timedelta(minutes=5) if kind == "force_full_ci" else None,
                ),
                applied_at,
            )
            async with PostgresOperatorOverrideUnitOfWork(runtime) as writer:
                assert isinstance(
                    await writer.operator_overrides.apply(
                        future, _prepare_applied_event(future, OverrideAuditEvent.applied(future))
                    ),
                    OverrideApplied,
                )
                holder = await writer.operator_overrides._connection.scalar(
                    select(func.pg_backend_pid())
                )
                assert type(holder) is int
                before_release = await database_time(admin)
                save = asyncio.create_task(_save_selected(runtime, record, guard))
                await wait_for_blocked_operation(admin, holder, save)
                async with admin.connect() as observer:
                    assert (
                        await observer.scalar(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE :holder = ANY(pg_blocking_pids(pid)) "
                                "AND wait_event_type = 'Lock' AND wait_event = 'advisory' "
                                "AND query LIKE '%pg_advisory_xact_lock(%')"
                            ),
                            {"holder": holder},
                        )
                        is True
                    )
                    assert await observer.scalar(select(issued_plan_envelopes.c.record_id)) is None
                if completion == "cancel":
                    save.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        async with asyncio.timeout(5):
                            await save
                    await writer.rollback()
                elif completion == "commit":
                    await writer.commit()
                else:
                    await writer.rollback()
            if completion != "cancel":
                async with asyncio.timeout(5):
                    result = await save
                expected = (
                    IssuanceGuardRejected("override_active") if completion == "commit" else None
                )
                assert result == expected
            after_release = await database_time(admin)
            assert before_release <= after_release < future.applied_at
            if kind == "force_full_ci":
                assert future.command.expires_at is not None
                assert future.applied_at < future.command.expires_at
            current = guard.current_evidence
            assert current is not None
            assert after_release < min(
                record.envelope.expires_at,
                guard.not_after,
                current.database_started_at
                + timedelta(seconds=CURRENT_PRODUCTION_OBSERVATION_SECONDS),
            )
            async with admin.connect() as observer:
                stored = await observer.scalar(select(issued_plan_envelopes.c.record_id))
                assert stored == (record.record_id if completion == "rollback" else None)
                assert await observer.scalar(select(func.count()).select_from(audit_events)) == (
                    audit_before + (0 if completion == "cancel" else 1)
                )
                override_audit_id = await observer.scalar(
                    select(operator_overrides.c.audit_event_id).where(
                        operator_overrides.c.override_id == future.override_id
                    )
                )
                if completion == "commit":
                    assert type(override_audit_id) is str
                    assert (
                        await observer.scalar(
                            select(audit_events.c.event_type).where(
                                audit_events.c.audit_event_id == override_audit_id
                            )
                        )
                        == b"operator_override_applied"
                    )
                else:
                    assert override_audit_id is None
            if completion == "commit":
                controls = DurableOperatorOverrideStore(
                    lambda: PostgresOperatorOverrideUnitOfWork(runtime)
                )
                assert (
                    await controls.resolve_active(
                        scope=guard.scope,
                        subject_id=guard.reconciliation_subject_id,
                        now=after_release,
                    )
                    == OverrideLookupUnavailable()
                )
                async with PostgresOperatorOverrideUnitOfWork(runtime) as reader:
                    assert (
                        await reader.operator_overrides.resolve_active(
                            scope=guard.scope,
                            subject_id=guard.reconciliation_subject_id,
                            now=after_release,
                        )
                        == OverrideLookupUnavailable()
                    )
        finally:
            if save is not None and not save.done():
                save.cancel()
                await asyncio.gather(save, return_exceptions=True)
            await runtime.dispose()
            await admin.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["unregistered-subject", "record-of-another-request"])
def test_selected_issuance_requires_its_own_registered_subject(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    fault: str,
) -> None:
    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        runtime = create_postgres_engine(runtime_postgres_database_url)
        try:
            draft = _config_draft("main")
            record, guard, registration = await _selected_record_and_guard(
                await database_time(admin), draft
            )
            await _initialize_selected_state(
                admin,
                runtime,
                draft,
                guard,
                registration,
                register_subject=fault != "unregistered-subject",
            )
            attempted = record
            if fault == "record-of-another-request":
                payload = record.envelope.payload
                other = replace(payload.request, head_sha="e" * 40)
                attempted = IssuedPlanRecord.create(
                    "plan-issue:another-request",
                    other,
                    replace(record.envelope, payload=replace(payload, request=other)),
                )
            assert await _save_selected(runtime, attempted, guard) == IssuanceGuardRejected(
                "production_binding_invalid"
            )
            async with admin.connect() as observer:
                assert (
                    await observer.scalar(select(func.count()).select_from(issued_plan_envelopes))
                    == 0
                )
            if fault == "record-of-another-request":
                assert await _save_selected(runtime, record, guard) is None
        finally:
            await runtime.dispose()
            await admin.dispose()

    asyncio.run(scenario())


def test_selected_issuance_rejects_a_noncanonical_active_config_row(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        now = datetime.now(UTC)
        draft = _config_draft("main")
        record, guard, registration = await _selected_record_and_guard(now, draft)
        admin_engine = create_postgres_engine(postgres_database_url)
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with admin_engine.begin() as connection:
                await _insert_epoch(connection, draft, source_bytes=b"{}")
                await connection.execute(
                    insert(active_config_epochs).values(
                        installation_id=guard.scope.installation_id,
                        repository_id=guard.scope.repository_id,
                        epoch_id=guard.config_epoch_id,
                        revision=1,
                    )
                )
            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                await unit_of_work.production_admissions.register(registration)
                await unit_of_work.commit()

            await initialize_selected_generation(
                admin_engine, runtime_engine, guard, register_subject=False
            )
            with pytest.raises(IssuanceStoreUnavailable):
                await _save_selected(runtime_engine, record, guard)

            async with admin_engine.connect() as connection:
                assert (
                    await connection.scalar(
                        select(issued_plan_envelopes.c.record_id).where(
                            issued_plan_envelopes.c.record_id == record.record_id
                        )
                    )
                    is None
                )
        finally:
            await runtime_engine.dispose()
            await admin_engine.dispose()

    asyncio.run(scenario())


def test_native_selected_issuance_round_trips_exact_execution_authority(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        now = datetime.now(UTC)
        draft = _config_draft("main")
        record, guard, registration = await _selected_record_and_guard(
            now,
            draft,
            native_execution=True,
        )
        admin_engine = create_postgres_engine(postgres_database_url)
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            await _initialize_selected_state(
                admin_engine,
                runtime_engine,
                draft,
                guard,
                registration,
            )
            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                assert await unit_of_work.issuance.save(record, guard) is None
                await unit_of_work.commit()
            async with PostgresIngressIssuanceUnitOfWork(runtime_engine) as unit_of_work:
                replay = await unit_of_work.issuance.save(record, guard)
                await unit_of_work.rollback()

            assert replay == record
            assert replay is not None
            execution = replay.envelope.payload.execution
            assert isinstance(execution, SelectedExecution)
            assert execution.execution_kind == "native-job-set"
            assert execution.test_manifest_id is None
            assert execution.gate_provider_signal.kind == "declared-native"
        finally:
            await runtime_engine.dispose()
            await admin_engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("predecessor", "refusal"),
    [
        ("exact", None),
        ("missing", "stored omission enable target is missing"),
        ("wrong-scope", "stored omission enable target is missing"),
        ("non-disable", "stored omission enable transition is invalid"),
        ("later", "override_active"),
        ("state-removed", "operator override audit and state projection are inconsistent"),
    ],
    ids=("exact", "missing", "wrong-scope", "non-disable", "later", "state-removed"),
)
def test_selected_issuance_requires_the_exact_disable_predecessor_of_an_enable(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    predecessor: str,
    refusal: str | None,
) -> None:
    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        runtime = create_postgres_engine(runtime_postgres_database_url)
        try:
            draft = _config_draft("main")
            record, guard, registration = await _selected_record_and_guard(
                await database_time(admin), draft
            )
            await _initialize_selected_state(admin, runtime, draft, guard, registration)
            applied_at = await database_time(admin)

            def control(
                operation_id: str,
                kind: OverrideKind = "disable_omission",
                subject_id: str | None = None,
                scope: RepositoryScope = guard.scope,
            ) -> ActiveOverride:
                expires_at = applied_at + timedelta(hours=1) if kind == "force_full_ci" else None
                return ActiveOverride.create(
                    OverrideCommand(
                        kind,
                        scope,
                        subject_id,
                        operation_id,
                        "integration-test",
                        "an enable needs its exact disable predecessor",
                        expires_at,
                    ),
                    applied_at,
                )

            def release(target: ActiveOverride) -> ActiveOverride:
                return control(
                    f"release-{target.command.operation_id}", "enable_omission", target.override_id
                )

            disabled = control("disable")
            other = control("other-disable")
            other_scope = RepositoryScope(
                guard.scope.installation_id, guard.scope.repository_id + 1
            )
            foreign = control("foreign-disable", scope=other_scope)
            forced = control("force-another-subject", "force_full_ci", "another-subject")
            history = {
                "exact": (disabled, release(disabled)),
                "missing": (release(disabled),),
                "wrong-scope": (foreign, release(foreign)),
                "non-disable": (forced, release(forced)),
                "later": (release(disabled), disabled, other, release(other)),
                "state-removed": (disabled, release(disabled)),
            }[predecessor]
            controls = DurableOperatorOverrideStore(
                lambda: PostgresOperatorOverrideUnitOfWork(runtime)
            )
            # The command boundary refuses these histories, so admit them here. Every stored
            # control keeps its matching audit event, and only the predecessor is wrong.
            with monkeypatch.context() as patch:
                if predecessor not in ("exact", "state-removed"):
                    patch.setattr(
                        PostgresOperatorOverrideRepository,
                        "_transition_is_admitted",
                        AsyncMock(return_value=True),
                    )
                for override in history:
                    assert await controls.apply(
                        override, OverrideAuditEvent.applied(override)
                    ) == OverrideApplied(override)
            if predecessor == "state-removed":
                async with admin.begin() as connection:
                    await connection.execute(
                        delete(operator_overrides).where(
                            operator_overrides.c.override_id == disabled.override_id
                        )
                    )

            if refusal is None:
                assert await _save_selected(runtime, record, guard) is None
            elif refusal == "override_active":
                assert await _save_selected(runtime, record, guard) == IssuanceGuardRejected(
                    "override_active"
                )
            else:
                with pytest.raises(IssuanceStoreUnavailable) as raised:
                    await _save_selected(runtime, record, guard)
                assert str(raised.value.__cause__) == refusal
            async with admin.connect() as observer:
                stored = await observer.scalar(select(issued_plan_envelopes.c.record_id))
            assert stored == (record.record_id if refusal is None else None)
        finally:
            await runtime.dispose()
            await admin.dispose()

    asyncio.run(scenario())

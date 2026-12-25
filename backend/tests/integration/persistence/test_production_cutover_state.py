from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Self
from unittest.mock import AsyncMock, Mock

import pytest
from control_plane_http_support import (
    StaticControlPlaneAuthenticator,
    StaticMutationAdmission,
    StaticRoleAdmission,
    human_principal,
)
from httpx2 import ASGITransport, AsyncClient
from production_cutover_support import production_cutover_fixture
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.dependencies import (
    HttpRouteDependencies,
    ProductionCutoverRouteDependencies,
)
from ci_coordinator.api.http.routers.production_cutover import PRODUCTION_BEGIN_PATH
from ci_coordinator.app.production_cutover import ProductionCutoverService
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.kernel import hash_object
from ci_coordinator.operator_controls import (
    ActiveOverride,
    OverrideApplied,
    OverrideAuditEvent,
    OverrideCommand,
    OverrideConflict,
)
from ci_coordinator.operator_controls.resolution import (
    ActiveOverrideRecords,
    OverrideLookupUnavailable,
)
from ci_coordinator.operator_controls.use_cases import OverrideStoreResult
from ci_coordinator.persistence.operator_override_repository import (
    DurableOperatorOverrideStore,
    PostgresOperatorOverrideRepository,
    PostgresOperatorOverrideUnitOfWork,
)
from ci_coordinator.persistence.production_cutover_adapter import (
    TransactionalProductionCutoverStore,
)
from ci_coordinator.persistence.production_cutover_unit_of_work import (
    PostgresProductionCutoverUnitOfWork,
)
from ci_coordinator.persistence.repository_scope_lock import lock_repository_scope
from ci_coordinator.persistence.schema import (
    audit_events,
    production_evidence_bundles,
    production_scope_states,
)
from ci_coordinator.production_admission.cutover_commands import (
    ProductionCutoverApplied,
    ProductionCutoverRejected,
)

from ._production_cutover_support import CutoverDatabase, cutover_database
from ._reconciliation_support import database_time
from ._temporal_lock_support import wait_for_blocked_operation, wait_for_database_deadline

pytestmark = pytest.mark.persistence


async def _apply_control(
    db: CutoverDatabase,
    operation_id: str,
    released: str | None = None,
    *,
    ahead: timedelta = timedelta(0),
) -> tuple[ActiveOverride, OverrideStoreResult]:
    override = ActiveOverride.create(
        OverrideCommand(
            kind="disable_omission" if released is None else "enable_omission",
            scope=db.fixture.draft.scope,
            subject_id=released,
            operation_id=operation_id,
            actor="integration-operator",
            reason="incident during a production cutover",
            expires_at=None,
        ),
        await database_time(db.runtime) + ahead,
    )
    controls = DurableOperatorOverrideStore(lambda: PostgresOperatorOverrideUnitOfWork(db.runtime))
    return override, await controls.apply(override, OverrideAuditEvent.applied(override))


async def _disable_in_force(db: CutoverDatabase) -> ActiveOverride | None:
    controls = DurableOperatorOverrideStore(lambda: PostgresOperatorOverrideUnitOfWork(db.runtime))
    active = await controls.resolve_active(
        scope=db.fixture.draft.scope, subject_id=None, now=await database_time(db.runtime)
    )
    assert isinstance(active, ActiveOverrideRecords)
    return active.disable_dynamic


@pytest.mark.parametrize("applied_at", ["before-begin", "after-begin"])
def test_an_operator_disable_survives_activation_until_its_exact_release(
    postgres_database_url: str, runtime_postgres_database_url: str, applied_at: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            state = await db.stage()
            if applied_at == "after-begin":
                state = await db.begin(state)
            disabled, outcome = await _apply_control(db, "operator-disable")
            assert outcome == OverrideApplied(disabled)
            if applied_at == "before-begin":
                state = await db.begin(state)
            assert state.latch_override_id not in (None, disabled.override_id)

            _, outcome = await _apply_control(db, "second-operator-disable")
            assert outcome == OverrideConflict()
            _, outcome = await _apply_control(db, "release-cutover-latch", state.latch_override_id)
            assert outcome == OverrideConflict()
            assert await db.store.inspect(db.fixture.draft.scope) == state

            applied = await db.activate(state)
            assert isinstance(applied, ProductionCutoverApplied), applied
            assert applied.state.latch_override_id is None
            assert await _disable_in_force(db) == disabled
            _, outcome = await _apply_control(db, "release-old-latch", state.latch_override_id)
            assert outcome == OverrideConflict()

            released, outcome = await _apply_control(db, "operator-enable", disabled.override_id)
            assert outcome == OverrideApplied(released)
            assert await _disable_in_force(db) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["begin", "activate"])
def test_an_operator_disable_ahead_of_the_database_clock_only_delays_the_cutover(
    postgres_database_url: str, runtime_postgres_database_url: str, phase: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            state = await db.stage()
            if phase == "activate":
                state = await db.begin(state)
            disabled, outcome = await _apply_control(
                db, "operator-disable", ahead=timedelta(seconds=4)
            )
            assert outcome == OverrideApplied(disabled)

            early = (
                await db.activate(state)
                if phase == "activate"
                else await db.store.begin(db.command("begin", state.revision, hash_object({})))
            )
            assert await database_time(db.runtime) < disabled.applied_at
            assert early == ProductionCutoverRejected("override_conflict")
            assert await db.store.inspect(db.fixture.draft.scope) == state

            await wait_for_database_deadline(db.runtime, disabled.applied_at)
            if phase == "begin":
                state = await db.begin(state)
            applied = await db.activate(state)
            assert isinstance(applied, ProductionCutoverApplied), applied
            assert await _disable_in_force(db) == disabled

    asyncio.run(scenario())


def test_releasing_an_operator_disable_during_a_cutover_leaves_the_cutover_latch(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            latched = await db.begin(await db.stage())
            disabled, outcome = await _apply_control(db, "operator-disable")
            assert outcome == OverrideApplied(disabled)
            released, outcome = await _apply_control(db, "operator-enable", disabled.override_id)
            assert outcome == OverrideApplied(released)
            latch = await _disable_in_force(db)
            assert latch is not None
            assert latch.override_id == latched.latch_override_id
            assert await db.store.inspect(db.fixture.draft.scope) == latched

            assert isinstance(await db.activate(latched), ProductionCutoverApplied)
            assert await _disable_in_force(db) is None

    asyncio.run(scenario())


def test_activation_keeps_an_operator_disable_that_an_earlier_release_adopted_as_the_latch(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            staged = await db.stage()
            disabled, outcome = await _apply_control(db, "operator-disable")
            assert outcome == OverrideApplied(disabled)
            async with db.runtime.begin() as connection:
                await connection.execute(
                    update(production_scope_states).values(
                        revision=staged.revision + 1,
                        latch_override_id=disabled.override_id,
                        latch_applied_at=disabled.applied_at,
                    )
                )
            adopted = await db.store.inspect(db.fixture.draft.scope)
            assert adopted is not None
            _, outcome = await _apply_control(db, "enable-while-latched", disabled.override_id)
            assert outcome == OverrideConflict()

            applied = await db.activate(adopted)
            assert isinstance(applied, ProductionCutoverApplied), applied
            assert applied.state.latch_override_id is None
            assert await _disable_in_force(db) == disabled
            released, outcome = await _apply_control(db, "operator-enable", disabled.override_id)
            assert outcome == OverrideApplied(released)
            assert await _disable_in_force(db) is None

    asyncio.run(scenario())


def test_real_evidence_stage_latch_activation_restart_and_successor(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            fixture, scope = db.fixture, db.fixture.draft.scope
            assert await db.store.load_authority(scope, purpose="active") is None
            staged = await db.stage()
            assert (staged.revision, staged.generation, staged.active_authority_id) == (1, 0, None)
            assert (
                await db.store.load_evidence(scope, fixture.signed.grant.authority_id)
                == fixture.staged.canonical_bytes
            )
            assert (
                await db.store.load_evidence(
                    RepositoryScope(33, 44), fixture.signed.grant.authority_id
                )
                is None
            )
            assert await db.store.load_authority(scope, purpose="active") is None
            latched = await db.begin(staged)
            assert latched.latch_override_id is not None
            restarted = TransactionalProductionCutoverStore(
                lambda: PostgresProductionCutoverUnitOfWork(db.runtime)
            )
            assert await restarted.inspect(scope) == latched
            applied = await db.activate(latched)
            assert isinstance(applied, ProductionCutoverApplied), applied
            active = applied.state
            assert (active.generation, active.revoked_through_generation, active.revision) == (
                1,
                0,
                3,
            )
            assert active.latch_override_id is None
            assert await restarted.inspect(scope) == active
            retained = await restarted.load_authority(scope, purpose="active")
            assert retained is not None
            assert retained.envelope_canonical_json == fixture.signed.content
            assert retained.lookup == fixture.staged.lookup
            async with PostgresOperatorOverrideUnitOfWork(db.runtime) as transaction:
                overrides = await transaction.operator_overrides.resolve_active(
                    scope=scope, subject_id=None, now=await database_time(db.runtime)
                )
                assert overrides == ActiveOverrideRecords()

            successor = production_cutover_fixture(
                now=fixture.now, generation=2, signing_key=fixture.signing_key
            )
            next_staged = await db.stage(active.revision, fixture=successor)
            assert next_staged.active_authority_id == fixture.signed.grant.authority_id
            next_latched = await db.begin(next_staged, fixture=successor)
            assert next_latched.revoked_through_generation == 1
            assert next_latched.active_authority_id == fixture.signed.grant.authority_id
            assert await db.store.load_authority(scope, purpose="active") is None
            next_active = await db.activate(next_latched, fixture=successor)
            assert isinstance(next_active, ProductionCutoverApplied), next_active
            assert (next_active.state.generation, next_active.state.revoked_through_generation) == (
                2,
                1,
            )
            assert next_active.state.active_authority_id == successor.signed.grant.authority_id
            assert await restarted.inspect(scope) == next_active.state
            async with db.admin.connect() as connection:
                assert (
                    await connection.scalar(
                        select(func.count()).select_from(production_evidence_bundles)
                    )
                    == 1
                )
                assert (
                    await connection.scalar(
                        select(func.count())
                        .select_from(audit_events)
                        .where(audit_events.c.event_type == b"production_cutover_applied")
                    )
                    == 6
                )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("latched", "forbidden", "message"),
    [
        (
            False,
            {"revision": production_scope_states.c.revision + 5},
            "production state identity or revision is invalid",
        ),
        (
            False,
            {
                "generation": production_scope_states.c.generation + 1,
                "active_authority_id": production_scope_states.c.staged_authority_id,
                "staged_authority_id": None,
            },
            "production generation transition is invalid",
        ),
        (
            True,
            {"latch_override_id": None, "latch_applied_at": None},
            "production active authority cannot be rewritten",
        ),
    ],
    ids=["skipped-revision", "activation-without-latch", "released-latch"],
)
def test_database_rejects_a_scope_transition_outside_the_cutover_protocol(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    latched: bool,
    forbidden: dict[str, object],
    message: str,
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            state = await db.stage()
            if latched:
                state = await db.begin(state)
            with pytest.raises(IntegrityError) as caught:
                async with db.runtime.begin() as connection:
                    await connection.execute(
                        update(production_scope_states).values(
                            {"revision": production_scope_states.c.revision + 1, **forbidden}
                        )
                    )
            assert getattr(caught.value.orig, "sqlstate", None) == "23514"
            assert message in str(caught.value.orig)
            assert await db.store.inspect(db.fixture.draft.scope) == state
            if not latched:
                state = await db.begin(state)
            assert isinstance(await db.activate(state), ProductionCutoverApplied)

    asyncio.run(scenario())


def test_future_subject_force_does_not_change_repository_latch_transitions(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            controls = DurableOperatorOverrideStore(
                lambda: PostgresOperatorOverrideUnitOfWork(db.runtime)
            )
            at = await database_time(db.runtime)
            future = ActiveOverride.create(
                OverrideCommand(
                    "force_full_ci",
                    db.fixture.draft.scope,
                    "future-subject",
                    "future-subject-before-cutover",
                    "integration-operator",
                    "subject uncertainty must not become a repository latch",
                    at + timedelta(minutes=10),
                ),
                at + timedelta(minutes=5),
            )
            assert isinstance(
                await controls.apply(future, OverrideAuditEvent.applied(future)), OverrideApplied
            )
            assert (
                await controls.resolve_active(scope=future.command.scope, subject_id=None, now=at)
                == ActiveOverrideRecords()
            )
            latched = await db.begin(await db.stage())
            assert latched.latch_override_id is not None
            applied = await db.activate(latched)
            assert isinstance(applied, ProductionCutoverApplied), applied
            assert applied.state.latch_override_id is None
            observed = await database_time(db.runtime)
            assert observed < future.applied_at
            assert (
                await controls.resolve_active(
                    scope=future.command.scope, subject_id="future-subject", now=observed
                )
                == OverrideLookupUnavailable()
            )
            assert (
                await controls.resolve_active(
                    scope=future.command.scope, subject_id=None, now=observed
                )
                == ActiveOverrideRecords()
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["begin", "activate"])
def test_cutover_narrows_unavailable_override_knowledge_before_mutation(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            state = await db.stage()
            if phase == "activate":
                state = await db.begin(state)
            calls: list[tuple[RepositoryScope, str | None]] = []

            async def unavailable(
                self: PostgresOperatorOverrideRepository,
                *,
                scope: RepositoryScope,
                subject_id: str | None,
                now: datetime,
            ) -> OverrideLookupUnavailable:
                del self, now
                calls.append((scope, subject_id))
                return OverrideLookupUnavailable()

            async with db.admin.connect() as connection:
                audit_count = await connection.scalar(
                    select(func.count()).select_from(audit_events)
                )
            with monkeypatch.context() as patch:
                patch.setattr(PostgresOperatorOverrideRepository, "resolve_active", unavailable)
                if phase == "begin":
                    command = db.command("begin", state.revision, hash_object({}))
                    result = await db.store.begin(command)
                else:
                    command, drain, current = await db.activation_inputs(state)
                    result = await db.store.activate(
                        command, grant=db.fixture.signed.grant, current=current, drain=drain
                    )
            assert calls == [(state.scope, None)]
            assert result == ProductionCutoverRejected("override_conflict")
            assert await db.store.inspect(state.scope) == state
            assert await db.store.resolve(command) is None
            async with db.admin.connect() as connection:
                assert (
                    await connection.scalar(select(func.count()).select_from(audit_events))
                    == audit_count
                )

    asyncio.run(scenario())


def test_command_replay_is_exact_and_remains_historical_after_later_transitions(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            staged = await db.stage()
            command = db.stage_command()
            replay = await db.store.stage(
                command, grant=db.fixture.signed.grant, evidence=db.fixture.staged
            )
            assert replay == ProductionCutoverApplied(staged, duplicate=True)
            for conflicting in (
                replace(command, actor="another-operator"),
                replace(command, reason="other intent"),
                replace(command, expected_revision=1),
                replace(command, kind="begin", input_digest=hash_object({})),
            ):
                assert await db.store.resolve(conflicting) == ProductionCutoverRejected(
                    "command_conflict"
                )
            latched = await db.begin(staged)
            assert isinstance(await db.activate(latched), ProductionCutoverApplied)
            assert await db.store.resolve(command) == ProductionCutoverApplied(
                staged, duplicate=True
            )
            assert await db.store.inspect(db.fixture.draft.scope) != staged

    asyncio.run(scenario())


def test_two_activators_share_one_scope_revision_and_only_one_commits(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            latched = await db.begin(await db.stage())
            command, drain, current = await db.activation_inputs(latched)
            results = await asyncio.gather(
                *(
                    db.store.activate(
                        replace(command, operation_id=operation),
                        grant=db.fixture.signed.grant,
                        current=current,
                        drain=drain,
                    )
                    for operation in ("activation-a", "activation-b")
                )
            )
            assert sum(isinstance(result, ProductionCutoverApplied) for result in results) == 1
            assert sum(isinstance(result, ProductionCutoverRejected) for result in results) == 1
            async with db.admin.connect() as connection:
                state = (await connection.execute(select(production_scope_states))).mappings().one()
                assert (state["generation"], state["revision"]) == (1, 3)
                assert (
                    await connection.scalar(
                        select(func.count())
                        .select_from(audit_events)
                        .where(audit_events.c.event_type == b"production_cutover_applied")
                    )
                    == 3
                )

    asyncio.run(scenario())


def test_active_generation_can_be_revoked_before_staging_its_successor(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            applied = await db.activate(await db.begin(await db.stage()))
            assert isinstance(applied, ProductionCutoverApplied), applied
            active = applied.state
            assert active.staged_authority_id is None
            command = db.command("begin", active.revision, hash_object({}))
            for invalid, rejection in (
                (
                    replace(command, expected_revision=active.revision + 1),
                    ProductionCutoverRejected("revision_changed"),
                ),
                (
                    replace(command, authority_id="production_admission_" + "f" * 32),
                    ProductionCutoverRejected("stage_changed"),
                ),
                (
                    replace(command, scope=RepositoryScope(33, 44)),
                    ProductionCutoverRejected("revision_changed"),
                ),
            ):
                assert await db.store.begin(invalid) == rejection
                assert await db.store.inspect(active.scope) == active
                assert await db.store.resolve(invalid) is None
            latched = await db.begin(active)
            assert latched.generation == latched.revoked_through_generation == 1
            assert latched.active_authority_id == active.active_authority_id
            assert latched.staged_authority_id is None
            assert latched.latch_override_id is not None
            assert await db.activate(latched) == ProductionCutoverRejected("stage_changed")
            assert await db.store.inspect(active.scope) == latched

    asyncio.run(scenario())


class _ShortLockUnitOfWork(PostgresProductionCutoverUnitOfWork):
    async def __aenter__(self) -> Self:
        await super().__aenter__()
        await self.cutover._connection.execute(text("SET LOCAL lock_timeout = '300ms'"))
        return self


@pytest.mark.parametrize("failure", ["held-scope-lock", "lost-connection"])
def test_a_database_failure_inside_a_command_is_a_retryable_unavailable_answer(
    postgres_database_url: str, runtime_postgres_database_url: str, failure: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            staged = await db.stage()
            unit_of_work = (
                _ShortLockUnitOfWork
                if failure == "held-scope-lock"
                else PostgresProductionCutoverUnitOfWork
            )
            authorizer = AsyncMock()
            authorizer.allows_scope.return_value = True
            app = create_app(
                HttpRouteDependencies(
                    production_cutover=ProductionCutoverRouteDependencies(
                        StaticControlPlaneAuthenticator(human_principal()),
                        StaticRoleAdmission(),
                        StaticMutationAdmission(),
                        ProductionCutoverService(
                            authorizer=authorizer,
                            store=TransactionalProductionCutoverStore(
                                lambda: unit_of_work(db.runtime)
                            ),
                            epochs=Mock(),
                            verifier=Mock(),
                            drain_verifier=Mock(),
                            evidence_admission=AsyncMock(),
                            observe_activation=AsyncMock(),
                        ),
                    )
                ),
                include_operator_ui=False,
                request_timeout_seconds=30,
            )
            body = {
                "schemaVersion": "ci-coordinator.production-cutover-request/v1",
                "installationId": staged.scope.installation_id,
                "repositoryId": staged.scope.repository_id,
                "operationId": "begin-during-failure",
                "authorityId": staged.staged_authority_id,
                "expectedRevision": staged.revision,
                "reason": "retry after a temporary database failure",
            }
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="https://example.test",
            ) as client:
                async with db.admin.begin() as blocker:
                    await lock_repository_scope(blocker, staged.scope)
                    holder = await blocker.scalar(select(func.pg_backend_pid()))
                    assert type(holder) is int
                    request = asyncio.create_task(client.post(PRODUCTION_BEGIN_PATH, json=body))
                    if failure == "lost-connection":
                        await wait_for_blocked_operation(db.admin, holder, request)
                        async with db.admin.connect() as terminator:
                            assert await terminator.scalar(
                                text(
                                    "SELECT bool_and(pg_terminate_backend(pid)) "
                                    "FROM pg_stat_activity "
                                    "WHERE :holder = ANY(pg_blocking_pids(pid))"
                                ),
                                {"holder": holder},
                            )
                    async with asyncio.timeout(5):
                        refused = await request
                assert (refused.status_code, refused.json()) == (
                    503,
                    {"ok": False, "error": "unavailable"},
                )
                assert await db.store.inspect(staged.scope) == staged
                accepted = await client.post(PRODUCTION_BEGIN_PATH, json=body)
                assert accepted.status_code == 200, accepted.text

    asyncio.run(scenario())


def test_rollback_discards_stage_evidence_registration_state_and_audit(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            async with PostgresProductionCutoverUnitOfWork(db.runtime) as transaction:
                result = await transaction.cutover.stage(
                    db.stage_command(), db.fixture.signed.grant, db.fixture.staged
                )
                assert isinstance(result, ProductionCutoverApplied)
                await transaction.rollback()
            assert await db.store.inspect(db.fixture.draft.scope) is None
            assert (
                await db.store.load_evidence(
                    db.fixture.draft.scope, db.fixture.signed.grant.authority_id
                )
                is None
            )
            assert await db.store.resolve(db.stage_command()) is None
            async with db.admin.connect() as connection:
                assert (
                    await connection.scalar(
                        select(func.count()).select_from(production_evidence_bundles)
                    )
                    == 0
                )
                assert await connection.scalar(select(func.count()).select_from(audit_events)) == 0

    asyncio.run(scenario())

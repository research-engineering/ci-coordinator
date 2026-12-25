from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import pytest
from production_admission_support import ROLLOUT_PROFILE_ID
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.sql import Executable
from sqlalchemy.sql.expression import Select

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.operator_controls import (
    ActiveOverride,
    OverrideApplied,
    OverrideAuditEvent,
    OverrideCommand,
    OverrideDuplicate,
)
from ci_coordinator.operator_controls.resolution import (
    ActiveOverrideRecords,
    OverrideLookupUnavailable,
)
from ci_coordinator.operator_controls.use_cases import OverrideUnavailable
from ci_coordinator.persistence import (
    PostgresShadowReconciliationUnitOfWork,
    reconciliation_state_repository,
)
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.operator_override_repository import (
    DurableOperatorOverrideStore,
    PostgresOperatorOverrideUnitOfWork,
)
from ci_coordinator.persistence.reconciliation_queries import next_reconciliation_claim_statement
from ci_coordinator.persistence.schema import (
    ci_workflow_attempt_collections,
    reconciliation_subjects,
)
from ci_coordinator.persistence.shadow_evidence_repository import retained_shadow_evidence_blocks
from ci_coordinator.persistence.workbench_repository import PostgresWorkbenchRepository
from ci_coordinator.production_admission.cutover_commands import ProductionCutoverApplied
from ci_coordinator.reconciliation import (
    ReconciliationAttemptClaim,
    ReconciliationResult,
    ReconciliationSubject,
    ResultRecorded,
)
from ci_coordinator.shadow_mode import FullCiResult
from ci_coordinator.workbench_read_models.model import RepositoryDataSnapshot
from ci_coordinator.workbench_read_models.ports import WorkbenchReadError

from ._ci_economics_support import store as economics_store
from ._production_cutover_support import cutover_database
from ._reconciliation_support import claim, database_time, register, subject
from ._temporal_lock_support import wait_for_blocked_operation
from .conftest import wait_for_runtime_role_drain
from .test_production_shadow_evidence import _enabled_surface, _retain

pytestmark = pytest.mark.persistence

_HISTORY = 20_000
_SCOPE = RepositoryScope(101, 202)
_BARRIER = (1935, 7)
_SEED_FINISHED_SUBJECTS = """
    WITH history AS (
        SELECT encode(sha256(convert_to('finished-' || position, 'UTF8')), 'hex') AS id, position
        FROM generate_series(1, :count) AS position
    ), subjects AS (
        INSERT INTO ci_coordinator.reconciliation_subjects (
            subject_id, installation_id, repository_id, subject_canonical_json,
            contract_canonical_json, identity_hash, contract_hash, revision, created_at,
            deadline_at, next_attempt_at, attempt_count, max_attempts, backoff_seconds,
            max_backoff_seconds, claim_generation, execution_origin, result_revision
        )
        SELECT history.id, installation_id, repository_id, subject_canonical_json,
            contract_canonical_json, history.id, contract_hash, 0,
            created_at - INTERVAL '30 days' - position * INTERVAL '1 second',
            deadline_at - INTERVAL '30 days' - position * INTERVAL '1 second',
            next_attempt_at - INTERVAL '30 days' - position * INTERVAL '1 second',
            1, max_attempts, backoff_seconds, max_backoff_seconds, 1, 'full_ci', 0
        FROM ci_coordinator.reconciliation_subjects CROSS JOIN history
    )
    INSERT INTO ci_coordinator.reconciliation_results
    SELECT id, 0, convert_to('{}', 'UTF8'), repeat('0', 64) FROM history
"""
_SEED_FOREIGN_EVENTS = """
    WITH history AS (
        SELECT head.last_sequence + step AS position, head.last_event_hash AS head_hash,
            sha256(convert_to('event-' || head.last_sequence + step, 'UTF8')) AS digest
        FROM ci_coordinator.audit_ledger_head AS head, generate_series(1, :count) AS step
    ), events AS (
        INSERT INTO ci_coordinator.audit_events (
            sequence, idempotency_key, idempotency_key_digest, subject_type, subject_id,
            event_type, created_at, actor, payload_canonical_json, schema_version,
            audit_event_id, previous_event_hash, payload_hash, input_hash, event_hash
        )
        SELECT position, digest, digest, 'observation', digest,
            convert_to('webhook_delivery_claimed', 'UTF8'), '2026-07-15T10:00:00.000Z',
            convert_to('github', 'UTF8'), convert_to('{}', 'UTF8'), 'ci-audit-event/v1',
            'audit_' || left(encode(digest, 'hex'), 32),
            lag(digest, 1, head_hash) OVER (ORDER BY position), digest, digest, digest
        FROM history
    )
    UPDATE ci_coordinator.audit_ledger_head
    SET revision = last_sequence + :count, last_sequence = last_sequence + :count,
        last_event_hash = sha256(convert_to('event-' || last_sequence + :count, 'UTF8'))
"""
_SEED_SAFE_EVIDENCE = """
    WITH history AS (
        SELECT encode(sha256(convert_to('safe-' || position, 'UTF8')), 'hex') AS id
        FROM generate_series(1, :count) AS position
    ), subjects AS (
        INSERT INTO ci_coordinator.reconciliation_subjects (
            subject_id, installation_id, repository_id, subject_canonical_json,
            contract_canonical_json, identity_hash, contract_hash, revision, created_at,
            deadline_at, next_attempt_at, attempt_count, max_attempts, backoff_seconds,
            max_backoff_seconds, claim_generation, execution_origin
        )
        SELECT history.id, installation_id, repository_id, subject_canonical_json,
            contract_canonical_json, history.id, contract_hash, revision, created_at,
            deadline_at, next_attempt_at, attempt_count, max_attempts, backoff_seconds,
            max_backoff_seconds, claim_generation, execution_origin
        FROM ci_coordinator.reconciliation_subjects CROSS JOIN history
    )
    INSERT INTO ci_coordinator.shadow_evidence
    SELECT profile_id, repository, history.id, surface, record_canonical_json, semantic_hash
    FROM ci_coordinator.shadow_evidence CROSS JOIN history
"""
_ORPHAN_ONE_OVERRIDE_EVENT = """
    UPDATE ci_coordinator.audit_events
    SET event_type = convert_to('operator_override_applied', 'UTF8')
    WHERE sequence = 3
"""


@pytest.mark.parametrize("history", [0, _HISTORY])
def test_the_next_unfinished_subject_costs_the_same_after_a_long_history(
    postgres_database_url: str, runtime_postgres_database_url: str, history: int
) -> None:
    tables = ("reconciliation_subjects", "reconciliation_results")

    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            await register(engine, subject())
            await _seed(admin, _SEED_FINISHED_SUBJECTS, history, tables)
            await _drain(engine, postgres_database_url)
            before = await _blocks(admin, tables)
            acquired = await claim(engine, "1" * 64)
            assert acquired is not None and acquired.subject == subject()
            await _drain(engine, postgres_database_url)
            assert await _blocks(admin, tables) - before <= 40
            # Nothing else is due: the history of finished subjects is not read to prove that.
            before = await _blocks(admin, tables)
            assert await claim(engine, "2" * 64) is None
            await _drain(engine, postgres_database_url)
            assert await _blocks(admin, tables) - before <= 40
        finally:
            await engine.dispose()
            await admin.dispose()

    asyncio.run(scenario())


def test_eligible_collection_lookup_reads_only_the_collection_window(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    tables = ("reconciliation_subjects", "reconciliation_results")

    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            await register(engine, subject())
            await _seed(admin, _SEED_FINISHED_SUBJECTS, _HISTORY, tables)
            await _drain(engine, postgres_database_url)
            before = await _blocks(admin, tables)
            assert await economics_store(engine).register_eligible(limit=10) == 0
            await _drain(engine, postgres_database_url)
            assert await _blocks(admin, tables) - before <= 40

            acquired = await claim(engine, "1" * 64)
            assert acquired is not None
            await _finish(engine, acquired)
            assert await economics_store(engine).register_eligible(limit=10) == 1
            async with admin.connect() as connection:
                collected = await connection.scalar(
                    select(ci_workflow_attempt_collections.c.subject_id)
                )
            assert collected == subject().subject_id
        finally:
            await engine.dispose()
            await admin.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("history", [0, _HISTORY])
def test_the_shadow_evidence_check_of_a_cutover_does_not_read_the_safe_history(
    postgres_database_url: str, runtime_postgres_database_url: str, history: int
) -> None:
    tables = ("shadow_evidence", "reconciliation_subjects")

    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            surface = _enabled_surface(db)
            await _retain(db, surface, FullCiResult.PASSED, run_id=901)
            await _seed(db.admin, _SEED_SAFE_EVIDENCE, history, tables)

            async def blocked() -> bool:
                async with db.runtime.connect() as connection:
                    return await retained_shadow_evidence_blocks(
                        connection,
                        profile_id=ROLLOUT_PROFILE_ID,
                        repository_id=db.fixture.draft.scope.repository_id,
                        surfaces=(surface,),
                    )

            for expected in (False, True):
                await _drain(db.runtime, postgres_database_url)
                before = await _blocks(db.admin, tables)
                assert await blocked() is expected
                await _drain(db.runtime, postgres_database_url)
                assert await _blocks(db.admin, tables) - before <= 40
                if not expected:
                    await _retain(db, surface, FullCiResult.FAILED, run_id=902)

    asyncio.run(scenario())


@pytest.mark.parametrize("other_work", [False, True], ids=["nothing-else", "other-work"])
def test_a_claim_that_started_earlier_skips_a_subject_finished_meanwhile(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    other_work: bool,
) -> None:
    """The delayed statement has its snapshot before the first replica claims and finishes."""
    statements: list[datetime | None] = []

    def delayed_first_statement(due_by: datetime | None = None) -> Executable:
        statement = next_reconciliation_claim_statement(due_by)
        statements.append(due_by)
        assert isinstance(statement, Select)
        if len(statements) > 1:
            return statement
        barrier = "(SELECT pg_advisory_xact_lock_shared({}, {})) IS NOT NULL".format(*_BARRIER)
        return statement.where(text(barrier))

    monkeypatch.setattr(
        reconciliation_state_repository,
        "next_reconciliation_claim_statement",
        delayed_first_statement,
    )

    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            scope = db.fixture.draft.scope
            first, second = (
                ReconciliationSubject.create(
                    installation_id=scope.installation_id,
                    repository_id=scope.repository_id,
                    event_name="push",
                    ref="refs/heads/main",
                    base_sha="a" * 40,
                    head_sha="b" * 40,
                    workflow_run_id=run_id,
                    run_attempt=1,
                )
                for run_id in (901, 902)
            )
            now = await database_time(db.runtime)
            await register(db.runtime, first, created_at=now - timedelta(seconds=20))
            if other_work:
                await register(db.runtime, second, created_at=now - timedelta(seconds=10))
            async with db.admin.begin() as holder:
                await holder.execute(text("SELECT pg_advisory_xact_lock({}, {})".format(*_BARRIER)))
                holder_pid = await holder.scalar(select(func.pg_backend_pid()))
                assert type(holder_pid) is int
                delayed = asyncio.create_task(claim(db.runtime, "2" * 64))
                await wait_for_blocked_operation(db.admin, holder_pid, delayed)
                winner = await claim(db.runtime, "1" * 64)
                assert winner is not None and winner.subject == first
                await _finish(db.runtime, winner)
            acquired = await delayed

            assert len(statements) == 2
            if other_work:
                assert acquired is not None and acquired.subject == second
                await _finish(db.runtime, acquired)
            else:
                assert acquired is None
            async with db.admin.connect() as connection:
                rows = await connection.execute(
                    select(
                        reconciliation_subjects.c.claim_generation,
                        reconciliation_subjects.c.lease_token,
                        reconciliation_subjects.c.result_revision,
                    )
                )
                assert set(rows.tuples()) == {(1, None, 0)}
            latched = await db.begin(await db.stage())
            assert isinstance(await db.activate(latched), ProductionCutoverApplied)

    asyncio.run(scenario())


def test_override_reads_do_not_scan_the_audit_ledger(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        engine = create_postgres_engine(runtime_postgres_database_url)
        overrides = DurableOperatorOverrideStore(lambda: PostgresOperatorOverrideUnitOfWork(engine))
        try:
            override = await _applied_override(engine, overrides)
            await _seed(admin, _SEED_FOREIGN_EVENTS, _HISTORY, ("audit_events",))
            event = OverrideAuditEvent.applied(override)
            reads: tuple[Callable[[], Awaitable[object]], ...] = (
                lambda: overrides.apply(override, event),
                lambda: overrides.resolve_active(
                    scope=_SCOPE, subject_id="subject", now=override.applied_at
                ),
                lambda: PostgresWorkbenchRepository(engine).load(_SCOPE, limit=10),
            )
            results = []
            for read in reads:
                await _drain(engine, postgres_database_url)
                blocks = await _blocks(admin, ("audit_events",))
                scans = await _sequential_scans(admin, "audit_events")
                results.append(await read())
                await _drain(engine, postgres_database_url)
                assert await _sequential_scans(admin, "audit_events") == scans
                assert await _blocks(admin, ("audit_events",)) - blocks <= 40
            replayed, resolved, snapshot = results
            assert replayed == OverrideDuplicate(override)
            assert resolved == ActiveOverrideRecords(override, None)
            assert isinstance(snapshot, RepositoryDataSnapshot)
            assert snapshot.ledger_revision == _HISTORY + 1
            assert [item.override_id for item in snapshot.overrides] == [override.override_id]
        finally:
            await engine.dispose()
            await admin.dispose()

    asyncio.run(scenario())


def test_an_override_event_without_its_state_row_disables_every_override_read(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        engine = create_postgres_engine(runtime_postgres_database_url)
        overrides = DurableOperatorOverrideStore(lambda: PostgresOperatorOverrideUnitOfWork(engine))
        workbench = PostgresWorkbenchRepository(engine)
        try:
            override = await _applied_override(engine, overrides)
            event = OverrideAuditEvent.applied(override)
            await _seed(admin, _SEED_FOREIGN_EVENTS, 3, ("audit_events",))
            now = override.applied_at
            resolved = await overrides.resolve_active(scope=_SCOPE, subject_id="subject", now=now)
            assert resolved == ActiveOverrideRecords(override, None)
            assert await overrides.apply(override, event) == OverrideDuplicate(override)
            assert (await workbench.load(_SCOPE, limit=10)).ledger_revision == 4

            async with admin.begin() as connection:
                await connection.execute(text(_ORPHAN_ONE_OVERRIDE_EVENT))

            resolved = await overrides.resolve_active(scope=_SCOPE, subject_id="subject", now=now)
            assert isinstance(resolved, OverrideLookupUnavailable)
            assert isinstance(await overrides.apply(override, event), OverrideUnavailable)
            with pytest.raises(WorkbenchReadError):
                await workbench.load(_SCOPE, limit=10)
        finally:
            await engine.dispose()
            await admin.dispose()

    asyncio.run(scenario())


async def _applied_override(
    engine: AsyncEngine, store: DurableOperatorOverrideStore
) -> ActiveOverride:
    now = (await database_time(engine)).replace(microsecond=0)
    override = ActiveOverride.create(
        OverrideCommand(
            kind="force_full_ci",
            scope=_SCOPE,
            subject_id="subject",
            operation_id="operation-1",
            actor="operator",
            reason="incident",
            expires_at=now + timedelta(hours=1),
        ),
        applied_at=now,
    )
    assert await store.apply(override, OverrideAuditEvent.applied(override)) == OverrideApplied(
        override
    )
    return override


async def _finish(engine: AsyncEngine, acquired: ReconciliationAttemptClaim) -> None:
    async with PostgresShadowReconciliationUnitOfWork(engine) as transaction:
        recorded = await transaction.reconciliation.record_result(
            acquired,
            acquired.revision,
            ReconciliationResult(acquired.subject.subject_id, "success", ()),
        )
        assert isinstance(recorded, ResultRecorded)
        await transaction.commit()


async def _seed(admin: AsyncEngine, statement: str, count: int, tables: tuple[str, ...]) -> None:
    """Add history whose own cost cannot reach a later reading of the block counters.

    The vacuum leaves no work for an autovacuum. The flush reports the reads of this session
    now; without it an idle session reports them up to ten seconds later.
    """
    async with admin.connect() as session:
        connection = await session.execution_options(isolation_level="AUTOCOMMIT")
        await connection.execute(text(statement), {"count": count})
        for table in tables:
            await connection.execute(text(f"VACUUM (ANALYZE) ci_coordinator.{table}"))
        await connection.execute(text("SELECT pg_stat_force_next_flush()"))


async def _drain(engine: AsyncEngine, admin_url: str) -> None:
    """End the measured sessions, because a session reports its table statistics at its end."""
    await engine.dispose()
    await asyncio.to_thread(wait_for_runtime_role_drain, admin_url)


async def _blocks(admin: AsyncEngine, tables: tuple[str, ...]) -> int:
    async with admin.connect() as connection:
        blocks = await connection.scalar(
            text(
                "SELECT sum(heap_blks_read + heap_blks_hit + COALESCE(idx_blks_read, 0) "
                "+ COALESCE(idx_blks_hit, 0)) FROM pg_statio_user_tables "
                "WHERE schemaname = 'ci_coordinator' AND relname = ANY(:tables)"
            ),
            {"tables": list(tables)},
        )
    assert blocks is not None
    return int(blocks)


async def _sequential_scans(admin: AsyncEngine, table: str) -> int:
    async with admin.connect() as connection:
        scans = await connection.scalar(
            text(
                "SELECT seq_scan FROM pg_stat_user_tables "
                "WHERE schemaname = 'ci_coordinator' AND relname = :table"
            ),
            {"table": table},
        )
    assert type(scans) is int
    return scans

from __future__ import annotations

import asyncio
import json
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Literal, cast

import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.persistence._ci_economics_support import (
    database_now,
    provider_source,
    snapshot,
    store,
    subject,
    terminalize_reconciliation,
)
from tests.integration.persistence._temporal_lock_support import (
    wait_for_blocked_operation,
    wait_for_database_deadline,
)

from ci_coordinator.app.ci_economics import CiEconomicsCollectionService
from ci_coordinator.ci_economics import (
    AttemptIdentity,
    CiEconomicsEvidenceConflict,
    CiEconomicsStoreUnavailable,
    CollectionClaim,
    CollectionClaimAcquired,
    ProviderAttemptSnapshot,
    acquire_collection_claim,
    initial_collection_state,
    load_bundled_ci_economics_profile,
)
from ci_coordinator.ci_economics.read_models import IndependentAttemptSnapshot
from ci_coordinator.ci_economics.sources import (
    ProviderRunCollectionSource,
    ReconciliationCollectionSource,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.integrations.github.ci_economics_provider import GitHubCiEconomicsProvider
from ci_coordinator.integrations.github.reconciliation_observer import (
    GitHubActionsReconciliationObserver,
)
from ci_coordinator.integrations.github.reconciliation_observer_decoding import (
    ProviderJob,
    decode_job_page,
)
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.persistence import PostgresCiEconomicsUnitOfWork
from ci_coordinator.persistence.ci_economics_collection_codec import (
    decode_collection_state,
    encode_collection_record,
)
from ci_coordinator.persistence.ci_economics_collection_repository import (
    _PostgresCiEconomicsCollectionRepository,
)
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.errors import (
    CommitOutcomeUnknown,
    PersistenceInvariantViolation,
    StoreUnavailable,
)
from ci_coordinator.persistence.schema import (
    ci_workflow_attempt_collections,
    ci_workflow_attempt_snapshot_jobs,
    ci_workflow_attempt_snapshots,
    reconciliation_subjects,
)

pytestmark = pytest.mark.persistence

type HolderOperation = Literal["capture", "defer", "reject"]


def test_independent_snapshot_replays_without_reconciliation_or_v1_projection(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(330)
            provider = snapshot(target, now)
            source = ProviderRunCollectionSource(provider.attempt, now, "2026-03-10", "a" * 64)
            evidence = replace(provider, subject_id=source.source_id)
            state = initial_collection_state(
                source.source_id, now, now, load_bundled_ci_economics_profile().collection_policy
            )
            collection = store(engine)
            assert await collection.register_provider_source(source) == "registered"
            assert await collection.register_provider_source(source) == "replayed"
            assert (
                await collection.register_provider_source(
                    replace(source, source_evidence_digest="b" * 64)
                )
                == "source_conflict"
            )
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(
                        select(func.count()).select_from(reconciliation_subjects)
                    )
                    == 0
                )

            claim = await collection.claim_next(worker_id="1" * 64)
            assert claim is not None and claim.source == source
            assert await collection.record_snapshot(claim, evidence) == "captured"
            before = await _retained_rows(engine)
            assert before[0][0]["source_kind"] == "provider_run"
            assert before[0][0]["contract_hash"] is None
            assert before[0][0]["planned_route"] == "unknown"
            assert await collection.load_attempt(evidence.attempt) is None
            measured = await collection.load_measurements(evidence.attempt)
            assert measured is not None
            assert isinstance(measured.snapshot, IndependentAttemptSnapshot)
            assert measured.snapshot.source == source
            assert measured.snapshot.evidence == evidence
            assert measured.snapshot.retain_until == state.evidence_retain_until
            assert measured.measurements.runner_occupancy.known_value_ms == 3_000
            assert measured.measurements.queue.quality == "unknown"
            assert measured.measurements.queue.known_value_ms is None
            assert measured.measurements.attempt_wall.quality == "unknown"
            assert measured.measurements.attempt_wall.known_value_ms is None
            assert (
                measured.measurements.attempt_wall.reason_code == "attempt_wall_evidence_incomplete"
            )
            for wrong in (
                replace(
                    evidence.attempt, scope=replace(evidence.attempt.scope, installation_id=102)
                ),
                replace(evidence.attempt, scope=replace(evidence.attempt.scope, repository_id=203)),
                replace(evidence.attempt, workflow_run_id=331),
                replace(evidence.attempt, run_attempt=2),
                replace(evidence.attempt, head_sha="b" * 40),
            ):
                assert await collection.load_measurements(wrong) is None
            page = await collection.list_attempts(
                evidence.attempt.scope, after_cursor=None, limit=1
            )
            assert page.items == () and page.next_cursor is None

            async with PostgresCiEconomicsUnitOfWork(engine) as transaction:
                assert (
                    await transaction.ci_economics.record_snapshot(
                        evidence, source, retain_until=state.evidence_retain_until
                    )
                    == "replayed"
                )
                await transaction.commit()
            changed = replace(
                snapshot(target, now + timedelta(seconds=1)), subject_id=source.source_id
            )
            async with PostgresCiEconomicsUnitOfWork(engine) as transaction:
                with pytest.raises(CiEconomicsEvidenceConflict):
                    await transaction.ci_economics.record_snapshot(
                        changed, source, retain_until=state.evidence_retain_until
                    )
            assert await _retained_rows(engine) == before
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["capture", "defer", "reject"])
def test_every_holder_transition_rejects_substituted_source_contract(
    runtime_postgres_database_url: str,
    operation: HolderOperation,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(329)
            evidence = snapshot(target, now)
            collection = store(engine)
            await terminalize_reconciliation(engine, target, now)
            assert await collection.register_eligible(limit=1) == 1
            claim = await collection.claim_next(worker_id="1" * 64)
            assert claim is not None
            assert isinstance(claim.source, ReconciliationCollectionSource)
            signals = claim.source.contract.provider_signals
            assert len(signals) == 1
            changed_contract = replace(
                claim.source.contract,
                provider_signals=(),
            )
            assert changed_contract.contract_hash != claim.source.contract.contract_hash
            substituted = replace(claim, source=replace(claim.source, contract=changed_contract))
            assert substituted.source.source_id == claim.source.source_id
            async with engine.connect() as connection:
                before = tuple(
                    (await connection.execute(select(ci_workflow_attempt_collections))).all()
                )

            async with PostgresCiEconomicsUnitOfWork(engine) as transaction:
                with pytest.raises(PersistenceInvariantViolation):
                    await _holder_transition(
                        transaction.ci_economics_collection, substituted, evidence, operation
                    )

            async with engine.connect() as connection:
                after = tuple(
                    (await connection.execute(select(ci_workflow_attempt_collections))).all()
                )
            assert after == before
            assert await _retained_rows(engine) == ((), ())
            assert await collection.record_snapshot(claim, evidence) == "captured"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_first", [False, True])
def test_source_coexistence_preserves_first_snapshot_and_each_original_lifetime(
    runtime_postgres_database_url: str, provider_first: bool
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(335)
            evidence = snapshot(target, now)
            independent = ProviderRunCollectionSource(
                evidence.attempt, now - timedelta(hours=1), "2026-03-10", "a" * 64
            )
            collection = store(engine)
            first_rows = None
            for is_provider in (provider_first, not provider_first):
                if is_provider:
                    assert await collection.register_provider_source(independent) == "registered"
                    source_id = independent.source_id
                else:
                    await terminalize_reconciliation(engine, target, now)
                    assert await collection.register_eligible(limit=1) == 1
                    source_id = target.subject_id
                claim = await collection.claim_next(worker_id="1" * 64)
                assert claim is not None and claim.source.source_id == source_id
                selected_evidence = replace(evidence, subject_id=source_id)
                if first_rows is None:
                    assert await collection.record_snapshot(claim, selected_evidence) == "captured"
                    first_rows = await _retained_rows(engine)
                    assert len(first_rows[0]) == len(first_rows[1]) == 1
                else:
                    async with engine.connect() as connection:
                        before = tuple(
                            (
                                await connection.execute(
                                    select(ci_workflow_attempt_collections).order_by(
                                        ci_workflow_attempt_collections.c.subject_id
                                    )
                                )
                            )
                            .mappings()
                            .all()
                        )
                    assert len(before) == 2
                    assert len({row["evidence_retain_until"] for row in before}) == 2
                    with pytest.raises(CiEconomicsEvidenceConflict):
                        await collection.record_snapshot(claim, selected_evidence)
                    assert await _retained_rows(engine) == first_rows
                    async with engine.connect() as connection:
                        after = tuple(
                            (
                                await connection.execute(
                                    select(ci_workflow_attempt_collections).order_by(
                                        ci_workflow_attempt_collections.c.subject_id
                                    )
                                )
                            )
                            .mappings()
                            .all()
                        )
                    assert after == before
            selected = await collection.load_measurements(evidence.attempt)
            assert selected is not None and first_rows is not None
            assert selected.snapshot.retain_until == first_rows[0][0]["retain_until"]
            assert isinstance(selected.snapshot, IndependentAttemptSnapshot) is provider_first
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_snapshot_replay_preserves_original_evidence_and_rejects_conflicting_facts(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(320)
            evidence = snapshot(target, now)
            collection = store(engine)
            await terminalize_reconciliation(engine, target, now)
            assert await collection.register_eligible(limit=1) == 1
            claim = await collection.claim_next(worker_id="1" * 64)
            assert claim is not None
            assert isinstance(claim.source, ReconciliationCollectionSource)

            async with PostgresCiEconomicsUnitOfWork(engine) as transaction:
                state, _ = await transaction.ci_economics_collection._lock_claim_state(claim)
                retain_until = state.evidence_retain_until
                assert (
                    await transaction.ci_economics.record_snapshot(
                        evidence, claim.source, retain_until=retain_until
                    )
                    == "captured"
                )
                assert (
                    await transaction.ci_economics_collection.record_snapshot(claim, evidence)
                    == "captured"
                )
                await transaction.commit()

            before = await _retained_rows(engine)
            async with PostgresCiEconomicsUnitOfWork(engine) as transaction:
                assert (
                    await transaction.ci_economics.record_snapshot(
                        evidence, claim.source, retain_until=retain_until
                    )
                    == "replayed"
                )
                await transaction.commit()
            assert await _retained_rows(engine) == before

            async with PostgresCiEconomicsUnitOfWork(engine) as transaction:
                with pytest.raises(CiEconomicsEvidenceConflict):
                    await transaction.ci_economics.record_snapshot(
                        snapshot(target, now + timedelta(seconds=1)),
                        claim.source,
                        retain_until=retain_until,
                    )
            assert await _retained_rows(engine) == before
            assert await collection.record_snapshot(claim, evidence) == "claim_lost"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_concurrent_duplicate_completions_capture_exactly_once(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(321)
            evidence = snapshot(target, now)
            collection = store(engine)
            await terminalize_reconciliation(engine, target, now)
            assert await collection.register_eligible(limit=1) == 1
            claim = await collection.claim_next(worker_id="1" * 64)
            assert claim is not None

            async with asyncio.timeout(20), asyncio.TaskGroup() as group:
                completions = [
                    group.create_task(store(engine).record_snapshot(claim, evidence))
                    for _ in range(2)
                ]

            assert sorted(task.result() for task in completions) == ["captured", "claim_lost"]
            headers, jobs = await _retained_rows(engine)
            assert len(headers) == len(jobs) == 1
            assert headers[0]["subject_id"] == jobs[0]["subject_id"] == target.subject_id
            retained = await collection.load_attempt(evidence.attempt)
            assert retained is not None
            assert retained.snapshot.jobs == evidence.jobs
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("commit_succeeds", (False, True))
def test_public_snapshot_completion_rejects_commit_failure_without_assuming_rollback(
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    commit_succeeds: bool,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(323)
            evidence = snapshot(target, now)
            collection = store(engine)
            await terminalize_reconciliation(engine, target, now)
            assert await collection.register_eligible(limit=1) == 1
            claim = await collection.claim_next(worker_id="1" * 64)
            assert claim is not None
            commit = PostgresCiEconomicsUnitOfWork.commit

            async def fail_commit(transaction: PostgresCiEconomicsUnitOfWork) -> None:
                pending = await transaction.ci_economics.load_attempt(evidence.attempt)
                assert pending is not None
                if commit_succeeds:
                    await commit(transaction)
                    raise CommitOutcomeUnknown("injected acknowledgement failure")
                raise StoreUnavailable("injected pre-commit failure")

            with monkeypatch.context() as patch:
                # noinspection PyUnresolvedReferences
                patch.setattr(PostgresCiEconomicsUnitOfWork, "commit", fail_commit)
                with pytest.raises(CiEconomicsStoreUnavailable, match="snapshot"):
                    await collection.record_snapshot(claim, evidence)

            headers, jobs = await _retained_rows(engine)
            assert len(headers) == len(jobs) == int(commit_succeeds)
            expected = "claim_lost" if commit_succeeds else "captured"
            assert await collection.record_snapshot(claim, evidence) == expected
            retained = await collection.load_attempt(evidence.attempt)
            assert retained is not None
            assert retained.snapshot.jobs == evidence.jobs
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_overdue_sources_are_claimed_by_due_time_across_states(
    runtime_postgres_database_url: str,
) -> None:
    policy = load_bundled_ci_economics_profile().collection_policy

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)

            def ago(minutes: float) -> datetime:
                return now - timedelta(minutes=minutes)

            def pending(run: int, *, created: float, due: float) -> dict[str, object]:
                source = provider_source(run, ago(created))
                state = initial_collection_state(
                    source.source_id, source.run_created_at, ago(due), policy
                )
                return encode_collection_record(state, source)

            abandoned = provider_source(2, ago(120))
            acquired = acquire_collection_claim(
                initial_collection_state(
                    abandoned.source_id, abandoned.run_created_at, ago(40), policy
                ),
                abandoned,
                worker_id="f" * 64,
                now=ago(15) - timedelta(seconds=policy.lease_seconds),
                policy=policy,
            )
            assert isinstance(acquired, CollectionClaimAcquired)
            records = [
                pending(1, created=30, due=20),
                encode_collection_record(acquired.state, abandoned),
                pending(3, created=300, due=10),
                pending(4, created=60, due=10),
                pending(5, created=400, due=-30),
            ]
            async with engine.begin() as connection:
                await connection.execute(insert(ci_workflow_attempt_collections), records[::-1])

            order = []
            while (claim := await store(engine).claim_next(worker_id="1" * 64)) is not None:
                order.append(claim.source.attempt.workflow_run_id)
            assert order == [1, 2, 3, 4]
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_waiting_for_an_open_run_persists_without_spending_attempts(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        table = ci_workflow_attempt_collections
        try:
            now = await database_now(engine)
            provider = snapshot(subject(331), now)
            source = ProviderRunCollectionSource(provider.attempt, now, "2026-03-10", "a" * 64)
            evidence = replace(provider, subject_id=source.source_id)
            collection = store(engine)
            assert await collection.register_provider_source(source) == "registered"
            waiting: Literal["provider_not_terminal"] = "provider_not_terminal"
            stored = []
            previous: CollectionClaim | None = None
            for _ in range(3):
                claim = await collection.claim_next(worker_id="1" * 64)
                assert claim is not None
                if previous is not None:
                    assert await collection.defer_claim(previous, waiting) == "claim_lost"
                assert await collection.defer_claim(claim, waiting) == "applied"
                previous = claim
                async with admin.begin() as connection:
                    row = (await connection.execute(select(table))).mappings().one()
                    stored.append((row["attempt_count"], row["claim_generation"], row["revision"]))
                    await connection.execute(update(table).values(next_attempt_at=now))
            assert stored == [(1, 1, 2), (1, 1, 4), (1, 1, 6)]
            final = await collection.claim_next(worker_id="1" * 64)
            assert final is not None
            assert await collection.record_snapshot(final, evidence) == "captured"
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ("capture", "defer"))
def test_lease_that_ends_during_a_row_lock_wait_cannot_commit_its_transition(
    postgres_database_url: str, runtime_postgres_database_url: str, operation: HolderOperation
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(323)
            evidence = snapshot(target, now)
            collection = store(engine)
            await terminalize_reconciliation(engine, target, now)
            assert await collection.register_eligible(limit=1) == 1
            initial = await collection.claim_next(worker_id="1" * 64)
            assert initial is not None
            remaining = initial.lease_expires_at - await database_now(engine)
            claim = await _translate_claim(admin, initial, remaining - timedelta(seconds=3))
            waiter_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

            async def late_holder() -> str:
                async with PostgresCiEconomicsUnitOfWork(engine) as holder:
                    repository = holder.ci_economics_collection
                    pid = await repository._connection.scalar(select(func.pg_backend_pid()))
                    assert type(pid) is int
                    waiter_pid.set_result(pid)
                    return await _holder_transition(repository, claim, evidence, operation)

            async with (
                asyncio.timeout(20),
                asyncio.TaskGroup() as group,
                admin.connect() as blocker,
            ):
                row = select(ci_workflow_attempt_collections).where(
                    ci_workflow_attempt_collections.c.subject_id == claim.source.source_id
                )
                locked = (await blocker.execute(row.with_for_update())).mappings().one()
                pid = await blocker.scalar(select(func.pg_backend_pid()))
                assert type(pid) is int
                transition = group.create_task(late_holder())
                await wait_for_blocked_operation(
                    admin, pid, transition, waiter_pid=await waiter_pid
                )
                await wait_for_database_deadline(admin, claim.lease_expires_at)
                await blocker.rollback()
            assert transition.result() == "claim_lost"
            assert await _retained_rows(engine) == ((), ())
            async with engine.connect() as connection:
                assert (await connection.execute(row)).mappings().one() == locked
            successor = await collection.claim_next(worker_id="2" * 64)
            assert successor is not None and successor.generation == claim.generation + 1
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("first_owner", ("expired_holder", "reclaimer"))
@pytest.mark.parametrize("operation", ("capture", "defer", "reject"))
def test_expired_claim_is_fenced_in_both_database_lock_orders(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    first_owner: str,
    operation: HolderOperation,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            now = await database_now(engine)
            target = subject(322)
            evidence = snapshot(target, now)
            collection = store(engine)
            await terminalize_reconciliation(engine, target, now)
            assert await collection.register_eligible(limit=1) == 1
            initial = await collection.claim_next(worker_id="1" * 64)
            assert initial is not None
            expired = await _translate_claim_to_expired_epoch(admin_engine, initial)

            async with asyncio.timeout(20):
                if first_owner == "expired_holder":
                    async with PostgresCiEconomicsUnitOfWork(engine) as holder:
                        state, _ = await holder.ci_economics_collection._lock_claim_state(expired)
                        assert state.revision == expired.revision
                        assert await store(engine).claim_next(worker_id="2" * 64) is None
                        assert (
                            await _holder_transition(
                                holder.ci_economics_collection, expired, evidence, operation
                            )
                            == "claim_lost"
                        )
                    successor = await collection.claim_next(worker_id="2" * 64)
                else:
                    holder_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

                    async def stale_holder() -> str:
                        async with PostgresCiEconomicsUnitOfWork(engine) as holder:
                            pid = await holder.ci_economics_collection._connection.scalar(
                                select(func.pg_backend_pid())
                            )
                            assert type(pid) is int
                            holder_pid.set_result(pid)
                            return await _holder_transition(
                                holder.ci_economics_collection, expired, evidence, operation
                            )

                    async with (
                        asyncio.TaskGroup() as group,
                        PostgresCiEconomicsUnitOfWork(engine) as reclaimer,
                    ):
                        successor = await reclaimer.ci_economics_collection.claim_next(
                            worker_id="2" * 64
                        )
                        assert successor is not None
                        owner_pid = await reclaimer.ci_economics_collection._connection.scalar(
                            select(func.pg_backend_pid())
                        )
                        assert type(owner_pid) is int
                        old_transition = group.create_task(stale_holder())
                        await _wait_for_database_blocking(admin_engine, await holder_pid, owner_pid)
                        await reclaimer.commit()
                    assert old_transition.result() == "claim_lost"

            assert successor is not None
            assert successor.revision == expired.revision + 1
            assert successor.generation == expired.generation + 1
            assert successor.attempt_count == expired.attempt_count + 1
            assert successor.worker_id == "2" * 64
            assert successor.token != expired.token
            assert await _retained_rows(engine) == ((), ())
            assert await collection.record_snapshot(successor, evidence) == "captured"
            assert await collection.record_snapshot(expired, evidence) == "claim_lost"
            headers, jobs = await _retained_rows(engine)
            assert len(headers) == len(jobs) == 1
        finally:
            await admin_engine.dispose()
            await engine.dispose()

    asyncio.run(scenario())


async def _holder_transition(
    repository: _PostgresCiEconomicsCollectionRepository,
    claim: CollectionClaim,
    evidence: ProviderAttemptSnapshot,
    operation: HolderOperation,
) -> str:
    if operation == "capture":
        return await repository.record_snapshot(claim, evidence)
    if operation == "defer":
        return await repository.defer_claim(claim, "provider_unavailable")
    return await repository.reject_claim(claim)


async def _wait_for_database_blocking(
    engine: AsyncEngine, waiting_pid: int, owning_pid: int
) -> None:
    async with engine.connect() as connection:
        while True:
            blockers = await connection.scalar(select(func.pg_blocking_pids(waiting_pid)))
            assert blockers is not None
            if owning_pid in blockers:
                return
            await asyncio.sleep(0.01)


async def _translate_claim_to_expired_epoch(
    engine: AsyncEngine, claim: CollectionClaim
) -> CollectionClaim:
    expired = await _translate_claim(
        engine, claim, claim.lease_expires_at - claim.claimed_at + timedelta(seconds=30)
    )
    assert expired.lease_expires_at < await database_now(engine)
    return expired


async def _translate_claim(
    engine: AsyncEngine, claim: CollectionClaim, shift: timedelta
) -> CollectionClaim:
    groups = (
        (
            reconciliation_subjects,
            (
                "created_at",
                "deadline_at",
                "next_attempt_at",
                "lease_acquired_at",
                "lease_expires_at",
            ),
        ),
        (
            ci_workflow_attempt_collections,
            (
                "source_created_at",
                "deadline_at",
                "evidence_retain_until",
                "tombstone_retain_until",
                "next_attempt_at",
                "lease_acquired_at",
                "lease_expires_at",
                "completed_at",
                "expired_at",
                "created_at",
                "updated_at",
            ),
        ),
    )
    async with engine.begin() as connection:
        await connection.execute(text("SET LOCAL session_replication_role = replica"))
        for relation, columns in groups:
            result = await connection.execute(
                update(relation)
                .where(relation.c.subject_id == claim.source.source_id)
                .values({name: relation.c[name] - shift for name in columns})
            )
            assert result.rowcount == 1

    expired = replace(
        claim, claimed_at=claim.claimed_at - shift, lease_expires_at=claim.lease_expires_at - shift
    )
    async with engine.connect() as connection:
        assert await connection.scalar(text("SHOW session_replication_role")) == "origin"
        row = (
            (
                await connection.execute(
                    select(ci_workflow_attempt_collections).where(
                        ci_workflow_attempt_collections.c.subject_id == claim.source.source_id
                    )
                )
            )
            .mappings()
            .one()
        )
        source_created_at = await connection.scalar(
            select(reconciliation_subjects.c.created_at).where(
                reconciliation_subjects.c.subject_id == claim.source.source_id
            )
        )
    state = decode_collection_state(dict(row))
    assert state.status == "leased"
    assert state.source_created_at == source_created_at
    assert state.policy_hash == expired.policy_hash
    assert (state.revision, state.claim_generation, state.attempt_count) == (
        expired.revision,
        expired.generation,
        expired.attempt_count,
    )
    assert (state.lease_owner_id, state.lease_token) == (expired.worker_id, expired.token)
    assert (state.lease_acquired_at, state.lease_expires_at) == (
        expired.claimed_at,
        expired.lease_expires_at,
    )
    assert await database_now(engine) < state.deadline_at
    return expired


async def _retained_rows(
    engine: AsyncEngine,
) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
    async with engine.connect() as connection:
        headers = tuple(
            dict(row)
            for row in (await connection.execute(select(ci_workflow_attempt_snapshots)))
            .mappings()
            .all()
        )
        jobs = tuple(
            dict(row)
            for row in (await connection.execute(select(ci_workflow_attempt_snapshot_jobs)))
            .mappings()
            .all()
        )
    return headers, jobs


class _DecodedJobs:
    """Real provider decoding of one job; repository 900 uses unusual but decodable text."""

    def __init__(self, labels: list[str], name: str) -> None:
        self.labels, self.name = labels, name

    async def load_attempt_identity(
        self, attempt: AttemptIdentity, *, require_completed: bool = False
    ) -> tuple[ProviderJob, ...]:
        unusual = attempt.scope.repository_id == 900
        body = json.dumps(
            {
                "total_count": 1,
                "jobs": [
                    {
                        "id": attempt.workflow_run_id,
                        "run_id": attempt.workflow_run_id,
                        "head_sha": attempt.head_sha,
                        "status": "completed",
                        "conclusion": "success",
                        "name": self.name if unusual else "unit tests",
                        "started_at": None,
                        "completed_at": "2026-12-22T10:00:00Z",
                        "labels": self.labels if unusual else ["linux"],
                    }
                ],
            }
        ).encode()
        page = decode_job_page(
            body, expected_run_id=attempt.workflow_run_id, expected_head_sha=attempt.head_sha
        )
        assert page is not None
        return page.jobs


@pytest.mark.parametrize(
    ("labels", "name", "storable"),
    [
        ([f"{index:02}" + "\u00e9" * 126 for index in range(32)], "job", False),
        (["linux"], "a\0b", False),
        ([f"{index:02}" + "x" * 126 for index in range(32)], "job", True),
    ],
    ids=["oversize", "null-character", "ascii-bound"],
)
def test_unstorable_job_is_deferred_without_stopping_other_repositories(
    runtime_postgres_database_url: str, labels: list[str], name: str, storable: bool
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            collection = store(engine)
            for repository, run in ((900, 1), *((800, run) for run in range(2, 11))):
                source = ProviderRunCollectionSource(
                    AttemptIdentity(RepositoryScope(7, repository), run, 1, f"{run:040x}"),
                    now,
                    "2026-03-10",
                    f"{run:064x}",
                )
                assert await collection.register_provider_source(source) == "registered"
            service = CiEconomicsCollectionService(
                collection,
                GitHubCiEconomicsProvider(
                    cast(GitHubActionsReconciliationObserver, _DecodedJobs(labels, name))
                ),
                load_bundled_ci_economics_profile(),
                runtime_metrics=RuntimeMetrics(),
                worker_id="e" * 64,
            )
            outcomes = Counter((await service.run(asyncio.Event())).outcomes)
            assert outcomes == ({"captured": 10} if storable else {"captured": 9, "deferred": 1})
            table = ci_workflow_attempt_collections
            async with engine.connect() as connection:
                rows = (
                    await connection.execute(
                        select(
                            table.c.repository_id, table.c.status, table.c.last_failure_reason
                        ).order_by(table.c.workflow_run_id)
                    )
                ).all()
            assert [tuple(row) for row in rows] == [
                (900, "captured", None) if storable else (900, "deferred", "provider_malformed"),
                *[(800, "captured", None)] * 9,
            ]
        finally:
            await engine.dispose()

    asyncio.run(scenario())

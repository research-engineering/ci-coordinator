from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from production_cutover_support import production_cutover_fixture
from sqlalchemy import event, func, insert, select, update

from ci_coordinator.persistence import (
    PostgresShadowReconciliationUnitOfWork,
    production_cutover_drain,
)
from ci_coordinator.persistence.production_cutover_adapter import (
    TransactionalProductionCutoverStore,
)
from ci_coordinator.persistence.production_cutover_unit_of_work import (
    PostgresProductionCutoverUnitOfWork,
)
from ci_coordinator.persistence.production_registration_adapter import (
    TransactionalProductionRegistrationStore,
)
from ci_coordinator.persistence.reconciliation_state_codec import (
    decode_result_row,
    encode_result_row,
    encode_subject_row,
)
from ci_coordinator.persistence.schema import reconciliation_results, reconciliation_subjects
from ci_coordinator.persistence.shadow_reconciliation_state_profile import (
    ShadowReconciliationStateProfile,
    load_bundled_shadow_reconciliation_state_profile,
)
from ci_coordinator.production_admission.cutover_commands import (
    ProductionCutoverApplied,
    ProductionCutoverRejected,
)
from ci_coordinator.production_admission.ports import ProductionCutoverUnavailable
from ci_coordinator.reconciliation import (
    ReconciliationResult,
    ReconciliationSubject,
    ResultRecorded,
    initial_convergence_state,
)
from ci_coordinator.reconciliation.findings import ReconciliationState

from ._production_cutover_support import CutoverDatabase, cutover_database
from ._reconciliation_support import POLICY, claim, contract, database_time, register
from ._temporal_lock_support import wait_for_blocked_operation

pytestmark = pytest.mark.persistence


def _subject(db: CutoverDatabase, run_id: int = 901) -> ReconciliationSubject:
    scope = db.fixture.draft.scope
    return ReconciliationSubject.create(
        installation_id=scope.installation_id,
        repository_id=scope.repository_id,
        event_name="pull_request",
        ref="refs/pull/1/merge",
        base_sha="a" * 40,
        head_sha="b" * 40,
        workflow_run_id=run_id,
        run_attempt=1,
    )


async def _insert_finished(
    db: CutoverDatabase,
    run_ids: range,
    *,
    generation: int | None = None,
    authority_id: str | None = None,
) -> tuple[str, ...]:
    """Insert finished runs as an administrator and return their subject ids in check order."""
    profile = load_bundled_shadow_reconciliation_state_profile()
    state = initial_convergence_state(await database_time(db.admin), POLICY)
    subjects = sorted((_subject(db, run) for run in run_ids), key=lambda item: item.subject_id)
    origin = {
        "execution_origin": "legacy" if generation is None else "selected",
        "production_generation": generation,
        "production_authority_id": authority_id,
        "result_revision": 0,
    }
    async with db.admin.begin() as connection:
        await connection.execute(
            insert(reconciliation_subjects),
            [
                {**encode_subject_row(subject, contract(), state, profile), **origin}
                for subject in subjects
            ],
        )
        await connection.execute(
            insert(reconciliation_results),
            [
                encode_result_row(
                    subject, 0, ReconciliationResult(subject.subject_id, "success", ()), profile
                )
                for subject in subjects
            ],
        )
    return tuple(subject.subject_id for subject in subjects)


def _observe_decoding(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    decoded: list[str] = []

    def observe(
        row: dict[str, object],
        subject: ReconciliationSubject,
        profile: ShadowReconciliationStateProfile,
    ) -> tuple[int, ReconciliationResult]:
        decoded.append(subject.subject_id)
        return decode_result_row(row, subject, profile)

    monkeypatch.setattr(production_cutover_drain, "decode_result_row", observe)
    return decoded


def test_activation_cost_is_independent_of_closed_generations(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            fixtures = [db.fixture] + [
                production_cutover_fixture(
                    now=db.fixture.now, generation=generation, signing_key=db.fixture.signing_key
                )
                for generation in (2, 3)
            ]
            statements = 0

            def count(*_arguments: object) -> None:
                nonlocal statements
                statements += 1

            event.listen(db.runtime.sync_engine, "before_cursor_execute", count)
            revision, costs = 0, []
            for fixture in fixtures:
                latched = await db.begin(await db.stage(revision, fixture=fixture), fixture=fixture)
                if fixture is fixtures[2]:
                    await _insert_finished(
                        db,
                        range(1_000, 1_040),
                        generation=1,
                        authority_id=db.fixture.signed.grant.authority_id,
                    )
                command, drain, current = await db.activation_inputs(latched, fixture=fixture)
                before = statements
                applied = await db.store.activate(
                    command, grant=fixture.signed.grant, current=current, drain=drain
                )
                costs.append(statements - before)
                assert isinstance(applied, ProductionCutoverApplied), applied
                revision = applied.state.revision
            assert costs[2] == costs[1]

    asyncio.run(scenario())


def test_a_restarted_process_decodes_only_the_outgoing_runs_and_before_the_activation(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            fixtures = [db.fixture] + [
                production_cutover_fixture(
                    now=db.fixture.now, generation=generation, signing_key=db.fixture.signing_key
                )
                for generation in (2, 3)
            ]
            applied = await db.activate(await db.begin(await db.stage()))
            assert isinstance(applied, ProductionCutoverApplied)
            decoded = _observe_decoding(monkeypatch)
            statements = 0

            def count(*_arguments: object) -> None:
                nonlocal statements
                statements += 1

            event.listen(db.runtime.sync_engine, "before_cursor_execute", count)
            costs: list[int] = []
            finished = {1: range(10_000, 11_000), 2: range(20_000, 20_010)}
            for generation, runs in finished.items():
                outgoing = await _insert_finished(
                    db,
                    runs,
                    generation=generation,
                    authority_id=fixtures[generation - 1].signed.grant.authority_id,
                )
                successor = fixtures[generation]
                latched = await db.begin(
                    await db.stage(applied.state.revision, fixture=successor), fixture=successor
                )
                command, drain, current = await db.activation_inputs(latched, fixture=successor)
                # Each new store starts without a position, like a process after a restart.
                for _restart in range(2):
                    decoded.clear()
                    store = TransactionalProductionCutoverStore(
                        lambda: PostgresProductionCutoverUnitOfWork(db.runtime)
                    )
                    await store.check_drain(command)
                    assert decoded == list(outgoing)
                decoded.clear()
                before = statements
                result = await store.activate(
                    command, grant=successor.signed.grant, current=current, drain=drain
                )
                costs.append(statements - before)
                assert isinstance(result, ProductionCutoverApplied), result
                assert decoded == []
                applied = result
            assert costs[1] == costs[0]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("cohort", "blocker"),
    [
        ("outgoing-generation", None),
        ("outgoing-generation", "unfinished"),
        ("outgoing-generation", "leased"),
        ("outgoing-generation", "corrupt"),
        ("without-generation", "corrupt"),
    ],
)
def test_activation_inspects_every_run_that_its_predecessor_may_have_left(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    cohort: str,
    blocker: str | None,
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            first = await db.activate(await db.begin(await db.stage()))
            assert isinstance(first, ProductionCutoverApplied)
            selected = cohort == "outgoing-generation"
            subject_ids = await _insert_finished(
                db,
                range(1_000, 1_006),
                generation=1 if selected else None,
                authority_id=db.fixture.signed.grant.authority_id if selected else None,
            )
            subjects, results = reconciliation_subjects, reconciliation_results
            async with db.admin.begin() as connection:
                if blocker == "unfinished":
                    await connection.execute(
                        update(subjects)
                        .where(subjects.c.subject_id == subject_ids[-1])
                        .values(revision=1, result_revision=None)
                    )
                elif blocker == "leased":
                    await connection.execute(
                        update(subjects)
                        .where(subjects.c.subject_id == subject_ids[-1])
                        .values(
                            result_revision=None,
                            lease_token="2" * 64,
                            lease_acquired_at=subjects.c.created_at,
                            lease_expires_at=subjects.c.created_at + timedelta(seconds=1),
                        )
                    )
                elif blocker == "corrupt":
                    await connection.execute(
                        update(results)
                        .where(results.c.subject_id == subject_ids[-1])
                        .values(semantic_hash="0" * 64)
                    )
            successor = production_cutover_fixture(
                now=db.fixture.now, generation=2, signing_key=db.fixture.signing_key
            )
            latched = await db.begin(
                await db.stage(first.state.revision, fixture=successor), fixture=successor
            )
            if blocker is None:
                assert isinstance(
                    await db.activate(latched, fixture=successor), ProductionCutoverApplied
                )
                return
            if blocker == "corrupt":
                with pytest.raises(ProductionCutoverUnavailable):
                    await db.activate(latched, fixture=successor)
            else:
                assert await db.activate(latched, fixture=successor) == ProductionCutoverRejected(
                    "drain_incomplete"
                )
            assert await db.store.inspect(db.fixture.draft.scope) == latched

    asyncio.run(scenario())


def test_results_checked_before_activation_are_not_decoded_again(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            subject_ids = await _insert_finished(db, range(1_000, 1_010))
            subjects = reconciliation_subjects
            pending = subjects.c.subject_id == subject_ids[6]
            async with db.admin.begin() as connection:
                await connection.execute(
                    update(subjects).where(pending).values(revision=1, result_revision=None)
                )
            decoded = _observe_decoding(monkeypatch)
            staged = await db.stage()
            await db.store.check_drain(db.command("activate", staged.revision, "0" * 64))
            assert decoded == []

            latched = await db.begin(staged)
            command, drain, current = await db.activation_inputs(latched)
            await db.store.check_drain(replace(command, expected_revision=1))
            assert decoded == []
            await db.store.check_drain(command)
            assert decoded == list(subject_ids[:6])
            async with db.admin.begin() as connection:
                await connection.execute(
                    update(subjects).where(pending).values(revision=0, result_revision=0)
                )
            await db.store.check_drain(command)
            assert decoded == list(subject_ids)
            applied = await db.store.activate(
                command, grant=db.fixture.signed.grant, current=current, drain=drain
            )
            assert isinstance(applied, ProductionCutoverApplied)
            assert decoded == list(subject_ids)

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["registered", "leased", "new-revision"])
def test_a_checked_run_cannot_hide_a_later_change_of_its_cohort(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    change: str,
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            runs = sorted(range(1_000, 1_010), key=lambda run: _subject(db, run).subject_id)
            changed = _subject(db, runs[0])
            for run in runs[1:] if change == "registered" else runs:
                await _insert_finished(db, range(run, run + 1))
            latched = await db.begin(await db.stage())
            command, drain, current = await db.activation_inputs(latched)
            await db.store.check_drain(command)

            subjects = reconciliation_subjects
            finish = reconciliation_subjects.c.subject_id == changed.subject_id
            if change == "registered":
                await register(db.runtime, changed)
            async with db.admin.begin() as connection:
                if change == "leased":
                    await connection.execute(
                        update(subjects)
                        .where(finish)
                        .values(
                            result_revision=None,
                            lease_token="2" * 64,
                            lease_acquired_at=subjects.c.created_at,
                            lease_expires_at=subjects.c.created_at + timedelta(seconds=1),
                        )
                    )
                elif change == "new-revision":
                    await connection.execute(
                        update(subjects).where(finish).values(revision=1, result_revision=None)
                    )
            assert await db.store.activate(
                command, grant=db.fixture.signed.grant, current=current, drain=drain
            ) == ProductionCutoverRejected("drain_incomplete")
            assert await db.store.inspect(db.fixture.draft.scope) == latched

    asyncio.run(scenario())


@pytest.mark.parametrize("terminal", ("success", "failure", "conflict"))
def test_legacy_registration_blocks_until_exact_terminal_result_releases_lease(
    postgres_database_url: str, runtime_postgres_database_url: str, terminal: ReconciliationState
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            subject = _subject(db)
            await register(db.runtime, subject)
            latched = await db.begin(await db.stage())
            assert await db.activate(latched) == ProductionCutoverRejected("drain_incomplete")
            acquired = await claim(db.runtime, "1" * 64)
            assert acquired is not None and acquired.subject == subject
            assert await db.activate(latched) == ProductionCutoverRejected("drain_incomplete")
            async with PostgresShadowReconciliationUnitOfWork(db.runtime) as transaction:
                result = await transaction.reconciliation.record_result(
                    acquired,
                    acquired.revision,
                    ReconciliationResult(subject.subject_id, terminal, ()),
                )
                assert isinstance(result, ResultRecorded)
                await transaction.commit()
            assert isinstance(await db.activate(latched), ProductionCutoverApplied)

    asyncio.run(scenario())


def test_explicit_full_ci_provenance_is_required_to_exclude_an_unfinished_registration(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            store = TransactionalProductionRegistrationStore(
                lambda: PostgresProductionCutoverUnitOfWork(db.runtime), POLICY
            )
            assert await store.register_full_ci(_subject(db), contract())
            async with db.admin.connect() as connection:
                row = (await connection.execute(select(reconciliation_subjects))).mappings().one()
                assert row["execution_origin"] == "full_ci"
                assert row["production_generation"] is None
                assert row["production_authority_id"] is None
            latched = await db.begin(await db.stage())
            assert isinstance(await db.activate(latched), ProductionCutoverApplied)

    asyncio.run(scenario())


@pytest.mark.parametrize("blocker", ["old-terminal-revision", "retained-lease"])
def test_a_terminal_result_cannot_hide_a_new_revision_or_a_retained_lease(
    postgres_database_url: str, runtime_postgres_database_url: str, blocker: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            subject = _subject(db)
            await register(db.runtime, subject)
            acquired = await claim(db.runtime, "1" * 64)
            assert acquired is not None and acquired.subject == subject
            async with PostgresShadowReconciliationUnitOfWork(db.runtime) as transaction:
                assert isinstance(
                    await transaction.reconciliation.record_result(
                        acquired,
                        acquired.revision,
                        ReconciliationResult(subject.subject_id, "success", ()),
                    ),
                    ResultRecorded,
                )
                await transaction.commit()
            latched = await db.begin(await db.stage())
            now = await database_time(db.runtime)
            change = update(reconciliation_subjects).where(
                reconciliation_subjects.c.subject_id == subject.subject_id
            )
            if blocker == "old-terminal-revision":
                change = change.values(
                    revision=reconciliation_subjects.c.revision + 1, result_revision=None
                )
            else:
                change = change.values(
                    result_revision=None,
                    lease_token="2" * 64,
                    lease_acquired_at=now,
                    lease_expires_at=now + timedelta(seconds=1),
                )
            async with db.admin.begin() as connection:
                await connection.execute(change)
            assert await db.activate(latched) == ProductionCutoverRejected("drain_incomplete")
            assert await db.store.inspect(db.fixture.draft.scope) == latched

    asyncio.run(scenario())


def test_drain_scans_beyond_its_first_page_without_discarding_pending_work(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            subjects = sorted(
                (_subject(db, run) for run in range(901, 906)), key=lambda item: item.subject_id
            )
            for subject in subjects[:-1]:
                await register(db.runtime, subject)
                acquired = await claim(db.runtime, "1" * 64)
                assert acquired is not None and acquired.subject == subject
                async with PostgresShadowReconciliationUnitOfWork(db.runtime) as transaction:
                    assert isinstance(
                        await transaction.reconciliation.record_result(
                            acquired,
                            acquired.revision,
                            ReconciliationResult(subject.subject_id, "success", ()),
                        ),
                        ResultRecorded,
                    )
                    await transaction.commit()
            await register(db.runtime, subjects[-1])
            latched = await db.begin(await db.stage())
            assert await db.activate(latched) == ProductionCutoverRejected("drain_incomplete")
            assert await db.store.inspect(db.fixture.draft.scope) == latched

    asyncio.run(scenario())


def test_a_locked_reconciliation_row_is_not_skipped_and_cancellation_preserves_latch(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            subject = _subject(db)
            await register(db.runtime, subject)
            latched = await db.begin(await db.stage())
            command, drain, current = await db.activation_inputs(latched)
            async with db.admin.begin() as blocker:
                await blocker.execute(
                    select(reconciliation_subjects)
                    .where(reconciliation_subjects.c.subject_id == subject.subject_id)
                    .with_for_update()
                )
                holder = await blocker.scalar(select(func.pg_backend_pid()))
                assert type(holder) is int
                task = asyncio.create_task(
                    db.store.activate(
                        command, grant=db.fixture.signed.grant, current=current, drain=drain
                    )
                )
                try:
                    await wait_for_blocked_operation(db.admin, holder, task)
                    assert not task.done()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        async with asyncio.timeout(3):
                            await task
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            assert await db.store.inspect(db.fixture.draft.scope) == latched
            assert await db.store.resolve(command) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("mutation", ("revision", "current_expiry", "drain_before_latch"))
def test_current_and_remote_drain_coordinates_are_independent_activation_requirements(
    postgres_database_url: str, runtime_postgres_database_url: str, mutation: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            latched = await db.begin(await db.stage())
            command, drain, current = await db.activation_inputs(latched)
            if mutation == "revision":
                command = replace(command, expected_revision=latched.revision + 1)
                expected = ProductionCutoverRejected("revision_changed")
            elif mutation == "current_expiry":
                current = db.fixture.activation(
                    latched, at=current.database_started_at - timedelta(seconds=30)
                )
                expected = ProductionCutoverRejected("current_evidence_invalid")
            else:
                from hashlib import sha256

                from production_admission_support import PRODUCTION_KEY_ID

                from ci_coordinator.production_admission.cutover_drain import admit_production_drain

                content = db.fixture.drain_bytes(latched, at=db.fixture.now - timedelta(seconds=1))
                signed = admit_production_drain(
                    content,
                    public_key_pem=db.fixture.signed.public_key_pem,
                    expected_key_id=PRODUCTION_KEY_ID,
                )
                assert signed is not None
                drain = signed
                command = replace(command, input_digest=sha256(content).hexdigest())
                expected = ProductionCutoverRejected("drain_incomplete")
            result = await db.store.activate(
                command, grant=db.fixture.signed.grant, current=current, drain=drain
            )
            assert result == expected
            assert await db.store.inspect(db.fixture.draft.scope) == latched
            assert await db.store.resolve(command) is None

    asyncio.run(scenario())

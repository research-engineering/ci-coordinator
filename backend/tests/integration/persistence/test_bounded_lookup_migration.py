from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from functools import partial

import pytest
from alembic import command
from ci_economics.archive_factories import archived_job, archived_statistics
from sqlalchemy import create_engine, insert, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.operator_controls import ActiveOverride, OverrideAuditEvent, OverrideCommand
from ci_coordinator.operator_controls.resolution import (
    OverrideResolution,
    resolve_active_overrides,
)
from ci_coordinator.operator_controls.use_cases import OverrideApplied
from ci_coordinator.persistence import (
    PostgresShadowReconciliationUnitOfWork,
    migration_result_attestation,
)
from ci_coordinator.persistence._schema_ci_history_archive import ci_history_jobs
from ci_coordinator.persistence.ci_history_codec import encode_archive_statistics
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.errors import DatabaseCapabilityUnavailable
from ci_coordinator.persistence.operator_override_repository import (
    DurableOperatorOverrideStore,
    PostgresOperatorOverrideUnitOfWork,
)
from ci_coordinator.persistence.production_cutover_schema_attestation import (
    shadow_reconciliation_v2_schema_matches_contract_sync,
    shadow_reconciliation_v3_schema_matches_contract_sync,
)
from ci_coordinator.persistence.reconciliation_state_codec import (
    encode_result_row,
    encode_subject_row,
)
from ci_coordinator.persistence.schema import (
    compatibility_capabilities,
    reconciliation_results,
    reconciliation_subjects,
)
from ci_coordinator.persistence.schema_capabilities import (
    AUDIT_LEDGER,
    AUDIT_LEDGER_V2,
    CI_HISTORY_ARCHIVE,
    CI_HISTORY_ARCHIVE_V2,
    DATABASE_COMPATIBILITY_PROTOCOL,
    PRODUCTION_GENERATION_CUTOVER,
    PROPOSAL_REVIEW_REGISTRATION_V2,
    PROPOSAL_REVIEW_REGISTRATION_V3,
    SHADOW_RECONCILIATION_STATE_V2,
    SHADOW_RECONCILIATION_STATE_V3,
    CapabilityDefinition,
)
from ci_coordinator.persistence.shadow_reconciliation_state_profile import (
    load_bundled_shadow_reconciliation_state_profile,
)
from ci_coordinator.reconciliation import (
    ReconciliationResult,
    ReconciliationSubject,
    initial_convergence_state,
)

from ._reconciliation_support import POLICY, claim, contract, database_time
from .conftest import RUNTIME_PASSWORD, RUNTIME_ROLE, _provision_runtime_principal, alembic_config

pytestmark = pytest.mark.persistence

_PREDECESSOR = "20260926_0017"
_RETIRED = "20261225_0018"
_SUCCESSOR = "20261225_0019"
_PRIOR_COLUMNS = tuple(
    column for column in reconciliation_subjects.c if column.name != "result_revision"
)


class _PredecessorUnitOfWork(PostgresShadowReconciliationUnitOfWork):
    def __init__(self, engine: AsyncEngine) -> None:
        super().__init__(engine)
        self._required_capabilities = tuple(
            sorted(
                definition.declaration()
                for definition in (
                    DATABASE_COMPATIBILITY_PROTOCOL,
                    AUDIT_LEDGER,
                    SHADOW_RECONCILIATION_STATE_V2,
                    PRODUCTION_GENERATION_CUTOVER,
                )
            )
        )


class _PredecessorOverrideUnitOfWork(PostgresOperatorOverrideUnitOfWork):
    def __init__(self, engine: AsyncEngine) -> None:
        super().__init__(engine)
        self._required_capabilities = tuple(
            sorted((AUDIT_LEDGER.declaration(), DATABASE_COMPATIBILITY_PROTOCOL.declaration()))
        )


def test_a_predecessor_never_reads_an_omission_disable_as_released(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    del postgres_database_url  # Migrates the database and provisions the runtime role.
    scope = RepositoryScope(101, 202)

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        now = await database_time(engine)
        disable = ActiveOverride.create(
            OverrideCommand("disable_omission", scope, None, "disable", "operator", "stop", None),
            now,
        )
        current, predecessor = (
            DurableOperatorOverrideStore(partial(unit_of_work, engine))
            for unit_of_work in (PostgresOperatorOverrideUnitOfWork, _PredecessorOverrideUnitOfWork)
        )
        try:
            applied = await current.apply(disable, OverrideAuditEvent.applied(disable))
            assert applied == OverrideApplied(disable)
            seen = [
                await resolve_active_overrides(store, scope=scope, subject_id=None, now=now)
                for store in (current, predecessor)
            ]
        finally:
            await engine.dispose()
        assert seen == [
            OverrideResolution(lookup_available=True, disable_dynamic_override=disable),
            OverrideResolution(lookup_available=False),
        ]
        assert [item.dynamic_ci_disabled for item in seen] == [True, True]

    asyncio.run(scenario())


def test_only_archived_jobs_cancelled_before_a_runner_are_marked(
    unmigrated_database_url: str,
) -> None:
    config = alembic_config(unmigrated_database_url)
    command.upgrade(config, _PREDECESSOR)
    unassigned = {"runner_id": None, "runner_group_id": None}
    jobs = (
        archived_job(1).model_copy(update={"conclusion": "cancelled", **unassigned}),
        archived_job(2).model_copy(update={"conclusion": "cancelled"}),
        archived_job(3).model_copy(update={"conclusion": "failure", **unassigned}),
        # The archive admits a label that jsonb cannot represent, and any text in a name.
        archived_job(4).model_copy(
            update={"conclusion": "cancelled", "labels": ("linux\x00",), **unassigned}
        ),
        archived_job(5).model_copy(update={"conclusion": "cancelled", "name": '"runnerId":null'}),
    )
    encoded = encode_archive_statistics(
        archived_statistics(jobs=jobs, provider_total=len(jobs)), generation=1
    ).jobs
    prior = tuple(
        {name: value for name, value in row.items() if name != "cancelled_before_runner"}
        for row in encoded
    )
    engine = create_engine(unmigrated_database_url)
    try:
        with engine.begin() as connection:
            # The parent attempt is irrelevant here, so its foreign key is not enforced.
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            connection.execute(insert(ci_history_jobs), prior)
        command.upgrade(config, _SUCCESSOR)
        with engine.connect() as connection:
            rows = (
                connection.execute(
                    select(ci_history_jobs).order_by(ci_history_jobs.c.provider_job_id)
                )
                .mappings()
                .all()
            )
        assert tuple(dict(row) for row in rows) == encoded
        assert [row["cancelled_before_runner"] for row in rows] == [
            True,
            False,
            False,
            True,
            False,
        ]
    finally:
        engine.dispose()


def test_retained_subjects_get_their_result_mark_and_lose_only_leftover_leases(
    unmigrated_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = alembic_config(unmigrated_database_url)
    command.upgrade(config, _PREDECESSOR)
    engine = create_engine(unmigrated_database_url)
    finished, abandoned, leased, superseded = (_subject(run) for run in range(901, 905))
    try:
        with engine.begin() as connection:
            now = connection.scalar(text("SELECT clock_timestamp()"))
            assert type(now) is datetime
            _seed(connection, finished, now - timedelta(seconds=30), result=True)
            _seed(connection, abandoned, now - timedelta(seconds=30), result=True, lease=True)
            _seed(connection, leased, now - timedelta(seconds=5), lease=True)
            _seed(connection, superseded, now - timedelta(seconds=30), result=True, revision=1)
        with engine.connect() as connection:
            before = _subjects(connection)
            results = connection.execute(select(reconciliation_results)).all()

        def reject(_connection: Connection) -> bool:
            raise RuntimeError("injected result mark rejection")

        with monkeypatch.context() as patch:
            patch.setitem(
                migration_result_attestation._CAPABILITY_ATTESTORS,
                SHADOW_RECONCILIATION_STATE_V3.capability_id,
                reject,
            )
            with pytest.raises(RuntimeError, match="injected result mark rejection"):
                command.upgrade(config, _SUCCESSOR)
        with engine.connect() as connection:
            assert _head(connection) == _PREDECESSOR
            assert _subjects(connection) == before
            assert shadow_reconciliation_v2_schema_matches_contract_sync(connection)

        command.upgrade(config, _SUCCESSOR)
        command.upgrade(config, _SUCCESSOR)
        with engine.connect() as connection:
            assert _head(connection) == _SUCCESSOR
            assert not shadow_reconciliation_v2_schema_matches_contract_sync(connection)
            assert shadow_reconciliation_v3_schema_matches_contract_sync(connection)
            marks = dict(
                connection.execute(
                    select(
                        reconciliation_subjects.c.subject_id,
                        reconciliation_subjects.c.result_revision,
                    )
                )
                .tuples()
                .all()
            )
            assert marks == {
                finished.subject_id: 0,
                abandoned.subject_id: 0,
                leased.subject_id: None,
                superseded.subject_id: None,
            }
            released = dict.fromkeys(("lease_token", "lease_acquired_at", "lease_expires_at"))
            assert _subjects(connection) == {
                **before,
                abandoned.subject_id: {**before[abandoned.subject_id], **released},
            }
            assert connection.execute(select(reconciliation_results)).all() == results
            _require_exact_transition(connection)
        with pytest.raises(RuntimeError, match="forward repair or admitted restore"):
            command.downgrade(config, _RETIRED)

        _provision_runtime_principal(unmigrated_database_url)
        asyncio.run(_claim_only_the_unfinished_subject(unmigrated_database_url, superseded))
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "damage",
    [
        "DROP INDEX ci_coordinator.ix_audit_events_scope_sequence",
        "DROP INDEX ci_coordinator.ix_reconciliation_subjects_scope_created",
        "ALTER TABLE ci_coordinator.workflow_proposal_reviews "
        "DROP CONSTRAINT ck_workflow_proposal_reviews_manifest_id",
        "DROP INDEX ci_coordinator.ix_ci_history_jobs_name",
    ],
    ids=["audit-ledger", "subjects", "proposal-reviews", "actions-history"],
)
def test_a_damaged_predecessor_catalog_stops_the_migration(
    unmigrated_database_url: str, damage: str
) -> None:
    config = alembic_config(unmigrated_database_url)
    command.upgrade(config, _RETIRED)
    engine = create_engine(unmigrated_database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text(damage))
        with pytest.raises(RuntimeError, match="predecessor catalog does not match"):
            command.upgrade(config, _SUCCESSOR)
        with engine.connect() as connection:
            assert _head(connection) == _RETIRED
    finally:
        engine.dispose()


def _require_exact_transition(connection: Connection) -> None:
    def declared(revision: str) -> set[tuple[str, str]]:
        return set(
            connection.execute(
                select(
                    compatibility_capabilities.c.capability_id,
                    compatibility_capabilities.c.descriptor_hash,
                ).where(compatibility_capabilities.c.revision_id == revision)
            ).tuples()
        )

    def pairs(*definitions: CapabilityDefinition) -> set[tuple[str, str]]:
        return {
            (item.capability_id, item.descriptor_hash)
            for item in (definition.declaration() for definition in definitions)
        }

    retired = pairs(
        AUDIT_LEDGER,
        CI_HISTORY_ARCHIVE,
        PROPOSAL_REVIEW_REGISTRATION_V2,
        SHADOW_RECONCILIATION_STATE_V2,
    )
    added = pairs(
        AUDIT_LEDGER_V2,
        CI_HISTORY_ARCHIVE_V2,
        PROPOSAL_REVIEW_REGISTRATION_V3,
        SHADOW_RECONCILIATION_STATE_V3,
    )
    assert declared(_PREDECESSOR) - declared(_RETIRED) == retired
    assert declared(_RETIRED) < declared(_PREDECESSOR)
    assert declared(_SUCCESSOR) - declared(_RETIRED) == added
    assert declared(_RETIRED) < declared(_SUCCESSOR)


async def _claim_only_the_unfinished_subject(url: str, expected: ReconciliationSubject) -> None:
    engine = create_postgres_engine(
        make_url(url)
        .set(username=RUNTIME_ROLE, password=RUNTIME_PASSWORD)
        .render_as_string(hide_password=False)
    )
    try:
        with pytest.raises(DatabaseCapabilityUnavailable):
            async with _PredecessorUnitOfWork(engine):
                pytest.fail("a predecessor binary reached the changed subject table")
        acquired = await claim(engine, "1" * 64)
        assert acquired is not None and acquired.subject == expected
        assert await claim(engine, "2" * 64) is None
    finally:
        await engine.dispose()


def _subject(run_id: int) -> ReconciliationSubject:
    return ReconciliationSubject.create(
        installation_id=101,
        repository_id=202,
        event_name="push",
        ref="refs/heads/main",
        base_sha="a" * 40,
        head_sha="b" * 40,
        workflow_run_id=run_id,
        run_attempt=1,
    )


def _seed(
    connection: Connection,
    subject: ReconciliationSubject,
    created_at: datetime,
    *,
    result: bool = False,
    lease: bool = False,
    revision: int = 0,
) -> None:
    profile = load_bundled_shadow_reconciliation_state_profile()
    row = encode_subject_row(
        subject, contract(), initial_convergence_state(created_at, POLICY), profile
    )
    row["revision"] = revision
    if lease:
        row |= {
            "attempt_count": 1,
            "claim_generation": 1,
            "lease_token": "c" * 64,
            "lease_acquired_at": created_at,
            "lease_expires_at": created_at + timedelta(minutes=10),
        }
    connection.execute(insert(reconciliation_subjects).values(row))
    if result:
        outcome = ReconciliationResult(subject.subject_id, "success", ())
        connection.execute(
            insert(reconciliation_results).values(encode_result_row(subject, 0, outcome, profile))
        )


def _subjects(connection: Connection) -> dict[str, dict[str, object]]:
    rows = connection.execute(select(*_PRIOR_COLUMNS)).mappings()
    return {row["subject_id"]: dict(row) for row in rows}


def _head(connection: Connection) -> object:
    return connection.scalar(text("SELECT version_num FROM public.alembic_version"))

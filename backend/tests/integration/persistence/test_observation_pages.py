import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.persistence._ci_economics_support import (
    database_now,
    provider_source,
    store,
)
from tests.integration.persistence._observation_support import (
    observation_scan,
    observation_store,
    observed_page,
    seed_configuration,
)

from ci_coordinator.ci_economics import (
    CollectionTerminalized,
    acquire_collection_claim,
    expire_collection_state,
    initial_collection_state,
    load_bundled_ci_economics_profile,
)
from ci_coordinator.ci_economics.discovery import ProviderObservationPage, ProviderRunDiscoveryPage
from ci_coordinator.ci_economics.observation import ObservationConfiguration
from ci_coordinator.ci_economics.observation_commands import (
    ConfigureObservation,
    ObservationCommitted,
)
from ci_coordinator.ci_economics.observation_gaps import ObservationGap, ObservationGapReason
from ci_coordinator.ci_economics.observation_scan import ObservationClaim
from ci_coordinator.ci_economics.ports import CiEconomicsStoreUnavailable
from ci_coordinator.ci_economics.sources import MAX_PROVIDER_SOURCES_PER_REPOSITORY
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.persistence.ci_economics_collection_codec import encode_collection_record
from ci_coordinator.persistence.ci_observation_adapters import TransactionalObservationStore
from ci_coordinator.persistence.ci_observation_codec import decode_scan, encode_scan
from ci_coordinator.persistence.ci_observation_unit_of_work import PostgresObservationUnitOfWork
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.schema import ci_observation_scans, ci_observation_subscriptions
from ci_coordinator.persistence.schema import ci_workflow_attempt_collections as collections

pytestmark = pytest.mark.persistence
_SCOPE = RepositoryScope(101, 202)


def _command() -> ConfigureObservation:
    return ConfigureObservation(
        _SCOPE, 0, ObservationConfiguration(True, (10,), 1), "enable", "operator-1"
    )


def _page(claim: ObservationClaim) -> ProviderObservationPage:
    return ProviderObservationPage(
        ProviderRunDiscoveryPage(
            _SCOPE,
            claim.cursor.window,
            claim.cursor.page_number,
            2,
            tuple(provider_source(run, claim.cursor.window.created_from) for run in (11, 22)),
            "exhausted",
        ),
        (10, 99),
    )


@pytest.mark.parametrize("pause_first", [False, True])
def test_page_registration_respects_committed_selector_revision_and_pause(
    runtime_postgres_database_url: str, pause_first: bool
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        adapter = TransactionalObservationStore(lambda: PostgresObservationUnitOfWork(engine))
        try:
            command = _command()
            configured = await adapter.configure_observation(command)
            assert isinstance(configured, ObservationCommitted)
            claimed = await adapter.claim_observation(worker_id="a" * 64)
            assert claimed is not None and claimed.claim.lane == "recent"
            page = _page(claimed.claim)
            if pause_first:
                paused = await adapter.configure_observation(
                    replace(
                        command,
                        expected_revision=1,
                        operation_id="pause",
                        configuration=replace(command.configuration, enabled=False),
                    )
                )
                assert isinstance(paused, ObservationCommitted)
            outcome = await adapter.record_observation_page(claimed.claim, page)
            assert outcome == ("claim_lost" if pause_first else "applied")
            assert await adapter.record_observation_page(claimed.claim, page) == "claim_lost"
            status = await adapter.observation_status(_SCOPE)
            recent = next(scan for scan in status.scans if scan.state.lane == "recent")
            assert recent.sources_registered == recent.pages_seen == int(not pause_first)
            assert recent.last_completed_through == (
                None if pause_first else claimed.claim.cursor.interval.created_through
            )
            async with engine.connect() as connection:
                subjects = tuple(await connection.scalars(select(collections.c.subject_id)))
                assert subjects == (() if pause_first else (page.page.sources[0].source_id,))
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_registration_failure_preserves_claim_cursor_and_allows_one_atomic_retry(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        adapter = TransactionalObservationStore(lambda: PostgresObservationUnitOfWork(engine))
        injected = False

        def reject_source(
            _connection: object, _cursor: object, statement: str, *_args: object
        ) -> None:
            nonlocal injected
            if statement.startswith("INSERT INTO ci_coordinator.ci_workflow_attempt_collections "):
                injected = True
                raise SQLAlchemyError("injected source-page failure")

        try:
            assert isinstance(await adapter.configure_observation(_command()), ObservationCommitted)
            claimed = await adapter.claim_observation(worker_id="a" * 64)
            assert claimed is not None
            page = _page(claimed.claim)
            event.listen(engine.sync_engine, "after_cursor_execute", reject_source)
            try:
                with pytest.raises(CiEconomicsStoreUnavailable):
                    await adapter.record_observation_page(claimed.claim, page)
            finally:
                event.remove(engine.sync_engine, "after_cursor_execute", reject_source)
            assert injected
            status = await adapter.observation_status(_SCOPE)
            prior = next(scan for scan in status.scans if scan.state.lane == claimed.claim.lane)
            assert prior.state.revision == claimed.claim.expected_revision
            assert prior.state.cursor == claimed.claim.cursor
            assert prior.state.lease == claimed.claim.lease
            assert prior.pages_seen == prior.sources_registered == 0
            async with engine.connect() as connection:
                assert await connection.scalar(select(func.count()).select_from(collections)) == 0
            assert await adapter.record_observation_page(claimed.claim, page) == "applied"
            assert await adapter.record_observation_page(claimed.claim, page) == "claim_lost"
            status = await adapter.observation_status(_SCOPE)
            applied = next(scan for scan in status.scans if scan.state.lane == claimed.claim.lane)
            assert applied.pages_seen == applied.sources_registered == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_saturated_page_splits_its_window_without_registering_sources(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        adapter = observation_store(engine)
        try:
            claim = await _claim_backfill(admin, adapter, age=timedelta(0), backfill_days=1)
            window = claim.cursor.window
            sources = tuple(provider_source(run, window.created_from) for run in range(1, 101))
            page = observed_page(claim, 1_001, sources, "next_page")
            assert await adapter.record_observation_page(claim, page) == "applied"
            scan = await observation_scan(adapter, "backfill")
            assert scan.state.cursor == claim.cursor.split()
            assert scan.pages_seen == 1 and scan.sources_registered == 0
            assert scan.last_completed_through is None
            assert (await adapter.observation_status(_SCOPE)).occupied_source_slots == 0
            assert (await adapter.observation_gaps(_SCOPE, after_cursor=None, limit=50)).gaps == ()
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "reason", ["outside_source_window", "source_conflict", "provider_truncated"]
)
def test_unobserved_page_evidence_is_stored_as_one_exact_gap(
    runtime_postgres_database_url: str, postgres_database_url: str, reason: ObservationGapReason
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        adapter = observation_store(engine)
        try:
            claim = await _claim_backfill(
                admin, adapter, age=timedelta(hours=6), backfill_days=0, conflicting_run=11
            )
            window = claim.cursor.window
            accepted = provider_source(22, window.created_through)
            match reason:
                case "outside_source_window":
                    page = observed_page(
                        claim, 2, (provider_source(33, window.created_from), accepted), "exhausted"
                    )
                case "source_conflict":
                    contradictory = provider_source(11, window.created_through)
                    page = observed_page(claim, 2, (contradictory, accepted), "exhausted")
                case _:
                    page = observed_page(claim, 2, (accepted,), "truncated")
            assert await adapter.record_observation_page(claim, page) == "applied"
            status = await adapter.observation_status(_SCOPE)
            assert status.snapshot is not None
            assert (await adapter.observation_gaps(_SCOPE, after_cursor=None, limit=50)).gaps == (
                ObservationGap(
                    _SCOPE,
                    1,
                    status.snapshot.configuration.selector_digest,
                    "backfill",
                    claim.cursor.cycle_started_at,
                    window.created_from,
                    window.created_through,
                    reason,
                ),
            )
            scan = await observation_scan(adapter, "backfill")
            assert scan.state.cursor == claim.cursor.advance_window()
            assert scan.pages_seen == scan.sources_registered == 1
            assert status.occupied_source_slots == 2
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


def test_completed_scan_retains_the_end_of_its_whole_interval(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        adapter = observation_store(engine)
        try:
            claim = await _claim_backfill(admin, adapter, age=timedelta(0), backfill_days=1)
            interval = claim.cursor.interval
            assert interval.created_through - interval.created_from == timedelta(days=1)
            for window_number in range(1, 5):
                assert claim.cursor.interval == interval
                page = observed_page(claim, 0, (), "exhausted")
                assert await adapter.record_observation_page(claim, page) == "applied"
                scan = await observation_scan(adapter, "backfill")
                assert scan.pages_seen == window_number
                if window_number < 4:
                    assert scan.last_completed_through is None
                    following = await adapter.claim_observation(worker_id="a" * 64)
                    assert following is not None and following.claim.lane == "backfill"
                    claim = following.claim
            assert scan.state.cursor is None and scan.last_page_at is not None
            assert scan.last_completed_through == interval.created_through
            assert scan.state.next_attempt_at == scan.last_page_at + timedelta(hours=6)
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


def test_page_crossing_source_capacity_waits_and_completes_after_a_slot_is_released(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        adapter = observation_store(engine)
        limit = MAX_PROVIDER_SOURCES_PER_REPOSITORY
        try:
            policy = load_bundled_ci_economics_profile().collection_policy
            now = await database_now(admin)
            retired_at = now - timedelta(days=100)
            retired = provider_source(1, retired_at)
            ended = acquire_collection_claim(
                initial_collection_state(retired.source_id, retired_at, retired_at, policy),
                retired,
                worker_id="a" * 64,
                now=retired_at + timedelta(days=8),
                policy=policy,
            )
            assert isinstance(ended, CollectionTerminalized)
            tombstone = expire_collection_state(ended.state, now - timedelta(days=9))
            assert tombstone is not None
            records = [encode_collection_record(tombstone, retired)]
            for run in range(2, limit):
                source = provider_source(run, now)
                state = initial_collection_state(source.source_id, now, now, policy)
                records.append(encode_collection_record(state, source))
            async with admin.begin() as connection:
                await seed_configuration(connection, _SCOPE, now)
                await connection.execute(insert(collections), records)
            claimed = await adapter.claim_observation(worker_id="a" * 64)
            assert claimed is not None and claimed.claim.lane == "recent"
            claim = claimed.claim
            sources = tuple(
                provider_source(run, claim.cursor.window.created_from)
                for run in (limit + 1, limit + 2)
            )
            page = observed_page(claim, 2, sources, "exhausted")
            assert await adapter.record_observation_page(claim, page) == "capacity_reached"
            blocked = await observation_scan(adapter, "recent")
            assert blocked.state.cursor == claim.cursor and blocked.state.lease is None
            assert blocked.last_completed_through is None
            assert blocked.last_outcome == "capacity_reached"
            assert blocked.pages_seen == blocked.sources_registered == 1
            assert blocked.last_page_at is not None
            retry_delay = blocked.state.next_attempt_at - blocked.last_page_at
            assert timedelta(seconds=60) <= retry_delay <= timedelta(seconds=120)
            assert (await adapter.observation_status(_SCOPE)).occupied_source_slots == limit
            other = await adapter.claim_observation(worker_id="a" * 64)
            assert other is not None and other.claim.lane == "backfill"
            assert await adapter.claim_observation(worker_id="a" * 64) is None

            assert await store(engine).purge_tombstones(limit=1) == 1
            await _make_recent_due(admin, await database_now(admin))
            retried = await adapter.claim_observation(worker_id="a" * 64)
            assert retried is not None and retried.claim.lane == "recent"
            assert retried.claim.cursor == claim.cursor
            assert await adapter.record_observation_page(retried.claim, page) == "applied"
            completed = await observation_scan(adapter, "recent")
            assert completed.state.cursor is None
            assert completed.last_completed_through == claim.cursor.interval.created_through
            assert completed.last_outcome == "page_recorded"
            assert completed.pages_seen == completed.sources_registered == 2
            assert (await adapter.observation_status(_SCOPE)).occupied_source_slots == limit
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


async def _claim_backfill(
    admin: AsyncEngine,
    adapter: TransactionalObservationStore,
    *,
    age: timedelta,
    backfill_days: int,
    conflicting_run: int | None = None,
) -> ObservationClaim:
    async with admin.begin() as connection:
        await seed_configuration(
            connection, _SCOPE, await database_now(admin) - age, backfill_days=backfill_days
        )
    recent = await adapter.claim_observation(worker_id="a" * 64)
    assert recent is not None and recent.claim.lane == "recent"
    if conflicting_run is not None:
        source = replace(
            provider_source(conflicting_run, recent.claim.cursor.window.created_from),
            source_evidence_digest="c" * 64,
        )
        page = observed_page(recent.claim, 1, (source,), "exhausted")
        assert await adapter.record_observation_page(recent.claim, page) == "applied"
    backfill = await adapter.claim_observation(worker_id="a" * 64)
    assert backfill is not None and backfill.claim.lane == "backfill"
    return backfill.claim


async def _make_recent_due(admin: AsyncEngine, now: datetime) -> None:
    terms = (
        ci_observation_scans.c.repository_id == _SCOPE.repository_id,
        ci_observation_scans.c.lane == "recent",
    )
    async with admin.begin() as connection:
        row = (
            (await connection.execute(select(ci_observation_scans).where(*terms))).mappings().one()
        )
        progress = decode_scan(row)
        due = replace(progress, state=replace(progress.state, next_attempt_at=now))
        await connection.execute(
            update(ci_observation_scans).where(*terms).values(**encode_scan(due))
        )
        await connection.execute(
            update(ci_observation_subscriptions)
            .where(ci_observation_subscriptions.c.repository_id == _SCOPE.repository_id)
            .values(next_attempt_at=now)
        )

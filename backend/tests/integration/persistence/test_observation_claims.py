import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from tests.integration.persistence._ci_economics_support import database_now, provider_source
from tests.integration.persistence._observation_support import (
    SCOPE,
    observation_command,
    observation_scan,
    observation_store,
    observed_page,
    seed_configuration,
)

from ci_coordinator.ci_economics.discovery import ProviderObservationPage, ProviderRunDiscoveryPage
from ci_coordinator.ci_economics.observation_commands import ObservationCommitted
from ci_coordinator.ci_economics.observation_gaps import ObservationGap
from ci_coordinator.ci_economics.observation_scan import ObservationClaim, ObservationLane
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.persistence.connection import create_postgres_engine

pytestmark = pytest.mark.persistence


def _substitute(claim: ObservationClaim, field: str) -> ObservationClaim:
    cursor = claim.cursor
    match field:
        case "installation":
            return replace(claim, scope=RepositoryScope(102, SCOPE.repository_id))
        case "repository":
            return replace(claim, scope=RepositoryScope(SCOPE.installation_id, 203))
        case "configuration":
            return replace(claim, config_revision=claim.config_revision + 1)
        case "revision":
            return replace(claim, expected_revision=claim.expected_revision + 1)
        case "lane":
            return replace(claim, lane="recent")
        case "worker":
            return replace(claim, lease=replace(claim.lease, worker_id="b" * 64))
        case "token":
            return replace(claim, lease=replace(claim.lease, token="0" * 64))
        case "lease_epoch":
            return replace(
                claim,
                lease=replace(
                    claim.lease,
                    acquired_at=claim.lease.acquired_at + timedelta(microseconds=1),
                    expires_at=claim.lease.expires_at + timedelta(microseconds=1),
                ),
            )
        case "interval":
            return replace(
                claim,
                cursor=replace(
                    cursor,
                    interval=replace(
                        cursor.interval,
                        created_from=cursor.interval.created_from - timedelta(seconds=1),
                    ),
                ),
            )
        case "window":
            return replace(
                claim,
                cursor=replace(
                    cursor,
                    window=replace(
                        cursor.window,
                        created_through=cursor.window.created_through - timedelta(seconds=1),
                    ),
                ),
            )
        case "page":
            return replace(claim, cursor=replace(cursor, page_number=2))
        case "cycle":
            return replace(
                claim,
                cursor=replace(
                    cursor, cycle_started_at=cursor.cycle_started_at + timedelta(microseconds=1)
                ),
            )
        case _:
            raise AssertionError(field)


@pytest.mark.parametrize(
    "field",
    [
        "installation",
        "repository",
        "configuration",
        "revision",
        "lane",
        "worker",
        "token",
        "lease_epoch",
        "interval",
        "window",
        "page",
        "cycle",
    ],
)
def test_holder_operations_reject_each_substituted_claim_operand_without_changing_state(
    runtime_postgres_database_url: str, field: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        adapter = observation_store(engine)
        try:
            assert isinstance(
                await adapter.configure_observation(observation_command()), ObservationCommitted
            )
            recent = await adapter.claim_observation(worker_id="a" * 64)
            backfill = await adapter.claim_observation(worker_id="a" * 64)
            assert recent is not None and recent.claim.lane == "recent"
            assert backfill is not None and backfill.claim.lane == "backfill"
            claim = backfill.claim
            substituted = _substitute(claim, field)
            assert substituted != claim
            before = await adapter.observation_status(SCOPE)
            assert (
                await adapter.defer_observation(substituted, "provider_unavailable") == "claim_lost"
            )
            page = ProviderObservationPage(
                ProviderRunDiscoveryPage(
                    substituted.scope,
                    substituted.cursor.window,
                    substituted.cursor.page_number,
                    0 if substituted.cursor.page_number == 1 else 101,
                    (),
                    "exhausted" if substituted.cursor.page_number == 1 else "truncated",
                ),
                (),
            )
            assert await adapter.record_observation_page(substituted, page) == "claim_lost"
            after = await adapter.observation_status(SCOPE)
            assert after.snapshot == before.snapshot and after.scans == before.scans
            assert after.occupied_source_slots == before.occupied_source_slots == 0
            assert await adapter.defer_observation(claim, "provider_unavailable") == "applied"
            current = await adapter.observation_status(SCOPE)
            scan = next(item for item in current.scans if item.state.lane == "backfill")
            assert scan.state.lease is None and scan.state.cursor == claim.cursor
            assert scan.state.revision == claim.expected_revision + 1
            assert scan.last_outcome == "provider_unavailable"
            assert await adapter.defer_observation(claim, "provider_unavailable") == "claim_lost"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_outage_recovery_stores_one_exact_gap_with_the_replacement_claim(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        adapter = observation_store(engine)
        try:
            configured_at = await database_now(admin) - timedelta(days=9)
            async with admin.begin() as connection:
                snapshot = await seed_configuration(connection, SCOPE, configured_at)
            lost_from: dict[ObservationLane, datetime] = {
                "recent": configured_at.replace(microsecond=0),
                "backfill": configured_at.replace(microsecond=0) - timedelta(days=1),
            }
            expected: set[ObservationGap] = set()
            for lane, created_from in lost_from.items():
                claimed = await adapter.claim_observation(worker_id="a" * 64)
                assert claimed is not None and claimed.claim.lane == lane
                cursor = claimed.claim.cursor
                assert cursor.interval.created_through == cursor.cycle_started_at.replace(
                    microsecond=0
                )
                assert cursor.interval.created_from == cursor.interval.created_through - timedelta(
                    days=7
                )
                expected.add(
                    ObservationGap(
                        SCOPE,
                        1,
                        snapshot.configuration.selector_digest,
                        lane,
                        cursor.cycle_started_at,
                        created_from,
                        cursor.interval.created_from,
                        "outage_window_lost",
                    )
                )
                stored = (await adapter.observation_gaps(SCOPE, after_cursor=None, limit=50)).gaps
                assert len(stored) == len(expected) and set(stored) == expected
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


def test_endless_backlog_cannot_delay_another_repository(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        adapter = observation_store(engine)
        busy, quiet = SCOPE, RepositoryScope(101, 203)
        try:
            configured_at = await database_now(admin)
            async with admin.begin() as connection:
                for scope in (busy, quiet):
                    await seed_configuration(connection, scope, configured_at)
            order: list[tuple[RepositoryScope, str]] = []
            for turn in range(1, 9):
                claimed = await adapter.claim_observation(worker_id="a" * 64)
                assert claimed is not None
                claim = claimed.claim
                order.append((claim.scope, claim.lane))
                if claim.scope == busy and claim.lane == "backfill":
                    sources = tuple(
                        provider_source(turn * 1_000 + run, claim.cursor.window.created_through)
                        for run in range(100)
                    )
                    page = observed_page(claim, 1_000, sources, "next_page")
                else:
                    page = observed_page(claim, 0, (), "exhausted")
                assert await adapter.record_observation_page(claim, page) == "applied"
            assert set(order[:4]) == {
                (scope, lane) for scope in (busy, quiet) for lane in ("recent", "backfill")
            }
            for pair in (order[4:6], order[6:8]):
                assert {scope for scope, _lane in pair} == {busy, quiet}
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("runs", [100, 101])
def test_rescan_leaves_its_first_window_after_the_age_boundary_moves(
    runtime_postgres_database_url: str, postgres_database_url: str, runs: int
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        adapter = observation_store(engine)
        try:
            configured_at = await database_now(admin) - timedelta(hours=6)
            async with admin.begin() as connection:
                await seed_configuration(connection, SCOPE, configured_at, backfill_days=0)
            recent = await adapter.claim_observation(worker_id="a" * 64)
            rescan = await adapter.claim_observation(worker_id="a" * 64)
            assert recent is not None and recent.claim.lane == "recent"
            assert rescan is not None and rescan.claim.lane == "backfill"
            cursor = rescan.claim.cursor
            assert cursor.window.created_from == cursor.cycle_started_at.replace(
                microsecond=0
            ) - timedelta(days=7)
            sources = tuple(
                provider_source(run, cursor.window.created_through) for run in range(1, 101)
            )
            page = observed_page(
                rescan.claim, runs, sources, "exhausted" if runs == 100 else "next_page"
            )
            assert await adapter.record_observation_page(rescan.claim, page) == "applied"
            async with admin.connect() as connection:
                await connection.execute(
                    select(
                        func.pg_sleep_until(
                            cursor.window.created_from + timedelta(days=7, seconds=1)
                        )
                    )
                )
            following = await adapter.claim_observation(worker_id="a" * 64)
            assert following is not None and following.claim.lane == "backfill"
            assert following.claim.cursor == (
                cursor.advance_window() if runs == 100 else replace(cursor, page_number=2)
            )
            assert (await adapter.observation_gaps(SCOPE, after_cursor=None, limit=50)).gaps == ()
            if runs == 101:
                last = provider_source(101, cursor.window.created_from)
                page = observed_page(following.claim, 101, (last,), "exhausted")
                assert await adapter.record_observation_page(following.claim, page) == "applied"
                scan = await observation_scan(adapter, "backfill")
                assert scan.state.cursor == cursor.advance_window()
                gaps = (await adapter.observation_gaps(SCOPE, after_cursor=None, limit=50)).gaps
                assert [gap.reason for gap in gaps] == ["outside_source_window"]
        finally:
            await admin.dispose()
            await engine.dispose()

    asyncio.run(scenario())

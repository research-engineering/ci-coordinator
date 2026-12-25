import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import pytest
from integrations._github_quota_support import WORKFLOW_ID, QuotaGitHub, Ticks
from sqlalchemy import Table, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from ci_coordinator.app.ci_history_collection import (
    HISTORY_WORK_LANES,
    CiHistoryCollectionService,
    HistoryItemOutcome,
)
from ci_coordinator.ci_economics.history_attempts import HistoryAttemptCursor
from ci_coordinator.ci_economics.history_commands import ConfigureHistory, HistoryConfigured
from ci_coordinator.ci_economics.history_rechecks import HistoryRecheckHint
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.integrations.github.ci_economics_sources import GitHubCiEconomicsSources
from ci_coordinator.integrations.github.ci_history_provider import GitHubHistoryProvider
from ci_coordinator.integrations.github.installation_pauses import (
    GitHubInstallationPauses,
    ScheduledGitHubTransportFactory,
)
from ci_coordinator.integrations.github.repository_membership import GitHubRepositoryAccess
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.persistence.ci_history_control_codec import (
    decode_history_scan,
    encode_history_scan,
)
from ci_coordinator.persistence.ci_history_recheck_codec import (
    decode_history_recheck,
    encode_history_recheck,
)
from ci_coordinator.persistence.ci_history_state_store import history_scope_predicate
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.schema import (
    ci_history_attempts,
    ci_history_gaps,
    ci_history_rechecks,
    ci_history_scans,
)

from ._ci_economics_support import database_now
from ._history_support import history_command, history_store

pytestmark = pytest.mark.persistence

PAUSED, OTHER = RepositoryScope(101, 202), RepositoryScope(102, 203)
IMPORTED = (301, 302, 303)
QUEUED = (401, 402)


@dataclass
class _Collection:
    """The shipped readers, service and store; only GitHub and the monotonic clock are doubles."""

    engine: AsyncEngine
    admin: AsyncEngine
    github: QuotaGitHub
    clock: Ticks

    async def round(self, service: CiHistoryCollectionService) -> list[HistoryItemOutcome]:
        return [await service.collect_next(lane, asyncio.Event()) for lane in HISTORY_WORK_LANES]

    async def drain(self, service: CiHistoryCollectionService) -> None:
        for _ in range(40):
            if set(await self.round(service)) == {"none_due"}:
                return
        raise AssertionError("history collection did not come to rest")

    async def count(self, table: Table, scope: RepositoryScope) -> int:
        async with self.engine.connect() as connection:
            counted = await connection.scalar(
                select(func.count()).select_from(table).where(history_scope_predicate(table, scope))
            )
        assert type(counted) is int
        return counted

    async def pending(self, scope: RepositoryScope) -> dict[int, tuple[int, datetime]]:
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                select(ci_history_rechecks).where(
                    history_scope_predicate(ci_history_rechecks, scope)
                )
            )
            states = [decode_history_recheck(row) for row in rows.mappings()]
        return {
            state.hint.cursor.workflow_run_id: (state.acquisition_count, state.next_attempt_at)
            for state in states
        }

    async def advance(self, seconds: int) -> None:
        """Let time pass for the process clock and for every stored due time."""
        self.clock.seconds += seconds
        shift = timedelta(seconds=seconds)
        async with self.admin.begin() as connection:
            for row in (await connection.execute(select(ci_history_scans))).mappings().all():
                scan = decode_history_scan(row)
                due = replace(scan, next_attempt_at=scan.next_attempt_at - shift)
                await connection.execute(
                    update(ci_history_scans)
                    .where(
                        history_scope_predicate(ci_history_scans, scan.scope),
                        ci_history_scans.c.lane == scan.lane,
                    )
                    .values(**encode_history_scan(due))
                )
            for row in (await connection.execute(select(ci_history_rechecks))).mappings().all():
                state = decode_history_recheck(row)
                await connection.execute(
                    update(ci_history_rechecks)
                    .where(
                        history_scope_predicate(ci_history_rechecks, state.hint.cursor.scope),
                        ci_history_rechecks.c.workflow_run_id == state.hint.cursor.workflow_run_id,
                    )
                    .values(
                        **encode_history_recheck(
                            replace(state, next_attempt_at=state.next_attempt_at - shift)
                        )
                    )
                )


type _Scenario = Callable[[_Collection, CiHistoryCollectionService], Awaitable[None]]


def _collect(app_url: str, admin_url: str, scenario: _Scenario) -> None:
    async def run() -> None:
        engine, admin = create_postgres_engine(app_url), create_postgres_engine(admin_url)
        created = (await database_now(admin)).replace(microsecond=0) - timedelta(hours=2)
        runs = dict.fromkeys((*IMPORTED, *QUEUED), created)
        github = QuotaGitHub(
            {scope.installation_id: (scope.repository_id,) for scope in (PAUSED, OTHER)},
            {scope.repository_id: runs for scope in (PAUSED, OTHER)},
        )
        clock = Ticks()
        pauses = GitHubInstallationPauses(clock)
        factory = github.factory(pauses)
        scheduled = ScheduledGitHubTransportFactory(factory, pauses)
        store = history_store(engine)
        service = CiHistoryCollectionService(
            store=store,
            discovery=GitHubCiEconomicsSources(scheduled),
            attempts=GitHubHistoryProvider(scheduled),
            repository_access=GitHubRepositoryAccess(scheduled),
            worker_id="a" * 64,
            metrics=RuntimeMetrics(),
            provider_pauses=pauses,
        )
        try:
            for scope in (PAUSED, OTHER):
                command = ConfigureHistory.model_validate(
                    {
                        **history_command().model_dump(),
                        "installationId": scope.installation_id,
                        "repositoryId": scope.repository_id,
                        "initialCreatedFrom": (created - timedelta(hours=1)).isoformat(),
                    }
                )
                assert isinstance(await store.configure_history(command), HistoryConfigured)
                for run_id, source in zip(QUEUED, ("recent", "repair"), strict=True):
                    hint = HistoryRecheckHint(
                        HistoryAttemptCursor(scope, run_id, 1),
                        WORKFLOW_ID,
                        created,
                        "recent" if source == "recent" else "repair",
                    )
                    assert await store.enqueue_recheck(hint) == "admitted"
            await scenario(_Collection(engine, admin, github, clock), service)
        finally:
            await factory.aclose()
            await engine.dispose()
            await admin.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("allowed", [0, 1, 3, 4, 9, 14])
def test_exhausted_quota_stops_one_installation_without_losing_an_attempt(
    runtime_postgres_database_url: str, postgres_database_url: str, allowed: int
) -> None:
    """The quota may end at any request of a page read or of an attempt read."""

    async def scenario(archive: _Collection, service: CiHistoryCollectionService) -> None:
        archive.github.quota[PAUSED.installation_id] = allowed
        while not archive.github.refused:
            await archive.round(service)
        sent = archive.github.sent(PAUSED.installation_id)
        stored = await archive.count(ci_history_attempts, PAUSED)
        await archive.drain(service)

        assert len(archive.github.refused) == 1
        assert archive.github.sent(PAUSED.installation_id) == sent
        assert await archive.count(ci_history_gaps, PAUSED) == 0
        assert await archive.count(ci_history_attempts, PAUSED) == stored
        assert all(used == 0 for used, _ in (await archive.pending(PAUSED)).values())
        assert await archive.count(ci_history_attempts, OTHER) == len(IMPORTED + QUEUED)

        await archive.advance(598)
        await archive.drain(service)
        assert archive.github.sent(PAUSED.installation_id) == sent

        archive.github.quota.clear()
        await archive.advance(2)
        await archive.drain(service)
        assert await archive.count(ci_history_attempts, PAUSED) == len(IMPORTED + QUEUED)
        assert await archive.count(ci_history_gaps, PAUSED) == 0
        assert await archive.pending(PAUSED) == {}

    _collect(runtime_postgres_database_url, postgres_database_url, scenario)


def test_refused_work_stores_the_time_that_github_named(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario(archive: _Collection, service: CiHistoryCollectionService) -> None:
        archive.github.quota[PAUSED.installation_id] = 0
        archive.github.quota[OTHER.installation_id] = 0
        before = await database_now(archive.admin)
        assert await service.collect_next("recent", asyncio.Event()) == "applied"
        assert await service.collect_next("backfill", asyncio.Event()) == "applied"
        after = await database_now(archive.admin)
        used, due = (await archive.pending(PAUSED))[QUEUED[0]]
        scan = (await history_store(archive.engine).history_status(OTHER)).scan
        assert used == 0 and scan is not None
        assert scan.pages_seen == 0 and scan.last_outcome == "provider_unavailable"
        wait = timedelta(seconds=600)
        assert before + wait <= due <= after + wait
        assert before + wait <= scan.next_attempt_at <= after + wait

    _collect(runtime_postgres_database_url, postgres_database_url, scenario)


def test_an_outage_still_uses_the_bounded_retries_and_records_its_gaps(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario(archive: _Collection, service: CiHistoryCollectionService) -> None:
        archive.github.unavailable = True
        assert await service.collect_next("recent", asyncio.Event()) == "applied"
        assert (await archive.pending(PAUSED))[QUEUED[0]][0] == 1
        for _ in range(3):
            await archive.advance(600)
            await archive.drain(service)
        assert await archive.pending(PAUSED) == {}
        assert await archive.count(ci_history_gaps, PAUSED) == len(QUEUED)

    _collect(runtime_postgres_database_url, postgres_database_url, scenario)

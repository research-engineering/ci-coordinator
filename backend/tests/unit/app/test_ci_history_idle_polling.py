import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import pytest
from app._history_collection_support import CollectionBoundary
from ci_economics.archive_factories import history_dataset
from integrations._github_quota_support import QuotaGitHub
from virtual_time_support import run_in_virtual_time

from ci_coordinator.app.ci_history_collection import CiHistoryCollectionService
from ci_coordinator.ci_economics.discovery import (
    ProviderObservationPage,
    ProviderRunDiscoveryPage,
    RunDiscoveryWindow,
)
from ci_coordinator.ci_economics.history_checkpoint import HistoryCheckpoint
from ci_coordinator.ci_economics.history_configuration import HistoryDataset
from ci_coordinator.ci_economics.history_cursor import HistoryCursor
from ci_coordinator.ci_economics.history_ports import ClaimedHistoryScan, HistoryTransition
from ci_coordinator.ci_economics.history_recent import (
    HISTORY_DISCOVERY_INTERVAL_SECONDS,
    MAX_HISTORY_DISCOVERY_INTERVAL_SECONDS,
    next_recent_history_cycle,
    prepare_recent_history_cycle,
)
from ci_coordinator.ci_economics.history_scan import (
    HistoryClaim,
    HistoryScanLane,
    HistoryScanOutcome,
    HistoryScanState,
    RecentHistoryProgress,
    acquire_history_claim,
    finish_history_claim,
)
from ci_coordinator.ci_economics.model import AttemptIdentity
from ci_coordinator.ci_economics.sources import ProviderRunCollectionSource
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.integrations.github.ci_economics_sources import GitHubCiEconomicsSources
from ci_coordinator.integrations.github.ci_history_provider import GitHubHistoryProvider
from ci_coordinator.integrations.github.repository_membership import GitHubRepositoryAccess
from ci_coordinator.runtime.history_collection_worker import HistoryCollectionWorker

INSTALLATION = 101
START = datetime.fromisoformat("2026-07-14T12:00:00+00:00")


def _database_now() -> datetime:
    return START + timedelta(seconds=asyncio.get_running_loop().time())


@dataclass
class _DiscoveryStore(CollectionBoundary):
    """Keeps discovery scans in memory with the domain transitions that PostgreSQL uses."""

    scans: dict[RepositoryScope, tuple[HistoryDataset, HistoryScanState]] = field(
        default_factory=dict
    )
    handed_off: dict[int, float] = field(default_factory=dict)

    async def claim_history(
        self,
        *,
        worker_id: str,
        lane: HistoryScanLane = "backfill",
        paused_installations: frozenset[int] = frozenset(),
    ) -> ClaimedHistoryScan:
        if lane != "discovery":
            return None
        now = _database_now()
        for scope, (dataset, state) in sorted(
            self.scans.items(), key=lambda item: item[1][1].next_attempt_at
        ):
            due = prepare_recent_history_cycle(state, now) if state.checkpoint.complete else state
            if due is None:
                continue
            acquired = acquire_history_claim(
                dataset, due, now=now, worker_id=worker_id, token="b" * 64
            )
            if acquired is not None:
                self.scans[scope] = (dataset, acquired[0])
                return dataset, acquired[1]
        return None

    async def record_history_page(
        self, claim: HistoryClaim, page: ProviderObservationPage
    ) -> HistoryTransition:
        checkpoint, _ = claim.state.checkpoint.accept_page(page)
        return self._finish(claim, checkpoint, "page_recorded")

    async def handoff_discovered_history_run(self, claim: HistoryClaim) -> HistoryTransition:
        pending = claim.state.checkpoint.pending
        assert pending is not None
        run_id = pending.attempt_cursor.workflow_run_id
        self.handed_off.setdefault(run_id, asyncio.get_running_loop().time())
        checkpoint = claim.state.checkpoint.handoff_run(claim.state.scope, run_id)
        return self._finish(claim, checkpoint, "recheck_queued")

    def _finish(
        self, claim: HistoryClaim, checkpoint: HistoryCheckpoint, outcome: HistoryScanOutcome
    ) -> HistoryTransition:
        dataset, state = self.scans[claim.state.scope]
        now = _database_now()
        finished = finish_history_claim(
            dataset,
            state,
            claim,
            now=now,
            checkpoint=checkpoint,
            next_attempt_at=next_recent_history_cycle(
                state, now, found_runs=outcome != "page_recorded"
            )
            if checkpoint.complete
            else now,
            outcome=outcome,
        )
        assert finished is not None
        self.scans[claim.state.scope] = (dataset, finished)
        return "applied"


def _idle_cycle_cost(position: int) -> int:
    """Quota requests of one idle cycle: the list pages up to the repository, itself, its runs."""
    return -(-position // 100) + 2


@dataclass
class _IdleArchives(_DiscoveryStore):
    """Repositories 1..n of one installation; the number is also the position in its list."""

    charges: list[tuple[float, int]] = field(default_factory=list)
    runs: dict[int, tuple[int, datetime]] = field(default_factory=dict)

    async def allows_repository(self, scope: RepositoryScope) -> bool:
        now = asyncio.get_running_loop().time()
        self.charges.append((now, _idle_cycle_cost(scope.repository_id)))
        return True

    async def discover_observation_page(
        self, scope: RepositoryScope, window: RunDiscoveryWindow, *, page_number: int
    ) -> ProviderObservationPage:
        sources = tuple(
            ProviderRunCollectionSource(
                AttemptIdentity(scope, run_id, 1, "a" * 40), created, "2026-03-10", "b" * 64
            )
            for run_id, created in [self.runs.get(scope.repository_id, (0, START))]
            if run_id and window.created_from <= created <= window.created_through
        )
        page = ProviderRunDiscoveryPage(
            scope, window, page_number, len(sources), sources, "exhausted"
        )
        return ProviderObservationPage(page, (404,) * len(sources))


async def _poll(archives: _IdleArchives, repositories: int, seconds: float) -> None:
    """Run the shipped worker and service for a virtual time."""
    for repository_id in range(1, repositories + 1):
        scope = RepositoryScope(INSTALLATION, repository_id)
        archives.scans[scope] = _new_archive(scope)
    service = archives.service()
    worker = HistoryCollectionWorker(
        service.collect_next, idle_seconds=30, drain_seconds=5, metrics=archives.metrics
    )
    await worker.start()
    try:
        await asyncio.sleep(seconds)
    finally:
        assert await worker.stop()


def _new_archive(scope: RepositoryScope) -> tuple[HistoryDataset, HistoryScanState]:
    cursor = HistoryCursor.start(scope, START, START, cycle_started_at=START)
    return (
        replace(history_dataset(), scope=scope, configured_at=START),
        HistoryScanState(
            scope, 1, 1, 1, HistoryCheckpoint(cursor), START, recent=RecentHistoryProgress(START)
        ),
    )


@pytest.mark.parametrize("position", [1, 100, 101, 250])
def test_one_idle_cycle_costs_the_quota_requests_that_the_model_counts(position: int) -> None:
    async def scenario() -> None:
        github = QuotaGitHub({INSTALLATION: tuple(range(1, 257))})
        factory = github.factory()
        scope = RepositoryScope(INSTALLATION, position)
        store = _DiscoveryStore(history=None, scans={scope: _new_archive(scope)})
        service = CiHistoryCollectionService(
            store=store,
            discovery=GitHubCiEconomicsSources(factory),
            attempts=GitHubHistoryProvider(factory),
            repository_access=GitHubRepositoryAccess(factory),
            worker_id="a" * 64,
            metrics=store.metrics,
        )
        try:
            assert await service.collect_next("discovery", asyncio.Event()) == "applied"
        finally:
            await factory.aclose()
        assert store.scans[scope][1].checkpoint.complete
        # App identity reads do not spend the quota of the installation.
        spent = [path for _, path in github.requests if not path.startswith("/app/")]
        assert len(spent) == _idle_cycle_cost(position)

    run_in_virtual_time(scenario())


@pytest.mark.parametrize(("repositories", "hourly_limit"), [(40, 6_000), (256, 12_500)])
def test_idle_archives_spend_at_most_a_quarter_of_their_installation_quota(
    repositories: int, hourly_limit: int
) -> None:
    """GitHub grants 5,000 requests an hour and 50 more for each repository above twenty."""
    archives = _IdleArchives(history=None)
    run_in_virtual_time(_poll(archives, repositories, 5 * 3_600))
    for hour in range(1, 5):
        spent = sum(cost for at, cost in archives.charges if hour <= at / 3_600 < hour + 1)
        assert 0 < spent <= hourly_limit // 4
    assert archives.handed_off == {}


@pytest.mark.parametrize("created_after", [7_200, 7_500, 8_100])
def test_a_run_whose_webhook_was_lost_is_found_within_one_idle_cycle(created_after: int) -> None:
    created = START + timedelta(seconds=created_after)
    archives = _IdleArchives(history=None, runs={2: (901, created)})
    run_in_virtual_time(_poll(archives, 3, created_after + 1_800))
    assert set(archives.handed_off) == {901}
    found_after = archives.handed_off[901] - created_after
    assert 0 <= found_after <= MAX_HISTORY_DISCOVERY_INTERVAL_SECONDS + 60


@pytest.mark.parametrize(
    ("covered", "found_runs", "expected"),
    [
        (None, False, 300),
        (10, False, 300),
        (300, False, 600),
        (600, False, 1_200),
        (1_200, False, 1_200),
        (90_000, False, 1_200),
        (300, True, 300),
        (1_200, True, 300),
    ],
)
def test_an_empty_cycle_doubles_its_own_length_and_a_found_run_restores_the_interval(
    covered: int | None, found_runs: bool, expected: int
) -> None:
    now = START + timedelta(days=30)
    through = None if covered is None else now - timedelta(seconds=covered)
    cursor = HistoryCursor.start(
        history_dataset().scope, through or START, now, cycle_started_at=now
    )
    if covered is None:
        cursor = HistoryCursor.start(history_dataset().scope, now, now, cycle_started_at=now)
    state = HistoryScanState(
        history_dataset().scope,
        1,
        1,
        2,
        HistoryCheckpoint(cursor),
        now,
        recent=RecentHistoryProgress(START, through),
    )
    assert next_recent_history_cycle(state, now, found_runs=found_runs) == now + timedelta(
        seconds=expected
    )


def test_a_later_page_or_window_is_no_evidence_of_an_idle_repository() -> None:
    now = START + timedelta(days=30)
    cursor = HistoryCursor.start(
        history_dataset().scope, now - timedelta(seconds=1_000), now, cycle_started_at=now
    )
    long = HistoryCursor.start(
        history_dataset().scope, now - timedelta(days=9), now, cycle_started_at=now
    )
    later = replace(
        long, window=replace(long.window, created_from=now - timedelta(days=2), created_through=now)
    )
    for checkpoint in (HistoryCheckpoint(replace(cursor, page_number=2)), HistoryCheckpoint(later)):
        state = HistoryScanState(
            history_dataset().scope,
            1,
            1,
            2,
            checkpoint,
            now,
            recent=RecentHistoryProgress(START, now - timedelta(seconds=1_000)),
        )
        assert next_recent_history_cycle(state, now, found_runs=False) == now + timedelta(
            seconds=HISTORY_DISCOVERY_INTERVAL_SECONDS
        )

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import pytest
from ci_economics.archive_factories import (
    ARCHIVE_TIME,
    archived_job,
    archived_statistics,
    history_dataset,
)
from sqlalchemy import insert, select, update

from ci_coordinator.app.ci_history_collection import (
    HISTORY_REFUSED_ARCHIVE_SECONDS,
    CiHistoryCollectionService,
)
from ci_coordinator.ci_economics.archive_statistics import ArchivedAttemptStatistics
from ci_coordinator.ci_economics.discovery import (
    ProviderObservationPage,
    ProviderRunDiscoveryPage,
    RunDiscoveryWindow,
)
from ci_coordinator.ci_economics.history_attempts import HistoryAttemptCursor
from ci_coordinator.ci_economics.history_checkpoint import HistoryCheckpoint
from ci_coordinator.ci_economics.history_commands import ConfigureHistory, HistoryConfigured
from ci_coordinator.ci_economics.history_rechecks import (
    MAX_HISTORY_RECHECK_RUNS,
    HistoryRecheckClaim,
    HistoryRecheckHint,
    initial_history_recheck,
)
from ci_coordinator.ci_economics.history_scan import HistoryScanState
from ci_coordinator.ci_economics.sources import ProviderRunCollectionSource
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.persistence.ci_history_adapters import TransactionalHistoryStore
from ci_coordinator.persistence.ci_history_control_codec import (
    decode_history_scan,
    encode_history_scan,
)
from ci_coordinator.persistence.ci_history_recheck_codec import encode_history_recheck
from ci_coordinator.persistence.ci_history_state_store import history_scope_predicate
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.schema import ci_history_rechecks, ci_history_scans

from ._ci_economics_support import database_now
from ._history_support import history_command, history_store

pytestmark = pytest.mark.persistence

FULL, HEALTHY = RepositoryScope(101, 202), RepositoryScope(101, 203)
NEW_RUN = 9_000
WORKFLOW, OTHER_WORKFLOW = 404, 405


def _statistics(
    scope: RepositoryScope, run_id: int, jobs: int, *, run_attempt: int = 1
) -> ArchivedAttemptStatistics:
    source = archived_statistics(
        jobs=tuple(archived_job(run_id * 100 + index) for index in range(jobs)),
        provider_total=jobs,
    )
    attempt = source.attempt.model_copy(
        update={
            "repository_id": scope.repository_id,
            "workflow_run_id": run_id,
            "run_attempt": run_attempt,
        }
    )
    return ArchivedAttemptStatistics.model_validate({**source.model_dump(), "attempt": attempt})


@dataclass
class _Attempts:
    """Every run of the full archive has forty jobs, a run of the healthy one has a single job."""

    reads: list[int] = field(default_factory=list)
    read_attempts: list[int] = field(default_factory=list)
    listed: dict[int, int] = field(default_factory=dict)
    latest_attempt: int = 1
    operations: int = 0

    async def allows_repository(self, scope: RepositoryScope) -> bool:
        """Every read of a page or of an attempt starts here."""
        self.operations += 1
        return True

    async def discover_observation_page(
        self, scope: RepositoryScope, window: RunDiscoveryWindow, *, page_number: int
    ) -> ProviderObservationPage:
        """List the named runs of the full archive, with their workflow, on its next page."""
        listed: dict[int, int] = {}
        if scope == FULL:
            listed, self.listed = self.listed, listed
        sources = tuple(
            ProviderRunCollectionSource(
                _statistics(scope, run_id, 0, run_attempt=self.latest_attempt).attempt.to_attempt(),
                window.created_from,
                "2026-03-10",
                "b" * 64,
            )
            for run_id in listed
        )
        page = ProviderRunDiscoveryPage(
            scope, window, page_number, len(sources), sources, "exhausted"
        )
        return ProviderObservationPage(page, tuple(listed.values()))

    async def load_history_attempt(
        self, cursor: HistoryAttemptCursor, *, run_created_at: datetime
    ) -> ArchivedAttemptStatistics:
        self.reads.append(cursor.workflow_run_id)
        self.read_attempts.append(cursor.next_attempt)
        jobs = 40 if cursor.scope == FULL else 1
        return _statistics(
            cursor.scope, cursor.workflow_run_id, jobs, run_attempt=cursor.next_attempt
        )


@dataclass
class _Archives:
    store: TransactionalHistoryStore
    service: CiHistoryCollectionService
    attempts: _Attempts
    enqueue: Callable[[RepositoryScope, range], Awaitable[None]]

    async def recent(self) -> str:
        return await self.service.collect_next("recent", asyncio.Event())

    async def backfill(self) -> str:
        return await self.service.collect_next("backfill", asyncio.Event())

    async def discover(self) -> str:
        return await self.service.collect_next("discovery", asyncio.Event())

    async def add_healthy(self) -> None:
        command = {**history_command().model_dump(), "repositoryId": HEALTHY.repository_id}
        result = await self.store.configure_history(ConfigureHistory.model_validate(command))
        assert isinstance(result, HistoryConfigured)

    async def configure(
        self, *, attempts: int, jobs: int, revision: int = 0, rescan: bool = False
    ) -> None:
        command = history_command().model_dump()
        quota = {**command["configuration"]["quota"], "attempts": attempts, "jobs": jobs}
        result = await self.store.configure_history(
            ConfigureHistory.model_validate(
                {
                    **command,
                    "configuration": {
                        **command["configuration"],
                        "quota": quota,
                        "workflowIds": [WORKFLOW],
                    },
                    "expectedRevision": revision,
                    "initialCreatedFrom": None if revision else command["initialCreatedFrom"],
                    "rescan": rescan,
                    "operationId": f"limits-{revision}",
                }
            )
        )
        assert isinstance(result, HistoryConfigured)

    async def last_outcome(self) -> str | None:
        scan = await self.scan()
        assert scan.checkpoint.complete
        return scan.last_outcome

    async def scan(self) -> HistoryScanState:
        status = await self.store.history_status(FULL)
        assert status.scan is not None
        return status.scan


def _limits(
    app_url: str,
    admin_url: str,
    scenario: Callable[[_Archives], Awaitable[None]],
    *,
    attempts: int,
    jobs: int,
    import_finished: bool = True,
) -> None:
    async def run() -> None:
        engine, admin = create_postgres_engine(app_url), create_postgres_engine(admin_url)
        store, provider = history_store(engine), _Attempts()

        async def enqueue(scope: RepositoryScope, runs: range) -> None:
            now = await database_now(admin) - timedelta(minutes=5)
            dataset = replace(history_dataset(), scope=scope, configured_at=ARCHIVE_TIME)
            states = [
                initial_history_recheck(
                    dataset,
                    HistoryRecheckHint(
                        HistoryAttemptCursor(scope, run_id, 1), 404, ARCHIVE_TIME, "recent"
                    ),
                    now + timedelta(milliseconds=index),
                )
                for index, run_id in enumerate(runs)
            ]
            async with admin.begin() as connection:
                await connection.execute(
                    insert(ci_history_rechecks),
                    [encode_history_recheck(state) for state in states if state is not None],
                )

        archives = _Archives(
            store,
            CiHistoryCollectionService(
                store=store,
                discovery=provider,
                attempts=provider,
                repository_access=provider,
                worker_id="a" * 64,
                metrics=RuntimeMetrics(),
            ),
            provider,
            enqueue,
        )
        try:
            await archives.configure(attempts=attempts, jobs=jobs)
            if not import_finished:
                await scenario(archives)
                return
            await archives.add_healthy()
            async with admin.begin() as connection:
                row = (
                    (
                        await connection.execute(
                            select(ci_history_scans).where(
                                history_scope_predicate(ci_history_scans, FULL),
                                ci_history_scans.c.lane == "backfill",
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                scan = decode_history_scan(row)
                through = scan.checkpoint.cursor.created_through
                last = replace(
                    scan.checkpoint.cursor,
                    window=RunDiscoveryWindow(through - timedelta(days=1), through),
                )
                imported = replace(
                    scan,
                    checkpoint=HistoryCheckpoint(last, complete=True),
                    last_outcome="attempt_recorded",
                )
                await connection.execute(
                    update(ci_history_scans)
                    .where(
                        history_scope_predicate(ci_history_scans, FULL),
                        ci_history_scans.c.lane == "backfill",
                    )
                    .values(**encode_history_scan(imported))
                )
            await scenario(archives)
        finally:
            await engine.dispose()
            await admin.dispose()

    asyncio.run(run())


def test_a_refused_run_defers_its_archive_and_stays_visible_until_the_limit_is_raised(
    runtime_postgres_database_url: str,
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The jobs limit has room left, but a run with forty jobs does not fit into it."""

    async def scenario(archives: _Archives) -> None:
        await archives.enqueue(FULL, range(1_000, 1_002))
        assert [await archives.recent(), await archives.recent()] == ["applied", "capacity_reached"]
        assert await archives.last_outcome() == "capacity_reached"

        await archives.enqueue(FULL, range(1_002, 1_000 + MAX_HISTORY_RECHECK_RUNS))
        await archives.enqueue(HEALTHY, range(NEW_RUN, NEW_RUN + 1))
        assert await archives.recent() == "applied"
        assert await archives.recent() == "capacity_blocked"
        assert archives.attempts.reads == [1_000, 1_001, NEW_RUN]

        loop = asyncio.get_running_loop()
        original = loop.time
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: original() + HISTORY_REFUSED_ARCHIVE_SECONDS)
            assert await archives.recent() == "capacity_reached"
            assert await archives.recent() == "capacity_blocked"
        assert archives.attempts.reads[3:] == [1_002]

        await archives.configure(attempts=1_000, jobs=1_000, revision=1)
        assert await archives.last_outcome() is None
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: original() + 2 * HISTORY_REFUSED_ARCHIVE_SECONDS)
            assert await archives.recent() == "applied"
        assert archives.attempts.reads[4:] == [1_003]

    _limits(runtime_postgres_database_url, postgres_database_url, scenario, attempts=1_000, jobs=79)


def test_a_recorded_attempt_ends_the_reported_refusal(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario(archives: _Archives) -> None:
        await archives.enqueue(FULL, range(1_000, 1_002))
        assert [await archives.recent(), await archives.recent()] == ["applied", "capacity_reached"]
        await archives.enqueue(FULL, range(1_002, 1_003))
        claim = await archives.store.claim_recheck(worker_id="b" * 64, source="recent")
        assert isinstance(claim, HistoryRecheckClaim)
        small = _statistics(FULL, 1_002, 1)
        assert await archives.store.record_recheck_statistics(claim, small) == "applied"
        assert await archives.last_outcome() == "attempt_recorded"

    _limits(runtime_postgres_database_url, postgres_database_url, scenario, attempts=1_000, jobs=79)


def test_a_full_attempt_count_reads_only_runs_that_the_archive_already_holds(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario(archives: _Archives) -> None:
        await archives.enqueue(FULL, range(1_000, 1_001))
        assert await archives.recent() == "applied"
        await archives.enqueue(FULL, range(1_001, 1_000 + MAX_HISTORY_RECHECK_RUNS))
        await archives.enqueue(HEALTHY, range(NEW_RUN, NEW_RUN + 1))
        assert await archives.recent() == "applied"
        assert await archives.recent() == "capacity_blocked"
        await archives.enqueue(FULL, range(1_000, 1_001))
        assert await archives.recent() == "applied"
        assert await archives.recent() == "capacity_blocked"
        assert archives.attempts.reads == [1_000, NEW_RUN, 1_000]
        status = await archives.store.history_status(FULL)
        assert status.dataset is not None and status.dataset.usage.attempts == 1
        assert status.pending_rechecks == MAX_HISTORY_RECHECK_RUNS - 1

    _limits(runtime_postgres_database_url, postgres_database_url, scenario, attempts=1, jobs=1_000)


def test_an_unfinished_import_stops_before_a_run_that_needs_a_free_attempt(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario(archives: _Archives) -> None:
        archives.attempts.listed = {1_000: WORKFLOW, 1_001: OTHER_WORKFLOW, 1_002: WORKFLOW}
        # The page, the run that fills the archive and the run that the selection leaves out.
        assert [await archives.backfill() for _ in range(3)] == ["applied"] * 3

        assert await archives.backfill() == "capacity_blocked"
        stopped = await archives.scan()
        assert stopped.last_outcome == "capacity_reached" and not stopped.checkpoint.complete
        assert await archives.backfill() == "capacity_blocked"
        assert await archives.scan() == stopped
        assert (archives.attempts.reads, archives.attempts.operations) == ([1_000], 2)

        await archives.add_healthy()
        assert await archives.backfill() == "applied"
        assert (archives.attempts.reads, archives.attempts.operations) == ([1_000], 3)

        await archives.configure(attempts=2, jobs=1_000, revision=1)
        assert (await archives.scan()).last_outcome is None
        assert [await archives.backfill() for _ in range(2)] == ["applied", "applied"]
        assert archives.attempts.reads == [1_000, 1_002]

    _limits(
        runtime_postgres_database_url,
        postgres_database_url,
        scenario,
        import_finished=False,
        attempts=1,
        jobs=1_000,
    )


def test_an_unfinished_import_stops_between_two_attempts_of_one_run(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    """The archive holds the first attempt of the run, but the second one needs a free place."""

    async def scenario(archives: _Archives) -> None:
        archives.attempts.latest_attempt = 2
        for revision in range(2):
            if revision:
                await archives.configure(attempts=1, jobs=1_000, revision=revision, rescan=True)
            archives.attempts.listed = {1_000: WORKFLOW}
            assert [await archives.backfill() for _ in range(2)] == ["applied", "applied"]
            operations = archives.attempts.operations
            assert [await archives.backfill() for _ in range(2)] == ["capacity_blocked"] * 2
            assert archives.attempts.operations == operations
            assert (await archives.scan()).last_outcome == "capacity_reached"
        assert archives.attempts.read_attempts == [1, 1]

        await archives.configure(attempts=2, jobs=1_000, revision=2)
        assert await archives.backfill() == "applied"
        assert archives.attempts.read_attempts == [1, 1, 2]
        status = await archives.store.history_status(FULL)
        assert status.dataset is not None and status.dataset.usage.attempts == 2

    _limits(
        runtime_postgres_database_url,
        postgres_database_url,
        scenario,
        import_finished=False,
        attempts=1,
        jobs=1_000,
    )


def test_a_full_attempt_count_still_admits_a_rescan_of_held_runs_and_recent_discovery(
    runtime_postgres_database_url: str, postgres_database_url: str
) -> None:
    async def scenario(archives: _Archives) -> None:
        for revision in range(2):
            if revision:
                await archives.configure(attempts=1, jobs=1_000, revision=revision, rescan=True)
            archives.attempts.listed = {1_000: WORKFLOW, 1_001: WORKFLOW}
            assert [await archives.backfill() for _ in range(2)] == ["applied", "applied"]
            assert await archives.backfill() == "capacity_blocked"
        assert archives.attempts.reads == [1_000, 1_000]

        archives.attempts.listed = {1_002: WORKFLOW}
        assert [await archives.discover(), await archives.discover()] == ["applied", "applied"]
        assert (await archives.store.history_status(FULL)).pending_rechecks == 1

    _limits(
        runtime_postgres_database_url,
        postgres_database_url,
        scenario,
        import_finished=False,
        attempts=1,
        jobs=1_000,
    )

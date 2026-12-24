import asyncio
from collections.abc import Collection
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from ci_economics.archive_factories import ARCHIVE_TIME
from ci_economics.gap_recovery_factories import recheck_gap
from sqlalchemy.ext.asyncio import AsyncEngine

from ci_coordinator.app.ci_history_collection import CiHistoryCollectionService
from ci_coordinator.ci_economics.archive_analytics_models import AnalyticsQuery
from ci_coordinator.ci_economics.archive_statistics import ArchivedAttemptStatistics
from ci_coordinator.ci_economics.discovery import (
    ProviderObservationPage,
    ProviderRunDiscoveryPage,
    RunDiscoveryWindow,
)
from ci_coordinator.ci_economics.history_attempts import HistoryAttemptCursor
from ci_coordinator.ci_economics.history_checkpoint import HistoryCheckpoint
from ci_coordinator.ci_economics.history_commands import ConfigureHistory, HistoryConfigured
from ci_coordinator.ci_economics.history_cursor import HistoryCursor
from ci_coordinator.ci_economics.history_gap import HistoryGap, HistoryRecheckGap
from ci_coordinator.ci_economics.history_payload import HistoryCursorPayload
from ci_coordinator.ci_economics.history_ports import HistoryAttemptNotFound, HistoryAttemptResult
from ci_coordinator.ci_economics.history_rechecks import HistoryRecheckHint
from ci_coordinator.ci_economics.history_scan import HistoryScanLane, RecentHistoryProgress
from ci_coordinator.ci_economics.ports import ProviderAttemptDeferred
from ci_coordinator.ci_economics.sources import ProviderRunCollectionSource
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.persistence.ci_history_analytics import TransactionalHistoryAnalyticsStore
from ci_coordinator.persistence.ci_history_gap_store import store_history_gap
from ci_coordinator.persistence.ci_history_state_store import (
    history_database_time,
    load_history_dataset,
    load_history_scan,
    write_history_scan,
)
from ci_coordinator.persistence.ci_history_statistics_store import store_history_statistics
from ci_coordinator.persistence.ci_history_unit_of_work import (
    PostgresHistoryUnitOfWork,
    PostgresPurposeUnitOfWork,
)
from ci_coordinator.persistence.connection import create_postgres_engine

from ._history_support import history_command, history_store
from .test_history_analytics import _finish_import, _job, _query, _read, _record, _report

pytestmark = pytest.mark.persistence

_DAYS = 70
_SCOPE = RepositoryScope(101, 202)


class _Provider:
    """A provider that lists every run but may lose or defer the read of an exact attempt."""

    def __init__(self, records: Collection[ArchivedAttemptStatistics]) -> None:
        self._records = {record.attempt.workflow_run_id: record for record in records}
        self.missing: Collection[int] = ()
        self.deferred: Collection[int] = ()

    async def allows_repository(self, scope: RepositoryScope) -> bool:
        return scope == _SCOPE

    async def discover_observation_page(
        self, scope: RepositoryScope, window: RunDiscoveryWindow, *, page_number: int
    ) -> ProviderObservationPage:
        listed = [
            record
            for record in self._records.values()
            if window.created_from <= record.run_created_at <= window.created_through
        ]
        return ProviderObservationPage(
            ProviderRunDiscoveryPage(
                scope,
                window,
                page_number,
                len(listed),
                tuple(
                    ProviderRunCollectionSource(
                        record.attempt.to_attempt(), record.run_created_at, "2026-03-10", "b" * 64
                    )
                    for record in listed
                ),
                "exhausted",
            ),
            tuple(record.workflow_id for record in listed),
        )

    async def load_history_attempt(
        self, cursor: HistoryAttemptCursor, *, run_created_at: datetime
    ) -> HistoryAttemptResult:
        if cursor.workflow_run_id in self.missing:
            return HistoryAttemptNotFound(cursor)
        if cursor.workflow_run_id in self.deferred:
            return ProviderAttemptDeferred("provider_unavailable")
        return self._records[cursor.workflow_run_id]


def _runs(
    *, workflow: int = 404, first_run: int = 1, busy_day: int | None = None
) -> tuple[ArchivedAttemptStatistics, ...]:
    """One run of three ten-minute jobs a day, or twenty such runs on the busy day."""
    return tuple(
        _record(
            first_run + 100 * day + index,
            workflow=workflow,
            created_at=at,
            jobs=tuple(_job(at, 600, job_id=job) for job in (1, 2, 3)),
        )
        for day in range(_DAYS)
        for index in range(20 if day == busy_day else 1)
        for at in (ARCHIVE_TIME + timedelta(days=day, hours=1, minutes=index),)
    )


def _collector(engine: AsyncEngine, provider: _Provider) -> CiHistoryCollectionService:
    return CiHistoryCollectionService(
        store=history_store(engine),
        discovery=provider,
        attempts=provider,
        repository_access=provider,
        worker_id="a" * 64,
        metrics=RuntimeMetrics(),
    )


async def _import_until(
    engine: AsyncEngine, service: CiHistoryCollectionService, until: datetime
) -> None:
    for _ in range(1000):
        assert await service.collect_next("backfill", asyncio.Event()) == "applied"
        async with engine.connect() as connection:
            scan = await load_history_scan(connection, _SCOPE)
        assert scan is not None
        if scan.checkpoint.cursor.window.created_from >= until:
            return
    raise AssertionError("the import did not pass the requested period")


def _default_query(**changes: object) -> AnalyticsQuery:
    return _query(created_until=ARCHIVE_TIME + timedelta(days=_DAYS), **changes)


async def _record_facts(
    engine: AsyncEngine, *facts: HistoryGap | HistoryRecheckGap | ArchivedAttemptStatistics
) -> None:
    async with PostgresHistoryUnitOfWork(engine) as transaction:
        connection = transaction.history_connection
        dataset = await load_history_dataset(connection, _SCOPE, locked=True)
        assert dataset is not None
        now = await history_database_time(connection)
        for fact in facts:
            if isinstance(fact, ArchivedAttemptStatistics):
                dataset, outcome = await store_history_statistics(
                    connection, dataset, fact, now=now
                )
                assert outcome in {"recorded", "refined", "conflict"}
            else:
                dataset, stored = await store_history_gap(connection, dataset, fact, now=now)
                assert stored == "recorded"
        await transaction.commit()


def test_forecast_waits_for_runs_that_collection_recorded_as_missing(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        provider = _Provider(_runs(busy_day=3))
        busy_runs = tuple(range(301, 321))
        provider.missing, provider.deferred = busy_runs[3:5], busy_runs[5:]
        service = _collector(engine, provider)
        query = _default_query()
        try:
            assert isinstance(
                await history_store(engine).configure_history(history_command()), HistoryConfigured
            )
            await _import_until(engine, service, query.created_until)
            report = await _report(engine, query)
            busy = report.buckets[3]
            assert busy.coverage == "complete_retained" and busy.attempts == 3
            assert busy.known_missing_jobs == 0
            assert report.forecast.reason == "incomplete_daily_coverage"

            provider.missing = provider.deferred = ()
            for _ in busy_runs[5:]:
                assert await service.collect_next("repair", asyncio.Event()) == "applied"
            assert await service.collect_next("repair", asyncio.Event()) == "none_due"
            assert (await _report(engine, query)).forecast.reason == "incomplete_daily_coverage"

            lost = [
                record
                for record in _runs(busy_day=3)
                if record.attempt.workflow_run_id in busy_runs[3:5]
            ]
            await _record_facts(engine, *lost)
            report = await _report(engine, query)
            assert report.buckets[3].attempts == 20
            assert report.forecast.status == "available"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_an_incomplete_imported_attempt_blocks_only_forecasts_that_include_it(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        at = ARCHIVE_TIME + timedelta(days=30, hours=2)
        jobs = tuple(_job(at, 600, job_id=job) for job in (1, 2, 3))
        complete = _record(100001, workflow=405, created_at=at, jobs=jobs)
        partial = ArchivedAttemptStatistics.model_validate(
            complete.model_copy(update={"population": "partial", "jobs": jobs[:1]})
        )
        service = _collector(engine, _Provider((*_runs(), partial)))
        query, other = _default_query(), _default_query(workflow_id=405)
        every = _default_query(workflow_id=None)
        next_day = ARCHIVE_TIME + timedelta(days=31)
        try:
            assert isinstance(
                await history_store(engine).configure_history(history_command()), HistoryConfigured
            )
            await _import_until(engine, service, query.created_until)
            store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
            assert (await _read(store, other)).collection_incomplete is True
            assert (await _report(engine, every)).forecast.reason == "incomplete_daily_coverage"

            forecast = (await _report(engine, query)).forecast
            assert forecast.status == "available"
            assert forecast.predicted_runner_ms == 7 * 3 * 600000
            for later in (query, every):
                later = later.model_copy(update={"created_from": next_day, "horizon_days": 1})
                assert (await _report(engine, later)).forecast.status == "available"

            await _record_facts(engine, complete)
            assert (await _read(store, other)).collection_incomplete is False
            assert (await _report(engine, every)).forecast.status == "available"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_forecast_waits_for_an_import_restarted_by_a_wider_selection(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = history_store(engine)
        every = history_command()
        one = every.configuration.model_copy(update={"workflow_ids": (404,)})
        query = _default_query(workflow_id=None)
        try:
            assert isinstance(
                await store.configure_history(every.model_copy(update={"configuration": one})),
                HistoryConfigured,
            )
            await _record_facts(engine, *_runs())
            await _finish_import(engine)
            narrow = (await _report(engine, query)).forecast
            assert narrow.status == "available"
            assert narrow.predicted_runner_ms == 7 * 3 * 600000

            wider = ConfigureHistory.model_validate(
                {
                    **every.model_dump(),
                    "expectedRevision": 1,
                    "initialCreatedFrom": None,
                    "operationId": "select-every-workflow",
                }
            )
            assert isinstance(await store.configure_history(wider), HistoryConfigured)
            restarted = await _report(engine, query)
            assert all(day.coverage == "complete_retained" for day in restarted.buckets)
            assert restarted.forecast.reason == "incomplete_daily_coverage"

            await _record_facts(engine, *_runs(workflow=405, first_run=100001))
            await _finish_import(engine)
            wide = (await _report(engine, query)).forecast
            assert wide.status == "available"
            assert wide.predicted_runner_ms == 2 * 7 * 3 * 600000
        finally:
            await engine.dispose()

    asyncio.run(scenario())


async def _incomplete(engine: AsyncEngine, **changes: object) -> bool:
    store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
    query = _query(
        created_from=ARCHIVE_TIME + timedelta(days=10),
        created_until=ARCHIVE_TIME + timedelta(days=20),
        **changes,
    )
    return (await _read(store, query)).collection_incomplete


async def _move_scan(
    engine: AsyncEngine,
    lane: HistoryScanLane,
    created_from: datetime,
    created_through: datetime,
    unread_from: datetime,
    *,
    completed_through: datetime | None = None,
) -> None:
    async with PostgresHistoryUnitOfWork(engine) as transaction:
        connection = transaction.history_connection
        prior = await load_history_scan(connection, _SCOPE, lane=lane, locked=True)
        assert prior is not None
        started = HistoryCursor.start(
            _SCOPE,
            created_from,
            created_through,
            cycle_started_at=prior.checkpoint.cursor.cycle_started_at,
        )
        window = RunDiscoveryWindow(unread_from, unread_from + timedelta(hours=1))
        await write_history_scan(
            connection,
            prior,
            replace(
                prior,
                revision=prior.revision + 1,
                checkpoint=HistoryCheckpoint(replace(started, window=window)),
                recent=None
                if lane == "backfill"
                else RecentHistoryProgress(ARCHIVE_TIME, completed_through),
            ),
        )
        await transaction.commit()


def test_collection_must_have_read_the_whole_requested_period(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        first, end = ARCHIVE_TIME + timedelta(days=10), ARCHIVE_TIME + timedelta(days=20)
        later, second = ARCHIVE_TIME + timedelta(days=90), timedelta(seconds=1)
        try:
            assert isinstance(
                await history_store(engine).configure_history(history_command()), HistoryConfigured
            )
            for imported_from, imported_through, unread_from, expected in (
                (first, later, end, False),
                (first, later, end - second, True),
                (first + second, later, end, True),
                (ARCHIVE_TIME, first - second, ARCHIVE_TIME, False),
                (ARCHIVE_TIME, first, ARCHIVE_TIME, True),
            ):
                await _move_scan(engine, "backfill", imported_from, imported_through, unread_from)
                assert await _incomplete(engine) is expected
            await _finish_import(engine)
            for completed_through, unread_from, expected in (
                (None, end, False),
                (None, end - second, True),
                (end, end - timedelta(minutes=5), False),
                (end - second, end - timedelta(minutes=5), True),
            ):
                await _move_scan(
                    engine,
                    "discovery",
                    ARCHIVE_TIME,
                    later,
                    unread_from,
                    completed_through=completed_through,
                )
                assert await _incomplete(engine) is expected
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def _run_gap(run: int, created_at: datetime, workflow: int = 404) -> HistoryRecheckGap:
    return recheck_gap(run).model_copy(
        update={"run_created_at": created_at, "workflow_id": workflow}
    )


def _import_gap(created_from: datetime, run: int | None = None) -> HistoryGap:
    cursor = HistoryCursor.start(
        _SCOPE,
        created_from,
        created_from + timedelta(days=1),
        cycle_started_at=created_from + timedelta(days=30),
    )
    return HistoryGap(
        schemaVersion="ci-economics-history-gap/v1",
        generation=1,
        configurationRevision=1,
        cursor=HistoryCursorPayload.model_validate(cursor.canonical_mapping()),
        reason="provider_truncated" if run is None else "provider_deferred",
        workflowRunId=run,
        runAttempt=None if run is None else 1,
    )


def test_a_gap_counts_until_its_exact_attempt_is_retained_complete(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        inside, outside = (ARCHIVE_TIME + timedelta(days=day) for day in (15, 25))
        try:
            assert isinstance(
                await history_store(engine).configure_history(history_command()), HistoryConfigured
            )
            await _finish_import(engine)
            await _record_facts(engine, _run_gap(1, outside), _import_gap(outside))
            assert await _incomplete(engine, workflow_id=None) is False

            await _record_facts(engine, _run_gap(2, inside, workflow=405))
            assert await _incomplete(engine) is False
            assert await _incomplete(engine, workflow_id=None) is True
            await _record_facts(engine, _record(2, workflow=405, created_at=inside))
            assert await _incomplete(engine, workflow_id=None) is False

            await _record_facts(engine, _import_gap(inside, run=3))
            assert await _incomplete(engine) is True
            await _record_facts(engine, _record(3, attempt=2, created_at=inside))
            assert await _incomplete(engine) is True
            partial = _record(3, created_at=inside).model_copy(
                update={"population": "partial", "provider_job_total": 2}
            )
            await _record_facts(engine, partial)
            assert await _incomplete(engine) is True
            await _record_facts(
                engine,
                _record(3, created_at=inside, jobs=(*partial.jobs, _job(inside, 60, job_id=2))),
            )
            assert await _incomplete(engine) is False

            await _record_facts(engine, _import_gap(inside))
            assert await _incomplete(engine) is True
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_a_retained_attempt_that_is_not_complete_counts_for_its_workflow_and_day(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        first, end = ARCHIVE_TIME + timedelta(days=10), ARCHIVE_TIME + timedelta(days=20)
        lost = {"population": "unavailable", "provider_job_total": None, "jobs": ()}
        try:
            assert isinstance(
                await history_store(engine).configure_history(history_command()), HistoryConfigured
            )
            await _finish_import(engine)
            for run, workflow, created_at, selected, every in (
                (1, 404, first - timedelta(seconds=1), False, False),
                (2, 404, end, False, False),
                (3, 405, first, False, True),
                (4, 404, first, True, True),
            ):
                await _record_facts(engine, _import_gap(created_at - timedelta(hours=12), run))
                assert await _incomplete(engine) is True
                record = _record(run, workflow=workflow, created_at=created_at)
                await _record_facts(engine, record.model_copy(update=lost))
                assert await _incomplete(engine) is selected
                assert await _incomplete(engine, workflow_id=None) is every
                await _record_facts(engine, record)
                assert await _incomplete(engine, workflow_id=None) is False

            contradiction = _record(4, created_at=first, jobs=(_job(first, 60),))
            await _record_facts(engine, contradiction)
            assert await _incomplete(engine) is True
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_a_run_waiting_for_its_recheck_counts_for_its_workflow_and_day(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = history_store(engine)
        inside, outside = (ARCHIVE_TIME + timedelta(days=day) for day in (15, 25))
        try:
            assert isinstance(await store.configure_history(history_command()), HistoryConfigured)
            await _finish_import(engine)
            for run, workflow, created_at, selected, every in (
                (1, 404, outside, False, False),
                (2, 405, inside, False, True),
                (3, 404, inside, True, True),
            ):
                hint = HistoryRecheckHint(
                    HistoryAttemptCursor(_SCOPE, run, 1), workflow, created_at, "recent"
                )
                assert await store.enqueue_recheck(hint) == "admitted"
                assert await _incomplete(engine) is selected
                assert await _incomplete(engine, workflow_id=None) is every
        finally:
            await engine.dispose()

    asyncio.run(scenario())

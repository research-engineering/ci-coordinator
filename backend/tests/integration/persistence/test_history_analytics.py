import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from ci_economics.archive_factories import ARCHIVE_TIME, archived_job, archived_statistics
from sqlalchemy import Text, cast, func, literal, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.sql.selectable import CTE, Select

from ci_coordinator.ci_economics.analytics_configuration import (
    ConfigurePurposeSettings,
    PurposeSettingsQuery,
    PurposeSettingsSaved,
    PurposeSettingsSnapshot,
)
from ci_coordinator.ci_economics.archive_analytics import summarize_archive
from ci_coordinator.ci_economics.archive_analytics_models import (
    AnalyticsQuery,
    AnalyticsRead,
    AnalyticsReport,
    AnalyticsSnapshot,
    AnalyticsUnavailable,
    PurposeEntry,
    PurposeMapping,
)
from ci_coordinator.ci_economics.archive_statistics import (
    ArchivedAttemptStatistics,
    ArchivedJobStatistics,
)
from ci_coordinator.ci_economics.discovery import RunDiscoveryWindow
from ci_coordinator.ci_economics.history_checkpoint import HistoryCheckpoint
from ci_coordinator.ci_economics.history_commands import HistoryConfigured
from ci_coordinator.ci_economics.ports import CiEconomicsStoreUnavailable
from ci_coordinator.persistence.analytics_purpose_store import (
    TransactionalPurposeSettingsStore,
    load_purpose_settings,
)
from ci_coordinator.persistence.ci_history_analytics import TransactionalHistoryAnalyticsStore
from ci_coordinator.persistence.ci_history_control_codec import encode_history_dataset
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
from ci_coordinator.persistence.schema import ci_history_datasets

from ._history_support import history_command, history_store

pytestmark = pytest.mark.persistence


def _query(**changes: object) -> AnalyticsQuery:
    return AnalyticsQuery.model_validate(
        {
            "installation_id": 101,
            "repository_id": 202,
            "generation": 1,
            "created_from": ARCHIVE_TIME,
            "created_until": ARCHIVE_TIME + timedelta(days=1),
            "workflow_id": 404,
            **changes,
        }
    )


async def _seed(engine: AsyncEngine, records: tuple[ArchivedAttemptStatistics, ...]) -> None:
    command = history_command()
    if records:
        command = type(command).model_validate(
            command.model_copy(
                update={
                    "installation_id": records[0].attempt.installation_id,
                    "repository_id": records[0].attempt.repository_id,
                }
            )
        )
    assert isinstance(await history_store(engine).configure_history(command), HistoryConfigured)
    async with PostgresHistoryUnitOfWork(engine) as transaction:
        connection = transaction.history_connection
        dataset = await load_history_dataset(connection, command.scope)
        assert dataset is not None
        now = await history_database_time(connection)
        for record in records:
            dataset, outcome = await store_history_statistics(connection, dataset, record, now=now)
            assert outcome in {"recorded", "conflict"}
        await transaction.commit()


def _record(
    run: int,
    *,
    attempt: int = 1,
    workflow: int = 404,
    repository: int = 202,
    jobs: tuple[object, ...] | None = None,
    created_at: datetime = ARCHIVE_TIME,
    event: str = "pull_request",
    blob: str | None = None,
) -> ArchivedAttemptStatistics:
    source = archived_statistics()
    return ArchivedAttemptStatistics.model_validate(
        source.model_copy(
            update={
                "attempt": source.attempt.model_copy(
                    update={
                        "workflow_run_id": run,
                        "run_attempt": attempt,
                        "repository_id": repository,
                    }
                ),
                "workflow_id": workflow,
                "run_created_at": created_at,
                "event": event,
                "workflow_blob_sha": blob,
                **(
                    {}
                    if jobs is None
                    else {
                        "jobs": jobs,
                        "provider_job_total": len(jobs),
                    }
                ),
            }
        )
    )


def _job(
    queued_at: datetime, seconds: int, *, job_id: int = 1, wait: int = 5, **changes: object
) -> ArchivedJobStatistics:
    started_at = queued_at + timedelta(seconds=wait)
    return ArchivedJobStatistics.model_validate(
        archived_job(job_id).model_copy(
            update={
                "created_at": queued_at,
                "started_at": started_at,
                "completed_at": started_at + timedelta(seconds=seconds),
                **changes,
            }
        )
    )


def _skipped_job(created_at: datetime, *, job_id: int = 1, seconds: int = 0) -> object:
    return _job(created_at, seconds, job_id=job_id, wait=0, conclusion="skipped")


def _daily_runs(days: tuple[tuple[int | None, ...], ...]) -> tuple[ArchivedAttemptStatistics, ...]:
    """One run per value: the seconds its only job took, or None when that job was skipped."""
    return tuple(
        _record(
            1000 * day + index + 1,
            created_at=at,
            jobs=(_skipped_job(at) if seconds is None else _job(at, seconds),),
        )
        for day, runs in enumerate(days)
        for index, seconds in enumerate(runs)
        for at in (ARCHIVE_TIME + timedelta(days=day, hours=index),)
    )


async def _read(store: TransactionalHistoryAnalyticsStore, query: AnalyticsQuery) -> AnalyticsRead:
    result = await store.read_analytics(query)
    assert type(result) is AnalyticsRead
    return result


async def _snapshot(
    store: TransactionalHistoryAnalyticsStore,
    query: AnalyticsQuery,
    mapping: PurposeMapping | None = None,
) -> AnalyticsSnapshot:
    result = await store.read_analytics(query, mapping)
    assert type(result) is AnalyticsRead
    return result.snapshot


async def _report(engine: AsyncEngine, query: AnalyticsQuery) -> AnalyticsReport:
    result = await _read(
        TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine)), query
    )
    return summarize_archive(result.snapshot, collection_incomplete=result.collection_incomplete)


async def _finish_import(engine: AsyncEngine) -> None:
    async with PostgresHistoryUnitOfWork(engine) as transaction:
        connection = transaction.history_connection
        prior = await load_history_scan(connection, _query().scope, locked=True)
        assert prior is not None
        cursor = prior.checkpoint.cursor
        last = RunDiscoveryWindow(
            cursor.created_through - timedelta(days=1), cursor.created_through
        )
        await write_history_scan(
            connection,
            prior,
            replace(
                prior,
                revision=prior.revision + 1,
                checkpoint=HistoryCheckpoint(replace(cursor, window=last), complete=True),
            ),
        )
        await transaction.commit()


async def _analyze(
    engine: AsyncEngine, records: tuple[ArchivedAttemptStatistics, ...], days: int, **query: object
) -> AnalyticsReport:
    await _seed(engine, records)
    await _finish_import(engine)
    return await _report(
        engine, _query(created_until=ARCHIVE_TIME + timedelta(days=days), horizon_days=1, **query)
    )


def test_sql_aggregates_exact_scope_workflow_reruns_and_literal_job_names(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
        try:
            await _seed(
                engine,
                (
                    _record(
                        1,
                        jobs=(
                            archived_job(1),
                            archived_job(2).model_copy(update={"name": "Build"}),
                        ),
                    ),
                    _record(1, attempt=2),
                    _record(2, workflow=405),
                ),
            )
            await _seed(engine, (_record(1, repository=203),))
            selected = await _snapshot(store, _query(job_name="Lint"), None)
            report = summarize_archive(selected)
            assert report.runs == 1 and report.attempts == 2
            assert report.buckets[0].selected.jobs == 2
            assert report.buckets[0].observed_runner_ms == 120000
            assert report.buckets[0].observed_queue_ms == 120000
            assert report.cohort.unknown_workflow_attempts == 2
            case_sensitive = await _snapshot(store, _query(job_name="lint"), None)
            assert case_sensitive.buckets[0].selected.jobs == 0
            assert case_sensitive.buckets[0].observed_runner_ms is None
            assert await store.read_analytics(_query(generation=2), None) == AnalyticsUnavailable(
                reason="generation_changed"
            )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_native_mixed_purpose_is_counted_once_and_arbitrary_lint_names_stay_unknown(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
        command = ConfigurePurposeSettings(
            installation_id=101,
            repository_id=202,
            generation=1,
            expected_revision=0,
            operation_id="mixed-purpose-settings",
            actor="operator-1",
            entries=(PurposeEntry(workflow_id=404, job_name="Mixed", purposes=("lint", "build")),),
        )
        try:
            await _seed(
                engine,
                (
                    _record(
                        1,
                        jobs=(
                            archived_job(1).model_copy(update={"name": "Mixed"}),
                            archived_job(2),
                        ),
                    ),
                ),
            )
            configured = await TransactionalPurposeSettingsStore(
                lambda: PostgresPurposeUnitOfWork(engine)
            ).configure_settings(command)
            assert isinstance(configured, PurposeSettingsSaved)
            mapping = configured.snapshot.mapping
            assert mapping is not None
            lint = await _snapshot(store, _query(purpose="lint"), None)
            assert lint.buckets[0].selected.jobs == lint.buckets[0].selected.mixed_jobs == 1
            assert lint.buckets[0].observed_runner_ms == 60000
            unknown = await _snapshot(store, _query(purpose="unknown"), None)
            assert (
                unknown.buckets[0].selected.jobs
                == unknown.buckets[0].selected.unknown_purpose_jobs
                == 1
            )
            assert summarize_archive(lint).mapping_digest == mapping.digest
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_native_null_reversed_and_partial_timestamps_preserve_independent_sample_counts(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
        jobs = (
            archived_job(1),
            archived_job(2).model_copy(update={"created_at": None, "conclusion": "failure"}),
            archived_job(3).model_copy(update={"completed_at": None, "conclusion": "cancelled"}),
            archived_job(4).model_copy(update={"started_at": ARCHIVE_TIME - timedelta(seconds=1)}),
            archived_job(5).model_copy(update={"started_at": None}),
        )
        try:
            await _seed(engine, (_record(1, jobs=jobs),))
            snapshot = await _snapshot(store, _query(), None)
            selected = snapshot.buckets[0].selected
            assert selected.jobs == 5 and selected.failures == selected.cancellations == 1
            assert selected.duration_samples == selected.queue_samples == 2
            assert selected.missing_duration == selected.missing_queue == 2
            assert selected.inconsistent_timings == 1
            assert selected.runner_ms == selected.queue_ms == 120000
            assert summarize_archive(snapshot).forecast.reason == "incomplete_daily_coverage"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


_MIXED = (600, 600, 600, None, None, None)


@pytest.mark.parametrize(
    "days,status,states",
    (
        pytest.param((_MIXED,) * 7 + ((600,) * 6,) * 3, "clear", (), id="skipping-stops"),
        pytest.param(((600,) * 6,) * 7 + (_MIXED,) * 3, "clear", (), id="skipping-starts"),
        pytest.param(
            ((600,) * 3,) * 7 + ((900,) * 3,) * 3 + ((None,) * 3,) * 3,
            "unavailable",
            ("observed_slowdown",),
            id="skipped-days-do-not-prove-recovery",
        ),
        pytest.param(
            ((600,) * 6,) * 7 + ((900, 900, 900, None, None, None),) * 3,
            "observed_slowdown",
            ("observed_slowdown",),
            id="slowdown-beside-skipped-runs",
        ),
    ),
)
def test_skipped_jobs_supply_no_duration_or_queue_sample(
    runtime_postgres_database_url: str,
    days: tuple[tuple[int | None, ...], ...],
    status: str,
    states: tuple[str, ...],
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            report = await _analyze(engine, _daily_runs(days), len(days), job_name="Lint")
            assert report.degradation.status == status
            assert tuple(event.state for event in report.degradation.events) == states
            assert report.degradation.baseline_mean_ms == 600000
            for runs, bucket in zip(days, report.buckets, strict=True):
                executed = [seconds for seconds in runs if seconds is not None]
                assert bucket.attempts == len(runs)
                assert bucket.matching_attempts == bucket.selected.jobs == len(executed)
                assert bucket.selected.duration_samples == len(executed)
                assert bucket.observed_runner_ms == (sum(executed) * 1000 if executed else None)
                assert bucket.observed_queue_ms == (len(executed) * 5000 if executed else None)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "extra,reason,jobs,duration_samples,inconsistent",
    (
        pytest.param("skipped-reversed", None, 3, 3, 0, id="reversed-skipped-job"),
        pytest.param("carried-over", None, 3, 3, 0, id="job-carried-over-by-a-rerun"),
        pytest.param("never-assigned", None, 3, 3, 0, id="cancelled-before-a-runner"),
        pytest.param("cancelled-running", None, 4, 4, 0, id="cancelled-on-a-runner"),
        pytest.param("unassigned-failure", None, 4, 4, 0, id="failed-without-a-runner-identity"),
        pytest.param("zero-length", None, 4, 4, 0, id="executed-zero-length-job"),
        pytest.param("reversed", "incomplete_daily_coverage", 4, 3, 1, id="executed-reversed-job"),
        pytest.param("unfinished", "incomplete_daily_coverage", 4, 3, 0, id="unknown-completion"),
        pytest.param("uncreated", None, 4, 4, 0, id="unknown-creation"),
    ),
)
def test_only_jobs_executed_in_their_attempt_are_selected(
    runtime_postgres_database_url: str,
    extra: str,
    reason: str | None,
    jobs: int,
    duration_samples: int,
    inconsistent: int,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        at = ARCHIVE_TIME + timedelta(days=10)
        second = {
            "skipped-reversed": _skipped_job(at, job_id=2, seconds=-1),
            "carried-over": _job(at - timedelta(hours=1), 60, job_id=2, created_at=at),
            "never-assigned": _job(
                at, 3600, job_id=2, conclusion="cancelled", runner_id=None, runner_group_id=None
            ),
            "cancelled-running": _job(at, 60, job_id=2, conclusion="cancelled"),
            "unassigned-failure": _job(
                at, 60, job_id=2, conclusion="failure", runner_id=None, runner_group_id=None
            ),
            "zero-length": _job(at, 0, job_id=2),
            "reversed": _job(at, -3, job_id=2),
            "unfinished": _job(at, 60, job_id=2, completed_at=None),
            "uncreated": _job(at, 60, job_id=2, created_at=None),
        }[extra]
        records = list(_daily_runs(((60, 60, 60),) * 22))
        assert records[30].run_created_at == at
        records[30] = _record(10001, created_at=at, jobs=(_job(at, 60), second))
        try:
            report = await _analyze(engine, tuple(records), 22)
            selected = report.buckets[10].selected
            assert selected.jobs == jobs
            assert selected.duration_samples == duration_samples
            assert selected.inconsistent_timings == inconsistent
            assert report.forecast.status == ("available" if reason is None else "unavailable")
            if reason is not None:
                assert report.forecast.reason == reason
        finally:
            await engine.dispose()

    asyncio.run(scenario())


_PUSH, _PULL, _OTHER = ("push", "a" * 40), ("pull_request", "a" * 40), ("push", "b" * 40)


@pytest.mark.parametrize(
    "first_half,second_half,changed,stable",
    (
        pytest.param((("push", None),), (("push", None),), False, False, id="unknown-version"),
        pytest.param(
            (("push", None), ("pull_request", None)),
            (("push", None), ("pull_request", None)),
            False,
            False,
            id="steady-mix-unknown-version",
        ),
        pytest.param((_PUSH,), (_PUSH,), False, True, id="one-event"),
        pytest.param((_PUSH, _PULL), (_PUSH, _PULL), False, False, id="steady-mix"),
        pytest.param((_PUSH,), (_PUSH, _PULL), True, False, id="event-appears"),
        pytest.param((_PUSH, _PULL), (_PUSH,), True, False, id="event-disappears"),
        pytest.param((_PUSH,), (_PULL,), True, False, id="event-replaced"),
        pytest.param((_PUSH, _OTHER), (_PUSH, _OTHER), True, False, id="two-versions"),
    ),
)
def test_only_a_changed_definition_or_event_set_blocks_the_forecast(
    runtime_postgres_database_url: str,
    first_half: tuple[tuple[str, str | None], ...],
    second_half: tuple[tuple[str, str | None], ...],
    changed: bool,
    stable: bool,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        runs = tuple(
            _record(
                100 * day + index + 1,
                created_at=at,
                event=event,
                blob=blob,
                jobs=tuple(_job(at, 600, job_id=job) for job in (1, 2, 3)),
            )
            for day in range(22)
            for index, (event, blob) in enumerate(first_half if day < 11 else second_half)
            for at in (ARCHIVE_TIME + timedelta(days=day, hours=index),)
        )
        elsewhere = _record(100000, workflow=405, created_at=ARCHIVE_TIME, event="schedule")
        try:
            report = await _analyze(engine, (*runs, elsewhere), 22, job_name="Lint")
            assert report.cohort.observed_definition_changes is changed
            assert report.cohort.definition_stable is report.cohort.compatible is stable
            if changed:
                assert report.forecast.reason == "incompatible_cohort"
            else:
                assert report.forecast.status == "available"
            every = await _report(
                engine, report.query.model_copy(update={"workflow_id": None, "job_name": None})
            )
            assert every.cohort.observed_definition_changes is changed
            assert every.forecast.status == report.forecast.status
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_conflict_and_partial_population_are_not_complete_analytic_evidence(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
        original = _record(1)
        conflicting = _record(
            1, jobs=(archived_job().model_copy(update={"conclusion": "failure"}),)
        )
        partial = _record(2).model_copy(update={"population": "partial", "provider_job_total": 3})
        try:
            await _seed(engine, (original, conflicting, partial))
            snapshot = await _snapshot(store, _query(), None)
            bucket = snapshot.buckets[0]
            assert bucket.coverage == "partial" and bucket.conflict_attempts == 1
            assert bucket.partial_attempts == 1 and bucket.known_missing_jobs == 2
            assert bucket.conflict_excluded_jobs == 1 and bucket.selected.jobs == 1
            assert bucket.observed_runner_ms == 60000
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("limit_name", ["MAX_ANALYTICS_ATTEMPTS", "MAX_ANALYTICS_JOBS"])
def test_sql_limit_overflow_does_not_execute_the_daily_projection(
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
) -> None:
    import ci_coordinator.persistence.ci_history_analytics as adapter
    import ci_coordinator.persistence.ci_history_analytics_queries as queries
    import ci_coordinator.persistence.ci_history_analytics_snapshot as snapshot

    def guarded_daily(
        query: AnalyticsQuery, mapping: PurposeMapping | None, attempts: CTE
    ) -> Select[tuple[object, ...]]:
        execution_time_zero = func.random(0, 0)
        return queries.analytics_daily(query, mapping, attempts).add_columns(
            (literal(1) / execution_time_zero).label("must_not_execute")
        )

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
        try:
            await _seed(engine, (_record(1), _record(2)))
            with monkeypatch.context() as patch:
                for module in (adapter, queries, snapshot):
                    patch.setattr(module, limit_name, 2)
                boundary = await _snapshot(store, _query())
                assert boundary.attempts == boundary.buckets[0].selected.jobs == 2
                for module in (adapter, queries, snapshot):
                    patch.setattr(module, limit_name, 1)
                # noinspection PyUnresolvedReferences
                patch.setattr(snapshot, "analytics_daily", guarded_daily)
                assert await store.read_analytics(_query(), None) == AnalyticsUnavailable(
                    reason="query_budget_exceeded"
                )
                patch.setattr(snapshot, limit_name, 2)
                with pytest.raises(CiEconomicsStoreUnavailable) as failure:
                    await store.read_analytics(_query())
                assert isinstance(failure.value.__cause__, DBAPIError)
                assert getattr(failure.value.__cause__.orig, "sqlstate", None) == "22012"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_statement_timeout_reports_the_query_budget_instead_of_an_outage(
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ci_coordinator.persistence.ci_history_analytics as adapter
    import ci_coordinator.persistence.ci_history_analytics_snapshot as snapshot

    async def shortened(
        connection: AsyncConnection, query: PurposeSettingsQuery
    ) -> PurposeSettingsSnapshot:
        setting = select(func.current_setting("statement_timeout"))
        assert await connection.scalar(setting) == "5s"
        await connection.execute(select(func.set_config("statement_timeout", "200", True)))
        return await load_purpose_settings(connection, query)

    def slow(query: AnalyticsQuery, mapping: PurposeMapping | None) -> Select[tuple[object, ...]]:
        rows = snapshot.analytics_snapshot_rows(query, mapping)
        return rows.add_columns(cast(func.pg_sleep(30), Text).label("slow"))

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
        try:
            await _seed(engine, (_record(1),))
            with monkeypatch.context() as patch:
                # noinspection PyUnresolvedReferences
                patch.setattr(adapter, "load_purpose_settings", shortened)
                # noinspection PyUnresolvedReferences
                patch.setattr(adapter, "analytics_snapshot_rows", slow)
                assert await store.read_analytics(_query()) == AnalyticsUnavailable(
                    reason="query_budget_exceeded"
                )
            recovered = await store.read_analytics(_query())
            assert not isinstance(recovered, AnalyticsUnavailable)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("fence", ["generation", "state"])
def test_statement_rejects_generation_or_state_changed_after_preparation(
    runtime_postgres_database_url: str,
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    fence: str,
) -> None:
    import ci_coordinator.persistence.ci_history_analytics as adapter

    async def scenario() -> None:
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)

        async def interleave(
            connection: AsyncConnection, query: PurposeSettingsQuery
        ) -> PurposeSettingsSnapshot:
            settings = await load_purpose_settings(connection, query)
            async with admin.begin() as writer:
                current = await load_history_dataset(writer, query.scope)
                assert current is not None
                successor = (
                    replace(current, generation=current.generation + 1)
                    if fence == "generation"
                    else replace(
                        current,
                        state="erasing",
                        configuration=current.configuration.model_copy(update={"enabled": False}),
                    )
                )
                await writer.execute(
                    update(ci_history_datasets).values(**encode_history_dataset(successor))
                )
            return settings

        try:
            await _seed(runtime, (_record(1),))
            # noinspection PyUnresolvedReferences
            monkeypatch.setattr(adapter, "load_purpose_settings", interleave)
            result = await TransactionalHistoryAnalyticsStore(
                lambda: PostgresPurposeUnitOfWork(runtime)
            ).read_analytics(_query())
            assert result == AnalyticsUnavailable(
                reason="generation_changed" if fence == "generation" else "dataset_unavailable"
            )
            async with admin.connect() as connection:
                current = await load_history_dataset(connection, _query().scope)
                assert current is not None
                assert current.generation == (2 if fence == "generation" else 1)
                assert current.state == ("active" if fence == "generation" else "erasing")
        finally:
            await runtime.dispose()
            await admin.dispose()

    asyncio.run(scenario())


def test_append_between_preparation_and_read_preserves_a_coherent_current_snapshot(
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ci_coordinator.persistence.ci_history_analytics as adapter

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))

        async def interleaved_read(
            connection: AsyncConnection,
            query: PurposeSettingsQuery,
        ) -> PurposeSettingsSnapshot:
            settings = await load_purpose_settings(connection, query)
            async with PostgresHistoryUnitOfWork(engine) as writer:
                current = await load_history_dataset(writer.history_connection, query.scope)
                assert current is not None
                now = await history_database_time(writer.history_connection)
                _, outcome = await store_history_statistics(
                    writer.history_connection, current, _record(2), now=now
                )
                assert outcome == "recorded"
                await writer.commit()
            return settings

        try:
            await _seed(engine, (_record(1),))
            # noinspection PyUnresolvedReferences
            monkeypatch.setattr(adapter, "load_purpose_settings", interleaved_read)
            result = await _snapshot(store, _query(), None)
            assert result.attempts == result.runs == result.buckets[0].selected.jobs == 2
            async with engine.connect() as connection:
                current = await load_history_dataset(connection, _query().scope)
                assert current is not None
                assert result.data_revision == current.data_revision
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_commit_after_statement_does_not_mix_snapshot_metadata_and_aggregates(
    runtime_postgres_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.engine import CursorResult
    from sqlalchemy.sql import Executable
    from sqlalchemy.sql.selectable import Select

    original_execute = AsyncConnection.execute

    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = TransactionalHistoryAnalyticsStore(lambda: PostgresPurposeUnitOfWork(engine))
        statements = 0

        async def execute_then_append(
            connection: AsyncConnection, statement: Executable, *args: Any, **kwargs: Any
        ) -> CursorResult[Any]:
            nonlocal statements
            result = await original_execute(connection, statement, *args, **kwargs)
            if isinstance(statement, Select) and "scoped_job_count" in statement.selected_columns:
                statements += 1
                async with PostgresHistoryUnitOfWork(engine) as writer:
                    current = await load_history_dataset(writer.history_connection, _query().scope)
                    assert current is not None
                    now = await history_database_time(writer.history_connection)
                    _, outcome = await store_history_statistics(
                        writer.history_connection, current, _record(2), now=now
                    )
                    assert outcome == "recorded"
                    await writer.commit()
            return result

        try:
            await _seed(engine, (_record(1),))
            monkeypatch.setattr(AsyncConnection, "execute", execute_then_append)
            result = await _snapshot(store, _query())
            assert statements == 1
            assert result.attempts == result.runs == result.buckets[0].selected.jobs == 1
            async with engine.connect() as connection:
                current = await load_history_dataset(connection, _query().scope)
                assert current is not None and current.usage.attempts == 2
                assert current.data_revision == result.data_revision + 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())

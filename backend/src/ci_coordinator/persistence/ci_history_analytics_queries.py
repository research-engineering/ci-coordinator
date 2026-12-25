from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Table,
    and_,
    case,
    cast,
    false,
    func,
    not_,
    or_,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CTE, Select, Subquery

from ci_coordinator.ci_economics.archive_analytics_models import (
    MAX_ANALYTICS_ATTEMPTS,
    MAX_ANALYTICS_JOBS,
    AnalyticsQuery,
    JobAggregate,
    PurposeMapping,
)
from ci_coordinator.persistence._schema_ci_history_archive import (
    ci_history_attempts,
    ci_history_jobs,
)
from ci_coordinator.persistence._schema_ci_history_control import (
    ci_history_gaps,
    ci_history_rechecks,
    ci_history_scans,
)
from ci_coordinator.persistence.ci_history_state_store import history_scope_predicate


def analytics_attempts(query: AnalyticsQuery) -> CTE:
    """Select the attempts of one query; every aggregate of a statement shares this one scan."""
    table = ci_history_attempts
    header = _canonical_json(table.c.header_canonical)
    statement = select(
        table.c.installation_id,
        table.c.repository_id,
        table.c.generation,
        table.c.workflow_run_id,
        table.c.run_attempt,
        table.c.workflow_id,
        table.c.head_sha,
        table.c.run_created_at,
        table.c.job_count,
        case((table.c.has_conflict, "conflict"), else_=header["population"].astext).label(
            "population"
        ),
        cast(header["providerJobTotal"].astext, BigInteger).label("provider_job_total"),
        header["workflowBlobSha"].astext.label("workflow_blob_sha"),
        header["event"].astext.label("event"),
    ).where(
        history_scope_predicate(table, query.scope),
        table.c.generation == query.generation,
        table.c.run_created_at >= query.created_from,
        table.c.run_created_at < query.created_until,
    )
    if query.workflow_id is not None:
        statement = statement.where(table.c.workflow_id == query.workflow_id)
    return (
        statement.order_by(table.c.run_created_at, table.c.workflow_run_id, table.c.run_attempt)
        .limit(MAX_ANALYTICS_ATTEMPTS + 1)
        .cte("analytics_attempts")
    )


def analytics_population(attempts: CTE) -> Select[tuple[int, int, int, int, int, int]]:
    return select(
        func.count().label("attempts"),
        func.count(func.distinct(attempts.c.workflow_run_id)).label("runs"),
        cast(func.coalesce(func.sum(attempts.c.job_count), 0), BigInteger).label("archived_jobs"),
        func.count().filter(attempts.c.workflow_blob_sha.is_(None)).label("unknown_versions"),
        func.count(func.distinct(tuple_(attempts.c.workflow_id, attempts.c.workflow_blob_sha)))
        .filter(attempts.c.workflow_blob_sha.is_not(None))
        .label("known_versions"),
        func.count(func.distinct(attempts.c.event)).label("events"),
    ).select_from(attempts)


def analytics_definitions(query: AnalyticsQuery, attempts: CTE) -> Select[tuple[int, int]]:
    """Count workflows with several definitions and those whose definition changed in the period.

    Several triggers that occur in both halves of the period are one steady workload, not a change.
    """
    middle = query.created_from + (query.created_until - query.created_from) / 2
    versions = func.count(func.distinct(attempts.c.workflow_blob_sha))
    events = func.count(func.distinct(attempts.c.event))
    workflows = (
        select(
            (versions > 1).label("reversioned"),
            (events > 1).label("several_events"),
            or_(
                events.filter(attempts.c.run_created_at < middle) < events,
                events.filter(attempts.c.run_created_at >= middle) < events,
            ).label("one_sided_event"),
        )
        .group_by(attempts.c.workflow_id)
        .subquery()
    )
    several, one_sided = workflows.c.several_events, workflows.c.one_sided_event
    return select(
        func.count().filter(or_(workflows.c.reversioned, several)).label("mixed_definitions"),
        func.count()
        .filter(or_(workflows.c.reversioned, and_(several, one_sided)))
        .label("definition_changes"),
    ).select_from(workflows)


def analytics_collection_incomplete(query: AnalyticsQuery) -> ColumnElement[bool]:
    """Whether the archive's own records show that runs of the requested period are missing.

    Gap rows are never deleted, so a gap counts only until its exact attempt is retained complete.
    A gap of the original import names just its provider window, so it counts for every workflow
    until its attempt is retained; an incomplete attempt counts only where the query selects it.
    """
    scan = _canonical_json(ci_history_scans.c.state_canonical)
    cursor = scan["checkpoint"]["cursor"]
    unread_from = _json_instant(cursor["windowFrom"])
    imported = _recorded(
        ci_history_scans,
        query,
        ci_history_scans.c.lane == "backfill",
        _json_instant(cursor["createdFrom"]) <= query.created_from,
        or_(
            ci_history_scans.c.traversal_complete,
            unread_from >= query.created_until,
            _json_instant(cursor["createdThrough"]) < query.created_from,
        ),
    )
    discovered = _recorded(
        ci_history_scans,
        query,
        ci_history_scans.c.lane == "discovery",
        func.greatest(unread_from, _json_instant(scan["recent"]["completedThrough"]))
        >= query.created_until,
    )
    gap = _canonical_json(ci_history_gaps.c.gap_canonical)
    attempts = ci_history_attempts.c
    settled = _recorded(
        ci_history_attempts,
        query,
        attempts.workflow_run_id == cast(gap["workflowRunId"].astext, BigInteger),
        attempts.run_attempt == cast(gap["runAttempt"].astext, BigInteger),
        or_(
            and_(
                attempts.has_conflict.is_(False),
                _canonical_json(attempts.header_canonical)["population"].astext == "complete",
            ),
            attempts.run_created_at < query.created_from,
            attempts.run_created_at >= query.created_until,
            *(() if query.workflow_id is None else (attempts.workflow_id != query.workflow_id,)),
        ),
    )
    unresolved_gap = _recorded(
        ci_history_gaps,
        query,
        or_(
            _created_in_period(gap, query),
            and_(
                _json_instant(gap["cursor"]["windowFrom"]) < query.created_until,
                _json_instant(gap["cursor"]["windowThrough"]) >= query.created_from,
            ),
        ),
        *(
            ()
            if query.workflow_id is None
            else (
                func.coalesce(cast(gap["workflowId"].astext, BigInteger), query.workflow_id)
                == query.workflow_id,
            )
        ),
        not_(settled),
    )
    pending = _recorded(
        ci_history_rechecks,
        query,
        _created_in_period(_canonical_json(ci_history_rechecks.c.state_canonical), query),
        *(
            ()
            if query.workflow_id is None
            else (ci_history_rechecks.c.workflow_id == query.workflow_id,)
        ),
    )
    return or_(not_(imported), not_(discovered), unresolved_gap, pending)


def analytics_daily(
    query: AnalyticsQuery, mapping: PurposeMapping | None, attempts: CTE
) -> Select[tuple[object, ...]]:
    totals = analytics_job_aggregates(query, mapping, attempts).subquery("job_totals")
    population = attempts.c.population
    admitted = population != "conflict"
    day = func.date_trunc("day", attempts.c.run_created_at, "UTC")
    selected_jobs = func.coalesce(totals.c.jobs, 0)

    def total(value: ColumnElement[object], name: str) -> ColumnElement[int]:
        return cast(func.coalesce(func.sum(value), 0), BigInteger).label(name)

    return (
        select(
            day.label("day"),
            func.count().label("attempts"),
            func.count(func.distinct(attempts.c.workflow_run_id)).label("runs"),
            func.count().filter(selected_jobs > 0).label("matching_attempts"),
            *(
                func.count().filter(population == value).label(f"{value}_attempts")
                for value in ("complete", "partial", "unavailable", "conflict")
            ),
            total(
                case(
                    (
                        admitted,
                        func.coalesce(attempts.c.provider_job_total - attempts.c.job_count, 0),
                    ),
                    else_=0,
                ),
                "known_missing_jobs",
            ),
            func.count()
            .filter(or_(population == "conflict", attempts.c.provider_job_total.is_(None)))
            .label("unknown_population_attempts"),
            total(case((admitted, 0), else_=selected_jobs), "conflict_excluded_jobs"),
            *(
                total(case((admitted, func.coalesce(totals.c[name], 0)), else_=0), name)
                for name in JobAggregate.model_fields
            ),
        )
        .select_from(
            attempts.outerjoin(
                totals,
                and_(
                    attempts.c.workflow_run_id == totals.c.workflow_run_id,
                    attempts.c.run_attempt == totals.c.run_attempt,
                ),
            )
        )
        .group_by(day)
        .order_by(day)
        .limit(367)
    )


def analytics_job_count(attempts: CTE) -> Select[tuple[int]]:
    jobs = ci_history_jobs
    bounded = (
        select(jobs.c.provider_job_id)
        .select_from(attempts.join(jobs, _job_join(attempts)))
        .limit(MAX_ANALYTICS_JOBS + 1)
        .subquery()
    )
    return select(func.count()).select_from(bounded)


def analytics_job_aggregates(
    query: AnalyticsQuery, mapping: PurposeMapping | None, attempts: CTE
) -> Select[tuple[object, ...]]:
    raw_jobs = ci_history_jobs
    jobs = (
        select(
            raw_jobs.c.workflow_run_id,
            raw_jobs.c.run_attempt,
            raw_jobs.c.name,
            raw_jobs.c.conclusion,
            raw_jobs.c.created_at,
            raw_jobs.c.started_at,
            raw_jobs.c.completed_at,
            raw_jobs.c.cancelled_before_runner,
            attempts.c.workflow_id,
        )
        .select_from(attempts.join(raw_jobs, _job_join(attempts)))
        .limit(MAX_ANALYTICS_JOBS + 1)
        .subquery("bounded_analytics_jobs")
    )
    created, started, completed = jobs.c.created_at, jobs.c.started_at, jobs.c.completed_at
    # A skipped job and a job cancelled before it got a runner never ran. A partial rerun repeats
    # earlier jobs with their old times, so they complete before the new attempt creates them.
    # Unknown times stay selected.
    executed = and_(
        jobs.c.conclusion != "skipped",
        not_(jobs.c.cancelled_before_runner),
        or_(created.is_(None), completed.is_(None), created <= completed),
    )
    inconsistent = or_(
        and_(created.is_not(None), started.is_not(None), created > started),
        and_(started.is_not(None), completed.is_not(None), started > completed),
    )
    consistent = not_(inconsistent)
    duration = and_(consistent, started.is_not(None), completed.is_not(None))
    queue = and_(consistent, created.is_not(None), started.is_not(None))
    unknown, mixed, purpose_selected = _purpose_predicates(query, mapping, jobs)

    def count(predicate: ColumnElement[bool], name: str) -> ColumnElement[int]:
        return func.count().filter(predicate).label(name)

    def interval_sum(
        predicate: ColumnElement[bool],
        end: ColumnElement[object],
        start: ColumnElement[object],
        name: str,
    ) -> ColumnElement[int]:
        milliseconds = func.floor(func.extract("epoch", end - start) * 1000)
        return cast(
            func.coalesce(func.sum(case((predicate, milliseconds), else_=0)), 0), BigInteger
        ).label(name)

    statement = (
        select(
            jobs.c.workflow_run_id,
            jobs.c.run_attempt,
            func.count().label("jobs"),
            count(jobs.c.conclusion.in_(("failure", "timed_out", "startup_failure")), "failures"),
            count(jobs.c.conclusion == "cancelled", "cancellations"),
            count(duration, "duration_samples"),
            count(queue, "queue_samples"),
            interval_sum(duration, completed, started, "runner_ms"),
            interval_sum(queue, started, created, "queue_ms"),
            count(inconsistent, "inconsistent_timings"),
            count(
                and_(consistent, or_(started.is_(None), completed.is_(None))), "missing_duration"
            ),
            count(and_(consistent, or_(created.is_(None), started.is_(None))), "missing_queue"),
            count(mixed, "mixed_jobs"),
            count(unknown, "unknown_purpose_jobs"),
        )
        .select_from(jobs)
        .where(purpose_selected, executed)
    )
    if query.job_name is not None:
        statement = statement.where(jobs.c.name == query.job_name)
    return (
        statement.group_by(jobs.c.workflow_run_id, jobs.c.run_attempt)
        .order_by(jobs.c.workflow_run_id, jobs.c.run_attempt)
        .limit(MAX_ANALYTICS_ATTEMPTS + 1)
    )


def _canonical_json(column: ColumnElement[bytes]) -> ColumnElement[Any]:
    return cast(func.convert_from(column, "UTF8"), JSONB)


def _json_instant(value: ColumnElement[Any]) -> ColumnElement[datetime]:
    return cast(value.astext, DateTime(timezone=True))


def _created_in_period(source: ColumnElement[Any], query: AnalyticsQuery) -> ColumnElement[bool]:
    created_at = _json_instant(source["runCreatedAt"])
    return and_(created_at >= query.created_from, created_at < query.created_until)


def _recorded(
    table: Table, query: AnalyticsQuery, *predicates: ColumnElement[bool]
) -> ColumnElement[bool]:
    return (
        select(table.c.generation)
        .where(
            history_scope_predicate(table, query.scope),
            table.c.generation == query.generation,
            *predicates,
        )
        .exists()
    )


def _job_join(attempts: CTE) -> ColumnElement[bool]:
    return and_(
        *(
            ci_history_jobs.c[name] == attempts.c[name]
            for name in (
                "installation_id",
                "repository_id",
                "generation",
                "workflow_run_id",
                "run_attempt",
            )
        )
    )


def _purpose_predicates(
    query: AnalyticsQuery, mapping: PurposeMapping | None, jobs: Subquery
) -> tuple[ColumnElement[bool], ColumnElement[bool], ColumnElement[bool]]:
    entries = () if mapping is None else mapping.entries
    predicates = tuple(
        and_(
            jobs.c.workflow_id == entry.workflow_id,
            jobs.c.name == entry.job_name,
        )
        for entry in entries
    )
    unknown = not_(or_(false(), *predicates))
    mixed = or_(
        false(),
        *(
            predicate
            for entry, predicate in zip(entries, predicates, strict=True)
            if len(entry.purposes) > 1
        ),
    )
    selected = (
        unknown
        if query.purpose == "unknown"
        else mixed
        if query.purpose == "mixed"
        else or_(
            false(),
            *(
                predicate
                for entry, predicate in zip(entries, predicates, strict=True)
                if query.purpose in entry.purposes
            ),
        )
        if query.purpose is not None
        else not_(false())
    )
    return unknown, mixed, selected

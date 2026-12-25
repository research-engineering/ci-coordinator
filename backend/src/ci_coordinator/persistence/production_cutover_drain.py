from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.persistence.production_cutover_state import production_database_now
from ci_coordinator.persistence.reconciliation_state_codec import (
    decode_result_row,
    decode_subject_row,
)
from ci_coordinator.persistence.schema import (
    issued_plan_envelopes,
    reconciliation_results,
    reconciliation_subjects,
)
from ci_coordinator.persistence.shadow_reconciliation_state_profile import (
    ShadowReconciliationStateProfile,
)

_DRAIN_PAGE_SIZE = 4
_CURRENT_RESULT = and_(
    reconciliation_results.c.subject_id == reconciliation_subjects.c.subject_id,
    reconciliation_results.c.revision == reconciliation_subjects.c.revision,
)


@dataclass(frozen=True, slots=True)
class CheckedRuns:
    """The first runs of one cohort, in subject order, whose results passed their decoder."""

    through_subject_id: str = ""
    count: int = 0
    revision_sum: int = 0


# One process keeps this between attempts. `None` stands for the runs without a generation.
type CheckedDrain = dict[tuple[RepositoryScope, int | None], CheckedRuns]


async def production_local_drain_complete(
    connection: AsyncConnection,
    *,
    scope: RepositoryScope,
    generation: int,
    database_now: datetime,
    profile: ShadowReconciliationStateProfile,
    not_after: datetime,
    checked: CheckedDrain,
) -> bool:
    """Caller owns the scope lock and transaction deadline; no skipped locked rows."""
    live_plan = await connection.scalar(
        select(issued_plan_envelopes.c.record_id)
        .where(
            issued_plan_envelopes.c.installation_id == scope.installation_id,
            issued_plan_envelopes.c.repository_id == scope.repository_id,
            issued_plan_envelopes.c.production_admission_authority_id.is_not(None),
            issued_plan_envelopes.c.expires_at > database_now,
        )
        .limit(1)
    )
    return live_plan is None and await check_drained_runs(
        connection,
        scope=scope,
        generation=generation,
        profile=profile,
        checked=checked,
        not_after=not_after,
    )


async def check_drained_runs(
    connection: AsyncConnection,
    *,
    scope: RepositoryScope,
    generation: int,
    profile: ShadowReconciliationStateProfile,
    checked: CheckedDrain,
    not_after: datetime | None = None,
) -> bool:
    """Decode the results of the outgoing generation and of the runs without a generation.

    Every earlier generation passed this check in its own cutover and is closed since then.
    The runtime role cannot rewrite a retained result, so `checked` spares another decoding, not
    the proof that the same runs are still finished and unleased. Without a deadline the check
    only prepares an activation and locks no row.
    """
    for cohort in (None, generation) if generation else (None,):
        if not await _check_cohort(connection, scope, cohort, profile, checked, not_after):
            return False
    return True


async def _check_cohort(
    connection: AsyncConnection,
    scope: RepositoryScope,
    generation: int | None,
    profile: ShadowReconciliationStateProfile,
    checked: CheckedDrain,
    not_after: datetime | None,
) -> bool:
    subjects = reconciliation_subjects
    results = reconciliation_results
    members = (
        subjects.c.installation_id == scope.installation_id,
        subjects.c.repository_id == scope.repository_id,
        subjects.c.execution_origin != "full_ci",
        subjects.c.production_generation == generation,
    )
    runs = checked.get((scope, generation), CheckedRuns())
    if runs.count and not await _still_drained(connection, members, runs):
        runs = CheckedRuns()
    while True:
        if not_after is not None and await production_database_now(connection) >= not_after:
            return False
        query = (
            select(
                subjects,
                results.c.result_canonical_json.label("_result_bytes"),
                results.c.semantic_hash.label("_result_hash"),
                results.c.revision.label("_result_revision"),
            )
            .select_from(subjects.outerjoin(results, _CURRENT_RESULT))
            .where(*members, subjects.c.subject_id > runs.through_subject_id)
            .order_by(subjects.c.subject_id)
            .limit(_DRAIN_PAGE_SIZE)
        )
        if not_after is not None:
            query = query.with_for_update(of=subjects)
        page = (await connection.execute(query)).mappings().all()
        for row in page:
            subject, _contract, revision, _convergence = decode_subject_row(dict(row), profile)
            if (
                row["_result_revision"] is None
                or row["lease_token"] is not None
                or row["lease_acquired_at"] is not None
                or row["lease_expires_at"] is not None
            ):
                return False
            result_revision, outcome = decode_result_row(
                {
                    "subject_id": subject.subject_id,
                    "revision": row["_result_revision"],
                    "result_canonical_json": row["_result_bytes"],
                    "semantic_hash": row["_result_hash"],
                },
                subject,
                profile,
            )
            if result_revision != revision or outcome.state not in {
                "success",
                "failure",
                "conflict",
            }:
                return False
            runs = CheckedRuns(subject.subject_id, runs.count + 1, runs.revision_sum + revision)
            checked[(scope, generation)] = runs
        if len(page) < _DRAIN_PAGE_SIZE:
            return True


async def _still_drained(
    connection: AsyncConnection, members: tuple[ColumnElement[bool], ...], runs: CheckedRuns
) -> bool:
    """Revisions only grow, so an equal count and sum mean the same runs at the same revisions."""
    subjects = reconciliation_subjects
    total, finished, revision_sum = (
        await connection.execute(
            select(
                func.count(),
                func.count(reconciliation_results.c.revision).filter(
                    subjects.c.lease_token.is_(None)
                ),
                func.sum(subjects.c.revision),
            )
            .select_from(subjects.outerjoin(reconciliation_results, _CURRENT_RESULT))
            .where(*members, subjects.c.subject_id <= runs.through_subject_id)
        )
    ).one()
    return (total, finished, revision_sum) == (runs.count, runs.count, runs.revision_sum)

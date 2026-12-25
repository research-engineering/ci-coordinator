import secrets

from sqlalchemy import BigInteger, and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from ci_coordinator.ci_economics._observation_values import digest
from ci_coordinator.ci_economics.history_configuration import MAX_HISTORY_DATASETS
from ci_coordinator.ci_economics.history_ports import ClaimedHistoryRecheck
from ci_coordinator.ci_economics.history_rechecks import (
    MAX_HISTORY_RECHECK_ACQUISITIONS,
    HistoryRecheckSource,
    acquire_history_recheck,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.persistence._schema_ci_history_archive import (
    ci_history_attempts as attempts,
)
from ci_coordinator.persistence._schema_ci_history_control import (
    ci_history_datasets as datasets,
)
from ci_coordinator.persistence._schema_ci_history_control import (
    ci_history_rechecks as rechecks,
)
from ci_coordinator.persistence.ci_history_recheck_codec import decode_history_recheck
from ci_coordinator.persistence.ci_history_recheck_completion import recover_recheck_exhaustion
from ci_coordinator.persistence.ci_history_recheck_rows import write_history_recheck
from ci_coordinator.persistence.ci_history_state_store import (
    history_database_time,
    history_scope_predicate,
    load_history_dataset,
    lock_history_scope,
)


async def claim_history_recheck(
    connection: AsyncConnection,
    worker_id: str,
    source: HistoryRecheckSource,
    *,
    paused_installations: frozenset[int] = frozenset(),
    refused_archives: frozenset[RepositoryScope] = frozenset(),
) -> ClaimedHistoryRecheck:
    """Claim the oldest due run that its provider and its archive can still accept.

    `refused_archives` names the archives that just refused a run for storage. An archive
    without a free attempt offers only runs that refine an attempt it already holds.
    """
    digest(worker_id)
    if source not in {"recent", "repair"}:
        raise ValueError("history claim requires a known queue source")
    due = (
        rechecks.c.source == source,
        rechecks.c.next_attempt_at <= func.statement_timestamp(),
        or_(
            rechecks.c.lease_expires_at.is_(None),
            rechecks.c.lease_expires_at <= func.statement_timestamp(),
        ),
    )
    # An exhausted run can stay blocked by a full gap quota, so it orders its repository
    # only when no other run of that repository is due.
    due_at = func.coalesce(
        func.min(rechecks.c.next_attempt_at).filter(
            rechecks.c.acquisition_count < MAX_HISTORY_RECHECK_ACQUISITIONS
        ),
        func.min(rechecks.c.next_attempt_at),
    )
    candidates = (
        await connection.execute(
            select(rechecks.c.installation_id, rechecks.c.repository_id)
            .select_from(
                rechecks.join(
                    datasets,
                    and_(
                        rechecks.c.installation_id == datasets.c.installation_id,
                        rechecks.c.repository_id == datasets.c.repository_id,
                        rechecks.c.generation == datasets.c.generation,
                    ),
                )
            )
            .where(datasets.c.state == "active", *due)
            .group_by(rechecks.c.installation_id, rechecks.c.repository_id)
            .order_by(due_at, rechecks.c.installation_id, rechecks.c.repository_id)
            .limit(MAX_HISTORY_DATASETS + 1)
        )
    ).all()
    if len(candidates) > MAX_HISTORY_DATASETS:
        raise ValueError("history candidate scopes exceed their admitted bound")
    busy = capacity = False
    for installation_id, repository_id in candidates:
        if installation_id in paused_installations:
            continue
        scope = RepositoryScope(installation_id, repository_id)
        if scope in refused_archives:
            capacity = True
            continue
        if not await lock_history_scope(connection, scope, try_only=True):
            busy = True
            continue
        dataset = await load_history_dataset(connection, scope, locked=True, skip_locked=True)
        if dataset is None:
            busy = True
            continue
        if dataset.state != "active":
            continue
        statement = select(rechecks).where(
            history_scope_predicate(rechecks, scope),
            rechecks.c.generation == dataset.generation,
            *due,
        )
        if dataset.configuration.workflow_ids is not None:
            statement = statement.where(
                rechecks.c.workflow_id.in_(dataset.configuration.workflow_ids)
            )
        attempts_exhausted = dataset.usage.attempts >= dataset.configuration.quota.attempts
        if attempts_exhausted:
            statement = statement.where(
                or_(
                    rechecks.c.acquisition_count == MAX_HISTORY_RECHECK_ACQUISITIONS,
                    _next_attempt_is_archived(),
                )
            )
        ordered = (
            statement.order_by(rechecks.c.next_attempt_at, rechecks.c.workflow_run_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        row = (await connection.execute(ordered)).mappings().one_or_none()
        if row is None:
            capacity = capacity or attempts_exhausted
            continue
        prior = decode_history_recheck(row)
        now = await history_database_time(connection)
        if prior.acquisition_count == MAX_HISTORY_RECHECK_ACQUISITIONS:
            recovered = await recover_recheck_exhaustion(connection, dataset, prior, now=now)
            if recovered == "applied":
                return "recovered"
            if recovered != "capacity_reached":
                continue
            capacity = True
            row = (
                (
                    await connection.execute(
                        ordered.where(
                            rechecks.c.acquisition_count < MAX_HISTORY_RECHECK_ACQUISITIONS
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                continue
            prior = decode_history_recheck(row)
            now = await history_database_time(connection)
        claim = acquire_history_recheck(
            dataset, prior, now=now, worker_id=worker_id, token=secrets.token_hex(32)
        )
        if claim is None:
            continue
        await write_history_recheck(connection, prior, claim.state, authority="acquire")
        return claim
    return "busy" if busy else "capacity_reached" if capacity else None


def _next_attempt_is_archived() -> ColumnElement[bool]:
    state = func.convert_from(rechecks.c.state_canonical, "UTF8").cast(JSONB)
    return exists().where(
        attempts.c.installation_id == rechecks.c.installation_id,
        attempts.c.repository_id == rechecks.c.repository_id,
        attempts.c.generation == rechecks.c.generation,
        attempts.c.workflow_run_id == rechecks.c.workflow_run_id,
        attempts.c.run_attempt == state["nextAttempt"].astext.cast(BigInteger),
    )

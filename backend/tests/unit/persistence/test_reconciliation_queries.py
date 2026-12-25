from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.sql.elements import ClauseElement

from ci_coordinator.persistence.reconciliation_queries import (
    next_reconciliation_claim_statement,
)


def _sql(due_by: datetime | None = None) -> str:
    dialect_factory = cast(type[Dialect], postgresql.dialect)
    return str(
        cast(ClauseElement, next_reconciliation_claim_statement(due_by)).compile(
            dialect=dialect_factory(),
            compile_kwargs={"literal_binds": True},
        )
    )


def test_due_cutoff_bounds_both_the_due_time_and_the_lease() -> None:
    sql = _sql(datetime(2026, 7, 17, 10, tzinfo=UTC))

    cutoff = "least(statement_timestamp(), '2026-07-17 10:00:00+00:00')"
    assert f"reconciliation_subjects.next_attempt_at <= {cutoff}" in sql
    assert f"reconciliation_subjects.lease_expires_at <= {cutoff}" in sql


def test_claim_query_is_due_terminal_free_and_exclusively_skip_locked() -> None:
    sql = _sql()

    assert "LEFT OUTER JOIN ci_coordinator.reconciliation_results" in sql
    assert "current_reconciliation_result.subject_id IS NULL" in sql
    assert "reconciliation_subjects.next_attempt_at <=" in sql
    assert "reconciliation_subjects.lease_token IS NULL" in sql
    assert "reconciliation_subjects.lease_expires_at <=" in sql
    assert "ORDER BY ci_coordinator.reconciliation_subjects.next_attempt_at" in sql
    assert "ci_coordinator.reconciliation_subjects.subject_id" in sql
    assert "LIMIT 1" in sql
    assert "FOR UPDATE OF reconciliation_subjects SKIP LOCKED" in sql
    assert "reconciliation_subjects.next_attempt_at <= statement_timestamp()" in sql
    assert "reconciliation_subjects.lease_expires_at <= statement_timestamp()" in sql

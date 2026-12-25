"""Operator override persistence schema and compatibility capability."""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Exists,
    LargeBinary,
    String,
    Table,
    UniqueConstraint,
    exists,
    select,
)

from ci_coordinator.persistence._schema_audit import audit_events
from ci_coordinator.persistence._schema_core import APPLICATION_SCHEMA, metadata

operator_overrides = Table(
    "operator_overrides",
    metadata,
    Column("override_id", String(41), primary_key=True),
    Column("operation_id", String(512), nullable=False),
    Column("installation_id", BigInteger, nullable=False),
    Column("repository_id", BigInteger, nullable=False),
    Column("kind", String(32), nullable=False),
    Column("target_subject_id", String(512), nullable=True),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    Column("applied_at", DateTime(timezone=True), nullable=False),
    Column("record_canonical_json", LargeBinary, nullable=False),
    Column("semantic_hash", String(64), nullable=False),
    Column("audit_event_id", String(38), nullable=False),
    Column("audit_input_hash", LargeBinary(32), nullable=False),
    UniqueConstraint(
        "installation_id",
        "repository_id",
        "operation_id",
        name="uq_operator_overrides_operation",
    ),
    schema=APPLICATION_SCHEMA,
)


def omission_release_exists() -> Exists:
    """Whether a later enable of the same repository names the selected disable.

    The enclosing query joins `operator_overrides` with its own `audit_events` row.
    """
    release = operator_overrides.alias("release")
    release_event = audit_events.alias("release_event")
    return exists(
        select(release.c.override_id)
        .join(release_event, release_event.c.audit_event_id == release.c.audit_event_id)
        .where(
            release.c.installation_id == operator_overrides.c.installation_id,
            release.c.repository_id == operator_overrides.c.repository_id,
            release.c.kind == "enable_omission",
            release.c.target_subject_id == operator_overrides.c.override_id,
            release_event.c.sequence > audit_events.c.sequence,
        )
        .correlate(operator_overrides, audit_events)
    )

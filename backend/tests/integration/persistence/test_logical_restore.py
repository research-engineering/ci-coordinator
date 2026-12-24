from __future__ import annotations

import asyncio

import psycopg
import pytest
from alembic import command
from psycopg import sql
from sqlalchemy.engine import make_url

from ci_coordinator.persistence.compatibility_admission import admit_schema_dependent_operation
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.compatibility_repository import load_current_compatibility
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.migration_result_attestation import attest_resulting_capabilities
from ci_coordinator.persistence.migration_settings import to_psycopg_connection_string
from ci_coordinator.persistence.readiness import check_database_readiness
from ci_coordinator.persistence.runtime_principal_access import (
    RuntimePrincipalAccessError,
    apply_runtime_principal_access,
    check_runtime_principal_access,
)

from .conftest import (
    ALEMBIC_CONFIG_PATH,
    RUNTIME_PASSWORD,
    RUNTIME_ROLE,
    _provision_runtime_principal,
    alembic_config,
    wait_for_runtime_role_drain,
)

pytestmark = pytest.mark.persistence

_SUBJECT_TYPE_CHECK = "ck_audit_events_subject_type"


def test_access_provisioning_readmits_a_logically_restored_schema(
    unmigrated_database_url: str,
) -> None:
    command.upgrade(alembic_config(unmigrated_database_url), "head")
    _provision_runtime_principal(unmigrated_database_url)
    assert _is_ready(unmigrated_database_url)

    with psycopg.connect(to_psycopg_connection_string(unmigrated_database_url)) as connection:
        _restore_definitions_and_type_access(connection)
        connection.commit()
        restored = _subject_type_definition(connection)
        assert "'webhook-delivery'::character varying::text" in restored
        with pytest.raises(RuntimePrincipalAccessError, match="runtime_access_mismatch"):
            check_runtime_principal_access(connection, RUNTIME_ROLE)
        connection.rollback()
        assert not _is_ready(unmigrated_database_url)

        wait_for_runtime_role_drain(unmigrated_database_url)
        apply_runtime_principal_access(connection, RUNTIME_ROLE)
        connection.commit()
        check_runtime_principal_access(connection, RUNTIME_ROLE)
        connection.commit()
        assert _is_ready(unmigrated_database_url)
        _admit_every_declared_capability(unmigrated_database_url)

        # A restored spelling admits only the same set of values.
        narrowed = restored.replace(", 'policy-drift'::character varying::text", "")
        assert narrowed != restored
        _replace_check(connection, "ci_coordinator.audit_events", _SUBJECT_TYPE_CHECK, narrowed)
        connection.commit()
        assert not _is_ready(unmigrated_database_url)


def _restore_definitions_and_type_access(connection: psycopg.Connection) -> None:
    """Reproduce what pg_restore changes: reparsed definitions and default row-type access."""
    connection.execute("SET LOCAL search_path = ''")
    for table, name, definition in connection.execute(
        "SELECT conrelid::regclass::text, conname, pg_catalog.pg_get_constraintdef(oid) "
        "FROM pg_catalog.pg_constraint "
        "WHERE connamespace = 'ci_coordinator'::regnamespace AND contype = 'c'"
    ).fetchall():
        _replace_check(connection, table, name, definition)
    for name, definition in connection.execute(
        "SELECT indexrelid::regclass::text, pg_catalog.pg_get_indexdef(indexrelid) "
        "FROM pg_catalog.pg_index JOIN pg_catalog.pg_class ON pg_class.oid = indexrelid "
        "WHERE relnamespace = 'ci_coordinator'::regnamespace AND indpred IS NOT NULL"
    ).fetchall():
        connection.execute(f"DROP INDEX {name}")
        connection.execute(definition)
    for (row_type,) in connection.execute(
        "SELECT reltype::regtype::text FROM pg_catalog.pg_class "
        "WHERE relnamespace = 'ci_coordinator'::regnamespace AND relkind = 'r'"
    ).fetchall():
        connection.execute(f"GRANT USAGE ON TYPE {row_type} TO PUBLIC")


def _replace_check(connection: psycopg.Connection, table: str, name: str, definition: str) -> None:
    constraint = sql.Identifier(name).as_string(connection)
    connection.execute(
        f"ALTER TABLE {table} DROP CONSTRAINT {constraint}, "
        f"ADD CONSTRAINT {constraint} {definition}"
    )


def _subject_type_definition(connection: psycopg.Connection) -> str:
    row = connection.execute(
        "SELECT pg_catalog.pg_get_constraintdef(oid, true) FROM pg_catalog.pg_constraint "
        "WHERE conname = %s",
        (_SUBJECT_TYPE_CHECK,),
    ).fetchone()
    assert row is not None and type(row[0]) is str
    connection.commit()
    return row[0]


def _admit_every_declared_capability(database_url: str) -> None:
    """Readiness reads only the audit ledger; migrations and other operations need the rest."""
    profile = load_bundled_profile()

    async def admit() -> None:
        owner = create_postgres_engine(database_url)
        runtime = create_postgres_engine(_runtime_url(database_url))
        try:
            async with owner.connect() as connection:
                current = await load_current_compatibility(connection, profile)
                await connection.run_sync(attest_resulting_capabilities, current.declaration)
            async with runtime.connect() as connection:
                await admit_schema_dependent_operation(
                    connection, profile, current.declaration.capabilities
                )
        finally:
            await runtime.dispose()
            await owner.dispose()

    asyncio.run(admit())


def _runtime_url(database_url: str) -> str:
    runtime_url = make_url(database_url).set(username=RUNTIME_ROLE, password=RUNTIME_PASSWORD)
    return runtime_url.render_as_string(hide_password=False)


def _is_ready(database_url: str) -> bool:
    async def check() -> bool:
        engine = create_postgres_engine(_runtime_url(database_url))
        try:
            return (await check_database_readiness(engine, ALEMBIC_CONFIG_PATH)).ready
        finally:
            await engine.dispose()

    return asyncio.run(check())

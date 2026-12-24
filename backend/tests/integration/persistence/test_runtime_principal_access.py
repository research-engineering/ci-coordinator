from __future__ import annotations

from collections.abc import Callable
from typing import Literal, LiteralString

import psycopg
import pytest
from psycopg import sql

from ci_coordinator.persistence.migration_settings import to_psycopg_connection_string
from ci_coordinator.persistence.runtime_principal_access import (
    RuntimePrincipalAccessError,
    apply_runtime_principal_access,
    check_runtime_principal_access,
)

from .conftest import RUNTIME_ROLE

pytestmark = pytest.mark.persistence

type AccessOperation = Callable[[psycopg.Connection, str], None]

_ROLE_PROBE = "ci_coordinator_role_probe"


def test_apply_is_idempotent_and_repairs_direct_privilege_drift(
    postgres_database_url: str,
) -> None:
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("GRANT UPDATE, MAINTAIN ON ci_coordinator.audit_events TO {}").format(
                    sql.Identifier(RUNTIME_ROLE)
                )
            )
        with pytest.raises(RuntimePrincipalAccessError) as mismatch:
            check_runtime_principal_access(connection, RUNTIME_ROLE)
        assert mismatch.value.code == "runtime_access_mismatch"
        connection.rollback()

        apply_runtime_principal_access(connection, RUNTIME_ROLE)
        apply_runtime_principal_access(connection, RUNTIME_ROLE)
        check_runtime_principal_access(connection, RUNTIME_ROLE)


def test_apply_rejects_a_live_runtime_role_before_acl_mutation(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    with (
        psycopg.connect(
            to_psycopg_connection_string(runtime_postgres_database_url)
        ) as runtime_connection,
        psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection,
    ):
        with runtime_connection.cursor() as runtime_cursor:
            runtime_cursor.execute("SELECT 1")
            assert runtime_cursor.fetchone() == (1,)

        with pytest.raises(RuntimePrincipalAccessError) as rejection:
            apply_runtime_principal_access(connection, RUNTIME_ROLE)

        assert rejection.value.code == "runtime_role_not_drained"
        connection.rollback()
        check_runtime_principal_access(connection, RUNTIME_ROLE)


def test_apply_removes_previously_granted_archive_default_column_updates(
    postgres_database_url: str,
) -> None:
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        connection.execute(
            sql.SQL(
                "GRANT UPDATE (revision, detail_policy_canonical, updated_at) "
                "ON ci_coordinator.ci_history_defaults TO {}"
            ).format(sql.Identifier(RUNTIME_ROLE))
        )
        connection.commit()
        assert connection.execute(
            "SELECT has_any_column_privilege(%s, 'ci_coordinator.ci_history_defaults', 'UPDATE')",
            (RUNTIME_ROLE,),
        ).fetchone() == (True,)
        apply_runtime_principal_access(connection, RUNTIME_ROLE)
        check_runtime_principal_access(connection, RUNTIME_ROLE)
        assert connection.execute(
            "SELECT has_any_column_privilege(%s, 'ci_coordinator.ci_history_defaults', 'UPDATE')",
            (RUNTIME_ROLE,),
        ).fetchone() == (False,)


@pytest.mark.parametrize("attribute", ("INHERIT", "CREATEROLE"))
def test_role_attribute_preconditions_fail_without_mutating_existing_access(
    postgres_database_url: str,
    attribute: Literal["INHERIT", "CREATEROLE"],
) -> None:
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("ALTER ROLE {} {}").format(
                    sql.Identifier(RUNTIME_ROLE),
                    sql.SQL(attribute),
                )
            )
            cursor.execute(
                sql.SQL("GRANT UPDATE ON ci_coordinator.audit_events TO {}").format(
                    sql.Identifier(RUNTIME_ROLE)
                )
            )
        with pytest.raises(RuntimePrincipalAccessError) as rejection:
            apply_runtime_principal_access(connection, RUNTIME_ROLE)
        assert rejection.value.code == "runtime_role_unsafe"
        connection.rollback()

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_catalog.has_table_privilege(%s, "
                "'ci_coordinator.audit_events', 'UPDATE')",
                (RUNTIME_ROLE,),
            )
            assert cursor.fetchone() == (False,)


@pytest.mark.parametrize("runtime_is_parent", (False, True))
def test_either_membership_direction_is_rejected(
    postgres_database_url: str,
    runtime_is_parent: bool,
) -> None:
    other_role = "ci_coordinator_membership_probe"
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(other_role)))
            parent = RUNTIME_ROLE if runtime_is_parent else other_role
            member = other_role if runtime_is_parent else RUNTIME_ROLE
            cursor.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(parent),
                    sql.Identifier(member),
                )
            )
        with pytest.raises(RuntimePrincipalAccessError) as rejection:
            check_runtime_principal_access(connection, RUNTIME_ROLE)
        assert rejection.value.code == "runtime_role_unsafe"
        connection.rollback()


@pytest.mark.parametrize(
    "operation",
    (check_runtime_principal_access, apply_runtime_principal_access),
    ids=("check", "apply"),
)
@pytest.mark.parametrize(
    ("drift", "code"),
    (
        pytest.param("ALTER ROLE {role} NOLOGIN", "runtime_role_unsafe", id="nologin"),
        pytest.param("ALTER ROLE {role} INHERIT", "runtime_role_unsafe", id="inherit"),
        pytest.param("ALTER ROLE {role} SUPERUSER", "runtime_role_unsafe", id="superuser"),
        pytest.param("ALTER ROLE {role} CREATEDB", "runtime_role_unsafe", id="createdb"),
        pytest.param("ALTER ROLE {role} CREATEROLE", "runtime_role_unsafe", id="createrole"),
        pytest.param("ALTER ROLE {role} REPLICATION", "runtime_role_unsafe", id="replication"),
        pytest.param("ALTER ROLE {role} BYPASSRLS", "runtime_role_unsafe", id="bypassrls"),
        pytest.param("ALTER ROLE {role} RENAME TO {probe}", "runtime_role_unsafe", id="missing"),
        pytest.param(
            "ALTER TABLE ci_coordinator.audit_ledger_head OWNER TO {role}",
            "runtime_role_unsafe",
            id="owned-table",
        ),
        pytest.param(
            "CREATE SEQUENCE ci_coordinator.test_owned_sequence; "
            "ALTER SEQUENCE ci_coordinator.test_owned_sequence OWNER TO {role}",
            "runtime_role_unsafe",
            id="owned-sequence",
        ),
        pytest.param(
            "ALTER FUNCTION ci_coordinator.reject_config_epoch_mutation() OWNER TO {role}",
            "runtime_role_unsafe",
            id="owned-routine",
        ),
        pytest.param(
            "CREATE DOMAIN ci_coordinator.test_owned_domain AS integer; "
            "ALTER DOMAIN ci_coordinator.test_owned_domain OWNER TO {role}",
            "runtime_role_unsafe",
            id="owned-type",
        ),
        pytest.param(
            "ALTER TABLE public.alembic_version OWNER TO {role}",
            "runtime_role_unsafe",
            id="owned-migration-metadata",
        ),
        pytest.param(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA ci_coordinator GRANT SELECT ON TABLES TO {role}",
            "runtime_role_unsafe",
            id="schema-default-acl",
        ),
        pytest.param(
            "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO {role}",
            "runtime_role_unsafe",
            id="global-default-acl",
        ),
        pytest.param(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA ci_coordinator GRANT SELECT ON TABLES TO PUBLIC",
            "runtime_role_unsafe",
            id="schema-default-acl-for-public",
        ),
        pytest.param(
            "ALTER SCHEMA ci_coordinator OWNER TO {role}; SET LOCAL SESSION AUTHORIZATION {role}",
            "runtime_role_unsafe",
            id="runtime-role-is-schema-owner",
        ),
        pytest.param(
            "CREATE ROLE {probe} NOLOGIN; ALTER SCHEMA ci_coordinator OWNER TO {probe}",
            "migration_principal_invalid",
            id="other-schema-owner",
        ),
        pytest.param(
            "CREATE ROLE {probe} NOLOGIN; ALTER SCHEMA ci_coordinator OWNER TO {probe}; "
            "SET LOCAL ROLE {probe}",
            "migration_principal_invalid",
            id="assumed-migration-role",
        ),
    ),
)
def test_each_unsafe_principal_fact_is_rejected(
    postgres_database_url: str,
    operation: AccessOperation,
    drift: LiteralString,
    code: str,
) -> None:
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        check_runtime_principal_access(connection, RUNTIME_ROLE)
        _apply_drift(connection, drift)
        with pytest.raises(RuntimePrincipalAccessError) as rejection:
            operation(connection, RUNTIME_ROLE)
        assert rejection.value.code == code
        connection.rollback()


def test_public_default_access_outside_the_application_schema_is_accepted(
    postgres_database_url: str,
) -> None:
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        _apply_drift(connection, "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO PUBLIC")
        _apply_drift(
            connection,
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO PUBLIC",
        )
        check_runtime_principal_access(connection, RUNTIME_ROLE)
        apply_runtime_principal_access(connection, RUNTIME_ROLE)
        connection.rollback()


@pytest.mark.parametrize(
    "drift",
    (
        pytest.param("GRANT CREATE ON SCHEMA ci_coordinator TO {role}", id="schema-create"),
        pytest.param(
            "GRANT USAGE ON SCHEMA ci_coordinator TO {role} WITH GRANT OPTION",
            id="schema-grant-option",
        ),
        pytest.param("REVOKE USAGE ON SCHEMA ci_coordinator FROM {role}", id="schema-missing"),
        pytest.param("GRANT DELETE ON ci_coordinator.audit_events TO {role}", id="table-extra"),
        pytest.param(
            "GRANT MAINTAIN ON ci_coordinator.audit_events TO {role}", id="table-maintain"
        ),
        pytest.param(
            "GRANT DELETE ON ci_coordinator.control_plane_sessions TO {role} WITH GRANT OPTION",
            id="table-grant-option",
        ),
        pytest.param(
            "REVOKE SELECT ON ci_coordinator.webhook_deliveries FROM {role}", id="table-missing"
        ),
        pytest.param(
            "CREATE VIEW ci_coordinator.test_view AS SELECT 1 AS value; "
            "REVOKE ALL ON TYPE ci_coordinator.test_view FROM PUBLIC; "
            "GRANT DELETE ON ci_coordinator.test_view TO {role}",
            id="unlisted-relation",
        ),
        pytest.param(
            "GRANT UPDATE (actor) ON ci_coordinator.audit_events TO {role}", id="column-extra"
        ),
        pytest.param(
            "GRANT UPDATE (count) ON ci_coordinator.activity_diagnostic_buckets "
            "TO {role} WITH GRANT OPTION",
            id="column-grant-option",
        ),
        pytest.param(
            "REVOKE UPDATE (count) ON ci_coordinator.activity_diagnostic_buckets FROM {role}",
            id="column-missing",
        ),
        pytest.param(
            "GRANT SELECT ON SEQUENCE ci_coordinator.activity_events_sequence_seq TO {role}",
            id="sequence-select",
        ),
        pytest.param(
            "GRANT UPDATE ON SEQUENCE ci_coordinator.activity_events_sequence_seq TO {role}",
            id="sequence-update",
        ),
        pytest.param(
            "GRANT USAGE ON SEQUENCE ci_coordinator.activity_events_sequence_seq "
            "TO {role} WITH GRANT OPTION",
            id="sequence-grant-option",
        ),
        pytest.param(
            "REVOKE USAGE ON SEQUENCE ci_coordinator.activity_events_sequence_seq FROM {role}",
            id="sequence-missing",
        ),
        pytest.param(
            "CREATE SEQUENCE ci_coordinator.test_sequence; "
            "GRANT USAGE ON SEQUENCE ci_coordinator.test_sequence TO {role}",
            id="unlisted-sequence",
        ),
        pytest.param(
            "GRANT EXECUTE ON FUNCTION ci_coordinator.reject_config_epoch_mutation() TO {role}",
            id="routine",
        ),
        pytest.param("GRANT USAGE ON TYPE ci_coordinator.audit_events TO {role}", id="type"),
        pytest.param(
            "GRANT DELETE ON public.alembic_version TO {role}", id="migration-metadata-extra"
        ),
        pytest.param(
            "GRANT SELECT ON public.alembic_version TO {role} WITH GRANT OPTION",
            id="migration-metadata-grant-option",
        ),
        pytest.param(
            "GRANT UPDATE (version_num) ON public.alembic_version TO {role}",
            id="migration-metadata-column",
        ),
        pytest.param(
            "REVOKE SELECT ON public.alembic_version FROM {role}", id="migration-metadata-missing"
        ),
    ),
)
def test_check_rejects_each_direct_privilege_drift_that_apply_repairs(
    postgres_database_url: str, drift: LiteralString
) -> None:
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        check_runtime_principal_access(connection, RUNTIME_ROLE)
        _apply_drift(connection, drift)
        with pytest.raises(RuntimePrincipalAccessError) as rejection:
            check_runtime_principal_access(connection, RUNTIME_ROLE)
        assert rejection.value.code == "runtime_access_mismatch"

        apply_runtime_principal_access(connection, RUNTIME_ROLE)
        check_runtime_principal_access(connection, RUNTIME_ROLE)
        connection.rollback()


@pytest.mark.parametrize(
    "operation",
    (check_runtime_principal_access, apply_runtime_principal_access),
    ids=("check", "apply"),
)
@pytest.mark.parametrize(
    "drift",
    (
        pytest.param("GRANT CREATE ON SCHEMA ci_coordinator TO PUBLIC", id="schema"),
        pytest.param("GRANT DELETE ON ci_coordinator.audit_events TO PUBLIC", id="table"),
        pytest.param("GRANT UPDATE (actor) ON ci_coordinator.audit_events TO PUBLIC", id="column"),
        pytest.param(
            "GRANT UPDATE ON SEQUENCE ci_coordinator.activity_events_sequence_seq TO PUBLIC",
            id="sequence",
        ),
        pytest.param(
            "GRANT EXECUTE ON FUNCTION ci_coordinator.reject_config_epoch_mutation() TO PUBLIC",
            id="routine",
        ),
        pytest.param("GRANT INSERT ON public.alembic_version TO PUBLIC", id="migration-metadata"),
    ),
)
def test_excess_access_inherited_from_public_is_rejected(
    postgres_database_url: str, operation: AccessOperation, drift: LiteralString
) -> None:
    with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
        _apply_drift(connection, drift)
        with pytest.raises(RuntimePrincipalAccessError) as rejection:
            operation(connection, RUNTIME_ROLE)
        assert rejection.value.code == "runtime_access_mismatch"
        connection.rollback()


def _apply_drift(connection: psycopg.Connection, drift: LiteralString) -> None:
    connection.execute(
        sql.SQL(drift).format(role=sql.Identifier(RUNTIME_ROLE), probe=sql.Identifier(_ROLE_PROBE))
    )

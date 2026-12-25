from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ci_coordinator.persistence.compatibility_admission import admit_schema_dependent_operation
from ci_coordinator.persistence.compatibility_contracts import CapabilityDeclaration
from ci_coordinator.persistence.compatibility_profile import (
    CompatibilityProfile,
    load_bundled_profile,
)
from ci_coordinator.persistence.compatibility_repository import admit_current_capabilities
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.data_attestation import (
    application_schema_is_empty_of_public_default_privileges,
)
from ci_coordinator.persistence.errors import DatabaseCapabilityUnavailable
from ci_coordinator.persistence.migration_result_attestation import attest_resulting_capabilities
from ci_coordinator.persistence.schema_attestation import (
    application_routines_are_security_invoker,
    public_access_is_restricted,
)
from ci_coordinator.persistence.schema_capabilities import (
    audit_ledger_requirements,
    ci_history_requirements,
    config_epoch_lifecycle_requirements,
    config_epoch_registration_requirements,
    control_plane_identity_state_requirements,
    governance_baseline_state_requirements,
    production_cutover_requirements,
    proposal_review_registration_requirements,
    shadow_reconciliation_state_requirements,
)

from .conftest import RUNTIME_ROLE

pytestmark = pytest.mark.persistence

type Requirements = Callable[[CompatibilityProfile], tuple[CapabilityDeclaration, ...]]

_ENFORCEMENT = "ownership, triggers, or rewrite rules"
_EPOCH_SCHEMA = "config epoch lifecycle schema"
_PROTOCOL_SCHEMA = "database compatibility schema"
_OTHER_OWNER = "ci_coordinator_other_owner"


def test_public_has_no_application_schema_access_and_history_is_append_only(
    postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                assert await public_access_is_restricted(connection)
                with pytest.raises(Exception, match="append-only"):
                    await connection.execute(
                        text(
                            "UPDATE ci_coordinator.database_compatibility_declarations "
                            "SET declaration_hash = :digest WHERE generation = 1"
                        ),
                        {"digest": "0" * 64},
                    )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_routine_and_type_public_access_and_security_definer_are_rejected(
    postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "CREATE FUNCTION ci_coordinator.test_privilege_probe() "
                        "RETURNS integer LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'"
                    )
                )
                await connection.execute(
                    text("REVOKE ALL ON FUNCTION ci_coordinator.test_privilege_probe() FROM PUBLIC")
                )
                assert await public_access_is_restricted(connection)
                assert not await application_routines_are_security_invoker(connection)
                await connection.execute(
                    text("CREATE DOMAIN ci_coordinator.test_privilege_domain AS integer")
                )
                assert await _runtime_domain_and_array_usage(connection) == (True, True)
                assert not await public_access_is_restricted(connection)
                await connection.execute(
                    text("REVOKE ALL ON DOMAIN ci_coordinator.test_privilege_domain FROM PUBLIC")
                )
                assert await _runtime_domain_and_array_usage(connection) == (False, False)
                assert await public_access_is_restricted(connection)
        finally:
            async with engine.begin() as connection:
                await connection.execute(
                    text("DROP DOMAIN IF EXISTS ci_coordinator.test_privilege_domain")
                )
                await connection.execute(
                    text("DROP FUNCTION IF EXISTS ci_coordinator.test_privilege_probe()")
                )
            await engine.dispose()

    asyncio.run(scenario())


async def _runtime_domain_and_array_usage(connection: AsyncConnection) -> tuple[bool, bool]:
    row = (
        await connection.execute(
            text(
                "SELECT "
                "has_type_privilege(:role, "
                "to_regtype('ci_coordinator.test_privilege_domain'), 'USAGE'), "
                "has_type_privilege(:role, "
                "to_regtype('ci_coordinator._test_privilege_domain'), 'USAGE')"
            ),
            {"role": "ci_coordinator_runtime_test"},
        )
    ).one()
    return row[0] is True, row[1] is True


def test_schema_local_public_default_privileges_are_rejected(
    postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                assert await application_schema_is_empty_of_public_default_privileges(connection)
                await connection.execute(
                    text(
                        "ALTER DEFAULT PRIVILEGES IN SCHEMA ci_coordinator "
                        "GRANT EXECUTE ON FUNCTIONS TO PUBLIC"
                    )
                )
                assert not await application_schema_is_empty_of_public_default_privileges(
                    connection
                )
        finally:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "ALTER DEFAULT PRIVILEGES IN SCHEMA ci_coordinator "
                        "REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
                    )
                )
            await engine.dispose()

    asyncio.run(scenario())


def test_public_schema_create_grant_is_rejected(
    postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                await connection.execute(text("GRANT CREATE ON SCHEMA ci_coordinator TO PUBLIC"))
                assert not await public_access_is_restricted(connection)
        finally:
            async with engine.begin() as connection:
                await connection.execute(text("REVOKE CREATE ON SCHEMA ci_coordinator FROM PUBLIC"))
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("objects", "damage"),
    [
        (
            "SELECT DISTINCT tgrelid::regclass::text FROM pg_trigger JOIN pg_class "
            "ON pg_class.oid = tgrelid WHERE relnamespace = 'ci_coordinator'::regnamespace",
            "ALTER TABLE {} DISABLE TRIGGER ALL",
        ),
        (
            "SELECT oid::regclass::text FROM pg_class "
            "WHERE relnamespace = 'ci_coordinator'::regnamespace AND relkind = 'r'",
            f"ALTER TABLE {{}} OWNER TO {_OTHER_OWNER}",
        ),
        (
            "SELECT oid::regprocedure::text FROM pg_proc "
            "WHERE pronamespace = 'ci_coordinator'::regnamespace",
            f"ALTER FUNCTION {{}} OWNER TO {_OTHER_OWNER}",
        ),
        (
            "SELECT oid::regclass::text FROM pg_class "
            "WHERE relnamespace = 'ci_coordinator'::regnamespace AND relkind = 'r'",
            "CREATE RULE test_rule AS ON INSERT TO {} DO INSTEAD NOTHING",
        ),
        ("SELECT 'replica'", "SET LOCAL session_replication_role = {}"),
    ],
    ids=["disabled-triggers", "table-owner", "routine-owner", "rewrite-rule", "replication-role"],
)
def test_admission_rejects_suspended_enforcement_on_every_application_object(
    postgres_database_url: str, objects: str, damage: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                await connection.execute(text(f"CREATE ROLE {_OTHER_OWNER} NOLOGIN"))
                assert await _runtime_rejection(connection, audit_ledger_requirements) is None
                targets = (await connection.scalars(text(objects))).all()
                assert targets
                admitted = [
                    target
                    for target in targets
                    if await _runtime_rejection(
                        connection, audit_ledger_requirements, damage.format(target)
                    )
                    is None
                ]
                assert admitted == []
                assert await _runtime_rejection(connection, audit_ledger_requirements) is None
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("damage", "requirements", "message"),
    [
        (
            "DROP TRIGGER tr_config_epochs_immutable ON ci_coordinator.config_epochs\n"
            "CREATE TRIGGER tr_config_epochs_immutable BEFORE UPDATE OR DELETE "
            "ON ci_coordinator.config_epochs FOR EACH ROW WHEN (false) "
            "EXECUTE FUNCTION ci_coordinator.reject_config_epoch_mutation()",
            audit_ledger_requirements,
            _ENFORCEMENT,
        ),
        (
            "ALTER TABLE ci_coordinator.config_epoch_activations "
            "DISABLE TRIGGER tr_config_epoch_activations_immutable",
            config_epoch_lifecycle_requirements,
            _EPOCH_SCHEMA,
        ),
        (
            "DROP TRIGGER tr_config_epochs_immutable ON ci_coordinator.config_epochs\n"
            "CREATE TRIGGER tr_config_epochs_immutable BEFORE DELETE "
            "ON ci_coordinator.config_epochs FOR EACH ROW "
            "EXECUTE FUNCTION ci_coordinator.reject_config_epoch_mutation()",
            config_epoch_lifecycle_requirements,
            _EPOCH_SCHEMA,
        ),
        (
            "CREATE OR REPLACE FUNCTION ci_coordinator.reject_config_epoch_mutation() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END; $$",
            config_epoch_lifecycle_requirements,
            _EPOCH_SCHEMA,
        ),
        (
            "ALTER TABLE ci_coordinator.database_compatibility_capabilities "
            "DISABLE TRIGGER tr_database_compatibility_capabilities_immutable",
            audit_ledger_requirements,
            _PROTOCOL_SCHEMA,
        ),
        (
            "DROP TRIGGER tr_database_compatibility_declarations_immutable "
            "ON ci_coordinator.database_compatibility_declarations\n"
            "CREATE TRIGGER tr_database_compatibility_declarations_immutable BEFORE DELETE "
            "ON ci_coordinator.database_compatibility_declarations FOR EACH ROW "
            "EXECUTE FUNCTION ci_coordinator.reject_compatibility_mutation()",
            audit_ledger_requirements,
            _PROTOCOL_SCHEMA,
        ),
        (
            "CREATE OR REPLACE FUNCTION ci_coordinator.reject_compatibility_mutation() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END; $$",
            audit_ledger_requirements,
            _PROTOCOL_SCHEMA,
        ),
        (
            "ALTER TABLE ci_coordinator.database_compatibility_declarations "
            "DROP CONSTRAINT ck_database_compatibility_declaration_hash, "
            "ADD CONSTRAINT ck_database_compatibility_declaration_hash CHECK (true)",
            audit_ledger_requirements,
            _PROTOCOL_SCHEMA,
        ),
        (
            "ALTER TABLE ci_coordinator.operator_overrides "
            "DROP CONSTRAINT ck_operator_overrides_lifetime",
            production_cutover_requirements,
            "operator override schema",
        ),
    ],
    ids=[
        "conditional-trigger",
        "epoch-trigger-disabled",
        "epoch-trigger-event",
        "epoch-routine-body",
        "protocol-trigger-disabled",
        "protocol-trigger-event",
        "protocol-routine-body",
        "protocol-constraint-definition",
        "operator-override-constraint",
    ],
)
def test_admission_rejects_a_same_name_immutability_replacement(
    postgres_database_url: str, damage: str, requirements: Requirements, message: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                assert await _runtime_rejection(connection, requirements) is None
                assert message in (await _runtime_rejection(connection, requirements, damage) or "")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("damage", "requirements", "message"),
    [
        (
            "DROP INDEX ci_coordinator.ix_audit_events_operator_override",
            audit_ledger_requirements,
            "audit ledger v2 schema",
        ),
        (
            "DROP INDEX ci_coordinator.ix_reconciliation_subjects_due",
            shadow_reconciliation_state_requirements,
            "shadow reconciliation v3 schema",
        ),
        (
            "REVOKE UPDATE (result_revision) ON ci_coordinator.reconciliation_subjects "
            f"FROM {RUNTIME_ROLE}",
            shadow_reconciliation_state_requirements,
            "shadow reconciliation v3 principal",
        ),
        (
            "ALTER TABLE ci_coordinator.workflow_proposal_reviews "
            "DROP CONSTRAINT ck_workflow_proposal_reviews_attestation_identity, "
            "ADD CONSTRAINT ck_workflow_proposal_reviews_attestation_identity CHECK (true)",
            proposal_review_registration_requirements,
            "proposal review v3 schema",
        ),
        (
            "ALTER TABLE ci_coordinator.ci_history_jobs "
            "DROP CONSTRAINT ck_ci_history_jobs_cancelled_before_runner",
            ci_history_requirements,
            "CI actions history v2 schema",
        ),
    ],
    ids=["audit-index", "due-index", "result-mark-grant", "reviewer-login", "cancelled-job-mark"],
)
def test_admission_attests_each_object_that_a_later_revision_changed(
    postgres_database_url: str, damage: str, requirements: Requirements, message: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                assert await _runtime_rejection(connection, requirements) is None
                assert message in (await _runtime_rejection(connection, requirements, damage) or "")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("damage", ["column-list", "foreign-function"])
@pytest.mark.parametrize(
    ("relation", "requirements"),
    [
        ("config_epochs", config_epoch_lifecycle_requirements),
        ("config_epoch_activations", config_epoch_lifecycle_requirements),
        ("config_epoch_registrations", config_epoch_registration_requirements),
        ("control_plane_sessions", control_plane_identity_state_requirements),
        ("database_compatibility_capabilities", audit_ledger_requirements),
        ("database_compatibility_declarations", audit_ledger_requirements),
        ("governance_baseline_operations", governance_baseline_state_requirements),
        ("governance_baselines", governance_baseline_state_requirements),
        ("workflow_proposal_reviews", proposal_review_registration_requirements),
    ],
)
def test_admission_rejects_a_narrowed_or_redirected_immutability_trigger(
    postgres_database_url: str, relation: str, requirements: Requirements, damage: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                name, definition, routine, column = (
                    await connection.execute(
                        text(
                            "SELECT tgname, pg_get_triggerdef(pg_trigger.oid), proname, attname "
                            "FROM pg_trigger JOIN pg_proc ON pg_proc.oid = tgfoid "
                            "JOIN pg_attribute ON attrelid = tgrelid AND attnum = 1 "
                            "WHERE tgrelid = to_regclass(:relation) AND NOT tgisinternal"
                        ),
                        {"relation": f"ci_coordinator.{relation}"},
                    )
                ).one()
                replaced = (
                    definition.replace(" UPDATE ON ", f" UPDATE OF {column} ON ")
                    if damage == "column-list"
                    else definition.replace(f"ci_coordinator.{routine}", f"public.{routine}")
                )
                assert replaced != definition
                drop = f"DROP TRIGGER {name} ON ci_coordinator.{relation}"
                redefined = (
                    f"CREATE FUNCTION public.{routine}() RETURNS trigger LANGUAGE plpgsql "
                    "AS $$ BEGIN RETURN NEW; END; $$"
                )
                assert (
                    await _runtime_rejection(
                        connection, requirements, f"{redefined}\n{drop}\n{definition}"
                    )
                    is None
                )
                rejection = await _runtime_rejection(
                    connection, requirements, f"{redefined}\n{drop}\n{replaced}"
                )
                assert rejection is not None
                assert "schema facts do not match" in rejection
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_a_migration_result_with_suspended_enforcement_is_not_published(
    postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                current = await admit_current_capabilities(
                    connection, *_with_profile(audit_ledger_requirements)
                )
                await connection.run_sync(attest_resulting_capabilities, current.declaration)
                await connection.execute(
                    text("ALTER TABLE ci_coordinator.audit_events DISABLE TRIGGER ALL")
                )
                with pytest.raises(RuntimeError, match=_ENFORCEMENT):
                    await connection.run_sync(attest_resulting_capabilities, current.declaration)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def _with_profile(
    requirements: Requirements,
) -> tuple[CompatibilityProfile, tuple[CapabilityDeclaration, ...]]:
    profile = load_bundled_profile()
    return profile, requirements(profile)


async def _runtime_rejection(
    connection: AsyncConnection, requirements: Requirements, damage: str = "SELECT 1"
) -> str | None:
    """Admit as the runtime principal after uncommitted damage and report the rejection."""
    async with connection.begin_nested() as savepoint:
        for statement in damage.split("\n"):
            await connection.execute(text(statement))
        await connection.execute(text(f"SET SESSION AUTHORIZATION {RUNTIME_ROLE}"))
        try:
            await admit_schema_dependent_operation(connection, *_with_profile(requirements))
        except DatabaseCapabilityUnavailable as error:
            return str(error)
        finally:
            await savepoint.rollback()
    return None

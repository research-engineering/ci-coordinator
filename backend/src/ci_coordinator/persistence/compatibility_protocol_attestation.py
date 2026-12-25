from __future__ import annotations

from typing import Final

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection

from ci_coordinator.persistence.catalog_observation import (
    constraint_rows,
    routine_rows,
    trigger_rows,
)
from ci_coordinator.persistence.schema import APPLICATION_SCHEMA

type ColumnFact = tuple[str, str, str, bool, str | None]

_RELATIONS: Final = ("database_compatibility_capabilities", "database_compatibility_declarations")
_IMMUTABILITY_ROUTINE: Final = "reject_compatibility_mutation"

_EXPECTED_COMPATIBILITY_COLUMNS: Final[tuple[ColumnFact, ...]] = (
    (
        "database_compatibility_capabilities",
        "revision_id",
        "character varying(32)",
        False,
        None,
    ),
    (
        "database_compatibility_capabilities",
        "capability_id",
        "character varying(128)",
        False,
        None,
    ),
    (
        "database_compatibility_capabilities",
        "descriptor_hash",
        "character varying(64)",
        False,
        None,
    ),
    ("database_compatibility_declarations", "generation", "bigint", False, None),
    (
        "database_compatibility_declarations",
        "revision_id",
        "character varying(32)",
        False,
        None,
    ),
    (
        "database_compatibility_declarations",
        "parent_revision_id",
        "character varying(32)",
        True,
        None,
    ),
    (
        "database_compatibility_declarations",
        "transition_kind",
        "character varying(16)",
        False,
        None,
    ),
    ("database_compatibility_declarations", "lineage_id", "character varying(128)", False, None),
    ("database_compatibility_declarations", "protocol_version", "smallint", False, None),
    (
        "database_compatibility_declarations",
        "declaration_hash",
        "character varying(64)",
        False,
        None,
    ),
)

_EXPECTED_COMPATIBILITY_CONSTRAINTS: Final = tuple(
    (*identity, definition, False, False, True, True)
    for identity, definition in (
        (
            ("database_compatibility_capabilities", "ck_database_capability_descriptor_hash", "c"),
            "CHECK (descriptor_hash::text ~ '^[0-9a-f]{64}$'::text)",
        ),
        (
            ("database_compatibility_capabilities", "fk_database_capability_revision", "f"),
            "FOREIGN KEY (revision_id) REFERENCES "
            "ci_coordinator.database_compatibility_declarations(revision_id) ON DELETE RESTRICT",
        ),
        (
            ("database_compatibility_capabilities", "pk_database_compatibility_capability", "p"),
            "PRIMARY KEY (revision_id, capability_id)",
        ),
        (
            (
                "database_compatibility_declarations",
                "ck_database_compatibility_declaration_hash",
                "c",
            ),
            "CHECK (declaration_hash::text ~ '^[0-9a-f]{64}$'::text)",
        ),
        (
            (
                "database_compatibility_declarations",
                "ck_database_compatibility_generation_positive",
                "c",
            ),
            "CHECK (generation >= 1)",
        ),
        (
            ("database_compatibility_declarations", "ck_database_compatibility_parent_shape", "c"),
            "CHECK (generation = 1 AND parent_revision_id IS NULL "
            "AND transition_kind::text = 'bootstrap'::text "
            "OR generation > 1 AND parent_revision_id IS NOT NULL "
            "AND (transition_kind::text = ANY "
            "(ARRAY['expand'::character varying, 'contract'::character varying]::text[])))",
        ),
        (
            (
                "database_compatibility_declarations",
                "ck_database_compatibility_transition_kind",
                "c",
            ),
            "CHECK (transition_kind::text = ANY (ARRAY['bootstrap'::character varying, "
            "'expand'::character varying, 'contract'::character varying]::text[]))",
        ),
        (
            (
                "database_compatibility_declarations",
                "fk_database_compatibility_parent_revision",
                "f",
            ),
            "FOREIGN KEY (parent_revision_id) REFERENCES "
            "ci_coordinator.database_compatibility_declarations(revision_id)",
        ),
        (
            ("database_compatibility_declarations", "pk_database_compatibility_declarations", "p"),
            "PRIMARY KEY (generation)",
        ),
        (
            ("database_compatibility_declarations", "uq_database_compatibility_revision", "u"),
            "UNIQUE (revision_id)",
        ),
    )
)

_EXPECTED_COMPATIBILITY_TRIGGERS: Final = tuple(
    (
        relation,
        f"tr_{relation}_immutable",
        _IMMUTABILITY_ROUTINE,
        APPLICATION_SCHEMA,
        False,
        "O",
        27,
        True,
        True,
        0,
        0,
        "",
        True,
        True,
        False,
        False,
    )
    for relation in _RELATIONS
)

_EXPECTED_COMPATIBILITY_ROUTINES: Final = (
    (
        _IMMUTABILITY_ROUTINE,
        "",
        "trigger",
        "plpgsql",
        False,
        "v",
        False,
        False,
        True,
        None,
        "BEGIN RAISE EXCEPTION 'database compatibility history is append-only' "
        "USING ERRCODE = '42501'; END;",
    ),
)


async def compatibility_protocol_schema_matches_contract(connection: AsyncConnection) -> bool:
    """Collect exact protocol relation facts without deciding their use."""
    return await connection.run_sync(compatibility_protocol_schema_matches_contract_sync)


def compatibility_protocol_schema_matches_contract_sync(connection: Connection) -> bool:
    columns = connection.execute(
        text(
            "SELECT relation.relname, attribute.attname, "
            "format_type(attribute.atttypid, attribute.atttypmod), "
            "NOT attribute.attnotnull, "
            "pg_get_expr(default_value.adbin, default_value.adrelid) "
            "FROM pg_attribute AS attribute "
            "JOIN pg_class AS relation ON relation.oid = attribute.attrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
            "LEFT JOIN pg_attrdef AS default_value ON default_value.adrelid = relation.oid "
            "AND default_value.adnum = attribute.attnum "
            "WHERE namespace.nspname = :schema "
            "AND relation.relname IN "
            "('database_compatibility_declarations', 'database_compatibility_capabilities') "
            "AND attribute.attnum > 0 AND NOT attribute.attisdropped "
            "ORDER BY relation.relname, attribute.attnum"
        ),
        {"schema": APPLICATION_SCHEMA},
    )
    column_facts: tuple[ColumnFact, ...] = tuple(
        (row[0], row[1], row[2], row[3] is True, row[4]) for row in columns
    )
    return (
        column_facts == _EXPECTED_COMPATIBILITY_COLUMNS
        and constraint_rows(connection, _RELATIONS) == _EXPECTED_COMPATIBILITY_CONSTRAINTS
        and trigger_rows(connection, _RELATIONS) == _EXPECTED_COMPATIBILITY_TRIGGERS
        and routine_rows(connection, (_IMMUTABILITY_ROUTINE,)) == _EXPECTED_COMPATIBILITY_ROUTINES
    )

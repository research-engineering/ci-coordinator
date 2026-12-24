from __future__ import annotations

import json
from hashlib import sha256

import pytest
from alembic import command
from sqlalchemy import Connection, create_engine, text

from .conftest import alembic_config

pytestmark = pytest.mark.persistence

_LAST_RELEASED_REVISION = "20260926_0017"
# Append-only: a schema change after a release is a new revision, never an edit of these values.
_RELEASED_DECLARATIONS = (
    ("20260716_0001", "bf041595a29ddad2f1ca8acac7a159b42d462ef94a281f7315ed0710911a6d66"),
    ("20260901_0002", "5807087ac7f7bdeedb024f0b7c69a910617425882061a398041d01e9ef8e9f8e"),
    ("20260904_0003", "02e279558508a4701212366d7abaf79f77b9123c6c6859ca84a9b2e16fe91bf3"),
    ("20260906_0004", "1b834af64141415ff1144dcb02eaef689590221416b9c9debcbdf67be931aa2a"),
    ("20260906_0005", "f138c00ec5316c0b94b820e206cc4c89986a255d9a3d6503bde229be4f8be3bd"),
    ("20260907_0006", "2b34b03151c3e14fa62b85fd28c2d5c1d26714d7cd0fd075953d08338109d56a"),
    ("20260908_0007", "025868205c9066d54a1e99a38ee194cd685121b1cbed56b55084198c500d455a"),
    ("20260909_0008", "e5e98fabe633d43c52a77a6c2ed5800c3d321c652c8abb7056dace1263c41235"),
    ("20260909_0009", "d82e85445c5f7c517c4fefb37d90a0f9801c86e754176aaa6ed7f3981b4e60e8"),
    ("20260910_0010", "63010cd9533faa05ec6fa18ea6bc1d2e8a439e122d04116206ce1e6ccc96629a"),
    ("20260912_0011", "020daec7a681da9b0a741f109942cf9b9d9d0dfa8f0d728ed5707d305da0aa0c"),
    ("20260913_0012", "f13d7547220a90be2b7280a595fb2d0b8a4004a5dcae460966c7af30885665ee"),
    ("20260913_0013", "fdb014b674242bca1ecc35a5bf80a34270781f03698c12f2c8277704df5cb6b4"),
    ("20260915_0014", "2262a551225aa335c77e64d03273b73fcc7322a6acca0ebcd1c60ffb8407a139"),
    ("20260915_0015", "6330fbb3558e3167fa285e6d7ee59f757bc65039a854dfe3f0234ee806be88f9"),
    ("20260926_0016", "e675ed38e12ff7bab4f60c404ccd76572bc368fcbfbe7ac5df97603de8067457"),
    ("20260926_0017", "6af627dd441ba36c12372e71085f34c7f3b40d8a44debcd8f7ff8a67355852c8"),
)
_RELEASED_SCHEMA_SHA256 = "ab271b5958f3c96d2f2cc81977a62cbd14cc728b2d5cdc01b6db54116ac7e923"
_CATALOG_QUERIES = {
    "columns": """
        SELECT class.relname, attribute.attname, attribute.attnum,
               pg_catalog.format_type(attribute.atttypid, attribute.atttypmod),
               attribute.attnotnull, attribute.attidentity, attribute.attgenerated,
               attribute.attstorage, collation_row.collname,
               pg_catalog.pg_get_expr(default_row.adbin, default_row.adrelid)
        FROM pg_catalog.pg_attribute AS attribute
        JOIN pg_catalog.pg_class AS class ON class.oid = attribute.attrelid
        LEFT JOIN pg_catalog.pg_collation AS collation_row
            ON collation_row.oid = attribute.attcollation
        LEFT JOIN pg_catalog.pg_attrdef AS default_row
            ON default_row.adrelid = attribute.attrelid AND default_row.adnum = attribute.attnum
        WHERE class.relnamespace = 'ci_coordinator'::regnamespace
          AND class.relkind IN ('r', 'S') AND attribute.attnum > 0 AND NOT attribute.attisdropped
    """,
    "constraints": """
        SELECT class.relname, constraint_row.conname, constraint_row.convalidated,
               pg_catalog.pg_get_constraintdef(constraint_row.oid)
        FROM pg_catalog.pg_constraint AS constraint_row
        JOIN pg_catalog.pg_class AS class ON class.oid = constraint_row.conrelid
        WHERE class.relnamespace = 'ci_coordinator'::regnamespace
    """,
    "indexes": """
        SELECT class.relname, pg_catalog.pg_get_indexdef(class.oid)
        FROM pg_catalog.pg_class AS class
        WHERE class.relnamespace = 'ci_coordinator'::regnamespace AND class.relkind = 'i'
    """,
    "relations": """
        SELECT class.relname, class.relkind, class.relpersistence, class.relrowsecurity,
               class.reloptions
        FROM pg_catalog.pg_class AS class
        WHERE class.relnamespace = 'ci_coordinator'::regnamespace
    """,
    "routines": """
        SELECT routine.proname, pg_catalog.pg_get_functiondef(routine.oid)
        FROM pg_catalog.pg_proc AS routine
        WHERE routine.pronamespace = 'ci_coordinator'::regnamespace
    """,
    "triggers": """
        SELECT class.relname, trigger_row.tgname, trigger_row.tgenabled,
               pg_catalog.pg_get_triggerdef(trigger_row.oid)
        FROM pg_catalog.pg_trigger AS trigger_row
        JOIN pg_catalog.pg_class AS class ON class.oid = trigger_row.tgrelid
        WHERE class.relnamespace = 'ci_coordinator'::regnamespace AND NOT trigger_row.tgisinternal
    """,
}


def test_released_revisions_keep_their_declarations_and_schema(
    unmigrated_database_url: str,
) -> None:
    command.upgrade(alembic_config(unmigrated_database_url), _LAST_RELEASED_REVISION)
    engine = create_engine(unmigrated_database_url)
    try:
        with engine.connect() as connection:
            declarations = tuple(
                connection.execute(
                    text(
                        "SELECT revision_id, declaration_hash "
                        "FROM ci_coordinator.database_compatibility_declarations "
                        "ORDER BY generation"
                    )
                ).tuples()
            )
            schema = _schema_projection(connection)
    finally:
        engine.dispose()

    assert declarations == _RELEASED_DECLARATIONS
    assert sha256(schema).hexdigest() == _RELEASED_SCHEMA_SHA256


def _schema_projection(connection: Connection) -> bytes:
    connection.execute(text("SET LOCAL search_path = pg_catalog"))
    return json.dumps(
        {
            name: sorted(
                (list(row) for row in connection.execute(text(query)).tuples()),
                key=json.dumps,
            )
            for name, query in _CATALOG_QUERIES.items()
        },
        sort_keys=True,
    ).encode()

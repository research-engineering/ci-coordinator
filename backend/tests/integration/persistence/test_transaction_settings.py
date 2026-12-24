from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime

import psycopg
import pytest
from alembic import command
from psycopg import sql
from sqlalchemy import select, text, update

from ci_coordinator.ci_economics.history_commands import HistoryConfigured
from ci_coordinator.persistence.ci_history_control_codec import (
    decode_history_scan,
    encode_history_scan,
)
from ci_coordinator.persistence.compatibility_fence import (
    CompatibilityFenceMode,
    acquire_compatibility_fence,
)
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.migration_settings import to_psycopg_connection_string
from ci_coordinator.persistence.readiness import check_database_readiness
from ci_coordinator.persistence.runtime_principal_access import _configure_and_lock
from ci_coordinator.persistence.schema import ci_history_scans

from ._history_support import history_command, history_store
from .conftest import ALEMBIC_CONFIG_PATH, RUNTIME_ROLE, alembic_config

pytestmark = pytest.mark.persistence

_FOREIGN_SETTINGS = {
    "TimeZone": "America/New_York",
    "DateStyle": "SQL, DMY",
    "IntervalStyle": "sql_standard",
    "quote_all_identifiers": "on",
    "standard_conforming_strings": "off",
}
_FIXED_SETTINGS = {
    "TimeZone": "UTC",
    "DateStyle": "ISO, MDY",
    "IntervalStyle": "postgres",
    "quote_all_identifiers": "off",
    "standard_conforming_strings": "on",
}
_SHOW_SETTINGS = "SELECT " + ", ".join(
    f"pg_catalog.current_setting('{name}')" for name in _FOREIGN_SETTINGS
)
# New York repeats 01:00-02:00 local time here, so its two instants share one local reading.
_REPEATED_HOUR = datetime(2025, 11, 2, 5, 30, tzinfo=UTC)


@pytest.fixture
def foreign_role_defaults(postgres_database_url: str) -> Iterator[None]:
    role = sql.SQL("ROLE {}").format(sql.Identifier(RUNTIME_ROLE))
    _set_defaults(postgres_database_url, role)
    try:
        yield
    finally:
        with psycopg.connect(to_psycopg_connection_string(postgres_database_url)) as connection:
            connection.execute(sql.SQL("ALTER {} RESET ALL").format(role))


@pytest.mark.usefixtures("foreign_role_defaults")
def test_runtime_transactions_ignore_role_defaults(runtime_postgres_database_url: str) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with engine.connect() as connection:
                async with connection.begin():
                    await acquire_compatibility_fence(
                        connection, load_bundled_profile(), CompatibilityFenceMode.PARTICIPANT
                    )
                    inside = (await connection.execute(text(_SHOW_SETTINGS))).one()
                    assert tuple(inside) == tuple(_FIXED_SETTINGS.values())
                async with connection.begin():
                    outside = (await connection.execute(text(_SHOW_SETTINGS))).one()
                    assert tuple(outside) == tuple(_FOREIGN_SETTINGS.values())
            assert (await check_database_readiness(engine, ALEMBIC_CONFIG_PATH)).ready
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.usefixtures("foreign_role_defaults")
def test_schedule_inside_a_repeated_local_hour_is_claimed(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        owner = create_postgres_engine(postgres_database_url)
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = history_store(engine)
        try:
            assert isinstance(await store.configure_history(history_command()), HistoryConfigured)
            async with owner.begin() as connection:
                rows = (await connection.execute(select(ci_history_scans))).mappings().all()
                (state,) = (
                    state for state in map(decode_history_scan, rows) if state.lane == "backfill"
                )
                await connection.execute(
                    update(ci_history_scans)
                    .where(ci_history_scans.c.lane == state.lane)
                    .values(**encode_history_scan(replace(state, next_attempt_at=_REPEATED_HOUR)))
                )
            assert await store.claim_history(worker_id="a" * 64) is not None
        finally:
            await engine.dispose()
            await owner.dispose()

    asyncio.run(scenario())


def test_migration_and_access_transactions_ignore_database_defaults(
    unmigrated_database_url: str,
) -> None:
    conninfo = to_psycopg_connection_string(unmigrated_database_url)
    with psycopg.connect(conninfo) as connection:
        database = sql.SQL("DATABASE {}").format(sql.Identifier(connection.info.dbname))
    _set_defaults(unmigrated_database_url, database)

    command.upgrade(alembic_config(unmigrated_database_url), "head")

    with psycopg.connect(conninfo) as connection, connection.cursor() as cursor:
        assert cursor.execute(_SHOW_SETTINGS).fetchone() == tuple(_FOREIGN_SETTINGS.values())
        for exclusive in (False, True):
            _configure_and_lock(cursor, load_bundled_profile(), exclusive=exclusive)
            assert cursor.execute(_SHOW_SETTINGS).fetchone() == tuple(_FIXED_SETTINGS.values())
            connection.rollback()


def _set_defaults(database_url: str, target: sql.Composed) -> None:
    with psycopg.connect(to_psycopg_connection_string(database_url)) as connection:
        for name, value in _FOREIGN_SETTINGS.items():
            connection.execute(
                sql.SQL("ALTER {} SET {} TO {}").format(
                    target,
                    sql.Identifier(name),
                    sql.Literal(value),
                )
            )

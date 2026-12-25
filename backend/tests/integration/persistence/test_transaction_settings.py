from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from typing import LiteralString

import psycopg
import pytest
from alembic import command
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from psycopg import sql
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from ci_coordinator.ci_economics.history_commands import HistoryConfigured
from ci_coordinator.persistence import compatibility_profile
from ci_coordinator.persistence.ci_history_control_codec import (
    decode_history_scan,
    encode_history_scan,
)
from ci_coordinator.persistence.compatibility_fence import (
    CompatibilityFenceMode,
    acquire_compatibility_fence,
    configure_transaction_timeouts,
)
from ci_coordinator.persistence.compatibility_profile import (
    CompatibilityTimeouts,
    load_bundled_profile,
)
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.migration_settings import (
    config_parser_url,
    to_psycopg_connection_string,
)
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
    "bytea_output": "escape",
    "quote_all_identifiers": "on",
    "standard_conforming_strings": "off",
}
_FIXED_SETTINGS = {
    "TimeZone": "UTC",
    "DateStyle": "ISO, MDY",
    "IntervalStyle": "postgres",
    "bytea_output": "hex",
    "quote_all_identifiers": "off",
    "standard_conforming_strings": "on",
}
_SHOW_SETTINGS = "SELECT " + ", ".join(
    f"pg_catalog.current_setting('{name}')" for name in _FOREIGN_SETTINGS
)
_SHORT_TIMEOUTS = CompatibilityTimeouts(100, 900, 1_000)

type Execute = Callable[[LiteralString], object]
type TransactionBody = Callable[[Execute], object]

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
            assert isinstance(await store.claim_history(worker_id="a" * 64), tuple)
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


def _in_migration(database_url: str, body: TransactionBody) -> None:
    config = alembic_config(config_parser_url(database_url))
    script = ScriptDirectory.from_config(config)

    def run(_heads: object, context: MigrationContext) -> list[object]:
        connection = context.connection
        assert connection is not None
        body(lambda statement: connection.exec_driver_sql(statement).scalar_one())
        return []

    with EnvironmentContext(config, script, fn=run):
        script.run_env()


def _in_access_provisioning(database_url: str, body: TransactionBody) -> None:
    with (
        psycopg.connect(to_psycopg_connection_string(database_url)) as connection,
        connection.cursor() as cursor,
    ):
        _configure_and_lock(cursor, compatibility_profile.load_bundled_profile(), exclusive=True)
        body(lambda statement: _single_value(cursor.execute(statement)))


@pytest.mark.parametrize("run", (_in_migration, _in_access_provisioning))
def test_exclusive_transactions_read_rows_committed_while_they_waited_for_the_fence(
    postgres_database_url: str, run: Callable[[str, TransactionBody], None]
) -> None:
    profile = load_bundled_profile()
    database_url = _with_session_defaults(
        postgres_database_url, "-cdefault_transaction_isolation=serializable"
    )
    with (
        psycopg.connect(to_psycopg_connection_string(database_url)) as participant,
        psycopg.connect(
            to_psycopg_connection_string(postgres_database_url), autocommit=True
        ) as observer,
        ThreadPoolExecutor(1) as executor,
    ):
        assert _single_value(participant.execute("SHOW transaction_isolation")) == "serializable"
        participant.execute(
            "SELECT pg_advisory_xact_lock_shared(%s, %s)",
            (profile.fence_class_id, profile.fence_object_id),
        )
        transaction_id = _single_value(participant.execute("SELECT pg_current_xact_id()::text"))
        visible: list[object] = []
        waiting = executor.submit(
            run,
            database_url,
            lambda execute: visible.append(
                execute(
                    sql.SQL("SELECT pg_visible_in_snapshot({}::xid8, pg_current_snapshot())")
                    .format(sql.Literal(transaction_id))
                    .as_string()
                )
            ),
        )
        deadline = time.monotonic() + 10
        while not _single_value(
            observer.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
            )
        ):
            assert not waiting.done()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        participant.commit()
        waiting.result(timeout=30)
    assert visible == [True]


def _in_participant(database_url: str, body: TransactionBody) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(database_url)
        try:
            async with engine.begin() as connection:
                await configure_transaction_timeouts(connection, _SHORT_TIMEOUTS)
                await connection.run_sync(
                    lambda sync: body(
                        lambda statement: sync.exec_driver_sql(statement).scalar_one()
                    )
                )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("run", (_in_participant, _in_migration, _in_access_provisioning))
def test_the_profile_transaction_limit_replaces_a_longer_default(
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[str, TransactionBody], None],
) -> None:
    profile = replace(load_bundled_profile(), migration_timeouts=_SHORT_TIMEOUTS)
    monkeypatch.setattr(compatibility_profile, "load_bundled_profile", lambda: profile)
    database_url = _with_session_defaults(postgres_database_url, "-ctransaction_timeout=1h")
    completed: list[object] = []

    def body(execute: Execute) -> None:
        assert execute("SHOW transaction_timeout") == "1s"
        completed.append(execute("SELECT pg_sleep(0.6)"))
        execute("SELECT pg_sleep(0.6)")

    with pytest.raises((psycopg.Error, DBAPIError), match="transaction timeout"):
        run(database_url, body)
    assert len(completed) == 1


def _with_session_defaults(database_url: str, options: str) -> str:
    return (
        make_url(database_url)
        .update_query_dict({"options": options})
        .render_as_string(hide_password=False)
    )


def _single_value(cursor: psycopg.Cursor) -> object:
    row = cursor.fetchone()
    assert row is not None
    return row[0]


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

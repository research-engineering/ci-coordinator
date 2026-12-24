import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from ci_economics.archive_factories import (
    ARCHIVE_TIME,
    archived_statistics,
    history_dataset,
    history_scan,
)
from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError

from ci_coordinator.ci_economics.history_commands import (
    ConfigureHistory,
    HistoryConfigurationConflict,
    HistoryConfigurationInvalid,
    HistoryConfigured,
)
from ci_coordinator.ci_economics.ports import CiEconomicsStoreUnavailable
from ci_coordinator.persistence._schema_ci_history_archive import ci_history_attempts
from ci_coordinator.persistence._schema_ci_history_control import (
    ci_history_datasets,
    ci_history_scans,
)
from ci_coordinator.persistence.ci_history_configuration_store import _validate_receipt
from ci_coordinator.persistence.ci_history_state_store import (
    load_history_dataset,
    load_history_scan,
)
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.schema import audit_events

from ._history_support import history_command, history_page, history_store

pytestmark = pytest.mark.persistence


@pytest.mark.parametrize(
    "bound", ["9999-01-01T00:00:00Z", "0202-06-01T00:00:00Z", "2017-12-31T23:59:59Z"]
)
def test_impossible_initial_population_is_invalid_without_persisting_audit_or_configuration(
    runtime_postgres_database_url: str, bound: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        command = ConfigureHistory.model_validate(
            {**history_command().model_dump(), "initialCreatedFrom": bound}
        )
        try:
            assert (
                await history_store(engine).configure_history(command)
                == HistoryConfigurationInvalid()
            )
            async with engine.connect() as connection:
                for table in (audit_events, ci_history_datasets, ci_history_scans):
                    assert await connection.scalar(select(func.count()).select_from(table)) == 0
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_import_starts_no_earlier_than_the_first_possible_actions_run(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = history_store(engine)
        command = history_command()

        def expansion(bound: str) -> ConfigureHistory:
            return ConfigureHistory.model_validate(
                {
                    **command.model_dump(),
                    "expectedRevision": 1,
                    "initialCreatedFrom": None,
                    "expandCreatedFrom": bound,
                    "operationId": "expand",
                }
            )

        try:
            assert isinstance(await store.configure_history(command), HistoryConfigured)
            assert (
                await store.configure_history(expansion("2017-12-31T23:59:59Z"))
                == HistoryConfigurationInvalid()
            )
            unchanged = (await store.history_status(command.scope)).dataset
            assert unchanged is not None and unchanged.configuration_revision == 1
            floor = expansion("2018-01-01T00:00:00Z")
            assert isinstance(await store.configure_history(floor), HistoryConfigured)
            status = await store.history_status(command.scope)
            assert status.scan is not None
            assert status.scan.checkpoint.cursor.created_from == datetime(2018, 1, 1, tzinfo=UTC)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_configuration_replay_cannot_rewind_a_pause_or_restore_the_old_claim(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        adapter = history_store(engine)
        original = history_command()
        try:
            first = await adapter.configure_history(original)
            assert isinstance(first, HistoryConfigured) and not first.replayed
            acquired = await adapter.claim_history(worker_id="a" * 64)
            assert isinstance(acquired, tuple)
            pause = ConfigureHistory.model_validate(
                {
                    **original.model_dump(),
                    "expectedRevision": 1,
                    "initialCreatedFrom": None,
                    "operationId": "pause-history",
                    "configuration": {**original.configuration.model_dump(), "enabled": False},
                }
            )
            paused = await adapter.configure_history(pause)
            assert isinstance(paused, HistoryConfigured) and paused.snapshot.state == "paused"
            assert await adapter.configure_history(original) == HistoryConfigured(
                first.snapshot, replayed=True
            )
            assert await adapter.claim_history(worker_id="a" * 64) is None
            assert await adapter.defer_history(acquired[1], "provider_unavailable") == "claim_lost"
            for patch, reason in [
                ({"operationId": "stale-operation"}, "revision_conflict"),
                ({"actor": "operator-2"}, "operation_conflict"),
            ]:
                result = await adapter.configure_history(
                    ConfigureHistory.model_validate({**original.model_dump(), **patch})
                )
                assert isinstance(result, HistoryConfigurationConflict) and result.reason == reason
            async with engine.connect() as connection:
                dataset = await load_history_dataset(connection, original.scope)
                scan = await load_history_scan(connection, original.scope)
                assert dataset == paused.snapshot
                assert scan is not None and scan.lease is None
                assert scan.configuration_revision == paused.snapshot.configuration_revision
                assert scan.checkpoint == acquired[1].state.checkpoint
                assert await connection.scalar(select(func.count()).select_from(audit_events)) == 2
                assert (
                    await connection.scalar(select(func.count()).select_from(ci_history_datasets))
                    == 1
                )
                assert (
                    await connection.scalar(select(func.count()).select_from(ci_history_scans)) == 2
                )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_expansion_waits_for_pending_work_and_preserves_existing_contributions(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        store = history_store(engine)
        initial = history_command()
        earlier = ARCHIVE_TIME - timedelta(days=30)
        expansion = ConfigureHistory.model_validate(
            {
                **initial.model_dump(),
                "expectedRevision": 1,
                "initialCreatedFrom": None,
                "expandCreatedFrom": earlier.isoformat(),
                "operationId": "expand-history",
            }
        )
        try:
            assert isinstance(await store.configure_history(initial), HistoryConfigured)
            assert (
                await store.configure_history(
                    ConfigureHistory.model_validate(
                        {
                            **expansion.model_dump(),
                            "expandCreatedFrom": ARCHIVE_TIME.isoformat(),
                            "operationId": "non-earlier-history",
                        }
                    )
                )
                == HistoryConfigurationInvalid()
            )
            page = await store.claim_history(worker_id="a" * 64)
            assert isinstance(page, tuple)
            assert await store.record_history_page(page[1], history_page(page[1])) == "applied"
            assert await store.configure_history(expansion) == HistoryConfigurationConflict(
                "pending_work"
            )
            async with engine.connect() as connection:
                scan = await load_history_scan(connection, initial.scope)
                assert scan is not None and scan.checkpoint.pending is not None
                assert await connection.scalar(select(func.count()).select_from(audit_events)) == 1

            attempt = await store.claim_history(worker_id="a" * 64)
            assert isinstance(attempt, tuple)
            assert (
                await store.record_history_statistics(attempt[1], archived_statistics())
                == "applied"
            )
            old_claim = await store.claim_history(worker_id="a" * 64)
            assert isinstance(old_claim, tuple)
            async with engine.connect() as connection:
                recent_before = await load_history_scan(connection, initial.scope, lane="discovery")
                first_import = await connection.scalar(
                    select(ci_history_attempts.c.first_imported_at)
                )
                assert recent_before is not None and first_import is not None
            committed = await store.configure_history(expansion)
            assert isinstance(committed, HistoryConfigured) and not committed.replayed
            assert committed.snapshot.configuration_revision == 2
            assert committed.snapshot.usage.attempts == 1
            assert await store.defer_history(old_claim[1], "provider_unavailable") == "claim_lost"
            assert await store.configure_history(expansion) == HistoryConfigured(
                committed.snapshot, replayed=True
            )
            async with engine.connect() as connection:
                dataset = await load_history_dataset(connection, initial.scope)
                scan = await load_history_scan(connection, initial.scope)
                recent_after = await load_history_scan(connection, initial.scope, lane="discovery")
                assert dataset == committed.snapshot
                assert scan is not None and scan.checkpoint.cursor.created_from == earlier
                assert scan.checkpoint.pending is None and scan.lease is None
                assert recent_after is not None
                assert recent_after.checkpoint == recent_before.checkpoint
                assert recent_after.recent == recent_before.recent
                assert (
                    await connection.scalar(select(ci_history_attempts.c.first_imported_at))
                    == first_import
                )
                assert await connection.scalar(select(func.count()).select_from(audit_events)) == 2
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_expansion_replay_requires_the_current_lower_bound_to_cover_its_receipt() -> None:
    snapshot = replace(history_dataset(), configuration_revision=2)
    command = ConfigureHistory.model_validate(
        {
            "installationId": snapshot.scope.installation_id,
            "repositoryId": snapshot.scope.repository_id,
            "expectedRevision": 1,
            "configuration": snapshot.configuration,
            "initialCreatedFrom": None,
            "expandCreatedFrom": (ARCHIVE_TIME - timedelta(days=400)).isoformat(),
            "rescan": False,
            "operationId": "expand-replay-bound",
            "actor": "operator-1",
        }
    )

    _validate_receipt(command, snapshot, snapshot, history_scan(snapshot, days=500))
    with pytest.raises(ValueError, match="current population bound"):
        _validate_receipt(command, snapshot, snapshot, history_scan(snapshot, days=365))


@pytest.mark.parametrize("relation", ["audit_events", "ci_history_datasets", "ci_history_scans"])
def test_configuration_failure_rolls_back_audit_dataset_and_scan_together(
    runtime_postgres_database_url: str,
    relation: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        adapter = history_store(engine)
        injected = False

        def reject_write(
            _connection: object, _cursor: object, statement: str, *_args: object
        ) -> None:
            nonlocal injected
            if statement.startswith(f"INSERT INTO ci_coordinator.{relation} "):
                injected = True
                raise SQLAlchemyError("injected history configuration failure")

        try:
            event.listen(engine.sync_engine, "after_cursor_execute", reject_write)
            try:
                with pytest.raises(CiEconomicsStoreUnavailable):
                    await adapter.configure_history(history_command())
            finally:
                event.remove(engine.sync_engine, "after_cursor_execute", reject_write)
            assert injected
            async with engine.connect() as connection:
                for table in (audit_events, ci_history_datasets, ci_history_scans):
                    assert await connection.scalar(select(func.count()).select_from(table)) == 0
            result = await adapter.configure_history(history_command())
            assert isinstance(result, HistoryConfigured) and not result.replayed
            assert result.snapshot.configuration_revision == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())

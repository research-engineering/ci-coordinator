from ci_economics.archive_factories import ARCHIVE_TIME, archived_statistics, history_dataset
from sqlalchemy.ext.asyncio import AsyncEngine

from ci_coordinator.ci_economics.discovery import ProviderObservationPage, ProviderRunDiscoveryPage
from ci_coordinator.ci_economics.history_commands import ConfigureHistory
from ci_coordinator.ci_economics.history_scan import HistoryClaim
from ci_coordinator.ci_economics.sources import ProviderRunCollectionSource
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.persistence.ci_history_adapters import TransactionalHistoryStore
from ci_coordinator.persistence.ci_history_state_store import (
    history_database_time,
    load_history_dataset,
    lock_history_scope,
)
from ci_coordinator.persistence.ci_history_statistics_store import store_history_statistics
from ci_coordinator.persistence.ci_history_unit_of_work import PostgresHistoryUnitOfWork


def history_command() -> ConfigureHistory:
    dataset = history_dataset()
    return ConfigureHistory(
        installationId=dataset.scope.installation_id,
        repositoryId=dataset.scope.repository_id,
        expectedRevision=0,
        configuration=dataset.configuration,
        initialCreatedFrom=ARCHIVE_TIME.isoformat(),
        rescan=False,
        operationId="enable-history",
        actor="operator-1",
    )


def history_store(engine: AsyncEngine) -> TransactionalHistoryStore:
    return TransactionalHistoryStore(lambda: PostgresHistoryUnitOfWork(engine))


def history_page(claim: HistoryClaim) -> ProviderObservationPage:
    cursor = claim.state.checkpoint.cursor
    statistics = archived_statistics()
    return ProviderObservationPage(
        ProviderRunDiscoveryPage(
            cursor.scope,
            cursor.window,
            cursor.page_number,
            1,
            (
                ProviderRunCollectionSource(
                    statistics.attempt.to_attempt(), ARCHIVE_TIME, "2026-03-10", "b" * 64
                ),
            ),
            "exhausted",
        ),
        (statistics.workflow_id,),
    )


async def archive_another_run(engine: AsyncEngine, scope: RepositoryScope, run_id: int) -> None:
    """Archive one more completed run, as an import does between two administrator requests."""
    source = archived_statistics()
    source = source.model_copy(
        update={"attempt": source.attempt.model_copy(update={"workflow_run_id": run_id})}
    )
    async with engine.begin() as connection:
        await lock_history_scope(connection, scope)
        dataset = await load_history_dataset(connection, scope, locked=True)
        assert dataset is not None
        now = await history_database_time(connection)
        _, outcome = await store_history_statistics(connection, dataset, source, now=now)
        assert outcome == "recorded"

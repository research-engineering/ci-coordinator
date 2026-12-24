from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from ci_economics.archive_analytics_factories import analytics_query
from ci_economics.archive_factories import ARCHIVE_TIME, history_dataset
from ci_economics.gap_recovery_factories import gap_command
from ci_economics.purpose_configuration_factories import purpose_command, purpose_query
from sqlalchemy.exc import SQLAlchemyError

from ci_coordinator.ci_economics.history_commands import ConfigureHistory
from ci_coordinator.ci_economics.history_read import HistoryReadQuery
from ci_coordinator.ci_economics.history_retention_commands import (
    ApplyHistoryRetention,
    HistoryRetentionSelection,
)
from ci_coordinator.ci_economics.ports import CiEconomicsStoreUnavailable
from ci_coordinator.persistence.analytics_purpose_store import TransactionalPurposeSettingsStore
from ci_coordinator.persistence.ci_history_analytics import TransactionalHistoryAnalyticsStore
from ci_coordinator.persistence.ci_history_read_adapters import TransactionalHistoryReadStore
from ci_coordinator.persistence.errors import StoreUnavailable

_SCOPE = history_dataset().scope
_SELECTION = HistoryRetentionSelection.model_validate(
    {
        "installationId": 101,
        "repositoryId": 202,
        "generation": 1,
        "configurationRevision": 1,
        "dataRevision": 1,
        "defaultRevision": 1,
        "importedThrough": ARCHIVE_TIME.isoformat(),
        "action": "erase_details",
        "keys": [{"workflowRunId": 303, "runAttempt": 1}],
    }
)
_CONFIGURE = ConfigureHistory(
    installationId=101,
    repositoryId=202,
    expectedRevision=0,
    configuration=history_dataset().configuration,
    initialCreatedFrom=ARCHIVE_TIME.isoformat(),
    rescan=False,
    operationId="configure-history",
    actor="operator",
)
type _Begin = Callable[[], Any]
_REQUESTS: dict[str, Callable[[_Begin], Awaitable[object]]] = {
    "configure": lambda begin: TransactionalHistoryReadStore(begin).configure_history(_CONFIGURE),
    "status": lambda begin: TransactionalHistoryReadStore(begin).history_status(_SCOPE),
    "repair": lambda begin: TransactionalHistoryReadStore(begin).repair_history_gaps(gap_command()),
    "read": lambda begin: TransactionalHistoryReadStore(begin).read_history(
        HistoryReadQuery(installationId=101, repositoryId=202, generation=1, kind="records"), None
    ),
    "preview": lambda begin: TransactionalHistoryReadStore(begin).preview_retention(_SELECTION),
    "apply": lambda begin: TransactionalHistoryReadStore(begin).apply_retention(
        ApplyHistoryRetention(
            selection=_SELECTION, reviewedDigest="a" * 64, operationId="apply", actor="operator"
        )
    ),
    "analytics": lambda begin: TransactionalHistoryAnalyticsStore(begin).read_analytics(
        analytics_query()
    ),
    "settings read": lambda begin: TransactionalPurposeSettingsStore(begin).read_settings(
        purpose_query()
    ),
    "settings write": lambda begin: TransactionalPurposeSettingsStore(begin).configure_settings(
        purpose_command()
    ),
}


class _FailingTransaction:
    """Open a transaction whose first use of the connection fails."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self) -> "_FailingTransaction":
        return self

    async def __aexit__(self, *_error: object) -> None:
        return None

    @property
    def history_connection(self) -> object:
        raise self._error


def _begin(error: Exception) -> _Begin:
    return lambda: cast(Any, _FailingTransaction(error))


@pytest.mark.parametrize("request_name", _REQUESTS)
async def test_request_storage_separates_defects_from_unavailable_evidence(
    request_name: str,
) -> None:
    operation = _REQUESTS[request_name]
    with pytest.raises(TypeError, match="defect"):
        await operation(_begin(TypeError("defect")))
    for failure in (
        StoreUnavailable("offline"),
        SQLAlchemyError("offline"),
        ValueError("stored evidence is contradictory"),
    ):
        with pytest.raises(CiEconomicsStoreUnavailable) as unavailable:
            await operation(_begin(failure))
        assert unavailable.value.__cause__ is failure


async def test_background_storage_defect_fails_one_item() -> None:
    store = TransactionalHistoryReadStore(_begin(TypeError("defect")))
    with pytest.raises(CiEconomicsStoreUnavailable):
        await store.claim_history(worker_id="a" * 64)

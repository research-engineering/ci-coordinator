from collections.abc import Awaitable, Callable
from typing import Final, Protocol

from ci_coordinator.app.ci_economics import (
    CiEconomicsReadForbidden,
    CiEconomicsReadUnavailable,
)
from ci_coordinator.app.ci_economics_access import run_authorized
from ci_coordinator.ci_economics.history_administration import (
    HistoryAdministrationStore,
    HistoryStatus,
)
from ci_coordinator.ci_economics.history_commands import (
    ConfigureHistory,
    HistoryConfigurationConflict,
    HistoryConfigurationInvalid,
    HistoryConfigurationResult,
    HistoryConfigured,
)
from ci_coordinator.ci_economics.history_gap_recovery import (
    HistoryGapRepairResult,
    RepairHistoryGaps,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.config_control.contracts import ScopeAuthorizer

HISTORY_ADMINISTRATION_DEADLINE_SECONDS: Final = 20
type HistoryAccessFailure = CiEconomicsReadForbidden | CiEconomicsReadUnavailable
type HistoryConfigurationOutcome = HistoryConfigurationResult | HistoryAccessFailure
type HistoryStatusOutcome = HistoryStatus | HistoryAccessFailure


class CiHistoryAdministrationUseCase(Protocol):
    async def configure(self, command: ConfigureHistory) -> HistoryConfigurationOutcome: ...

    async def status(self, *, actor: str, scope: RepositoryScope) -> HistoryStatusOutcome: ...

    async def repair(
        self, command: RepairHistoryGaps
    ) -> HistoryGapRepairResult | HistoryAccessFailure: ...


class CiHistoryAdministrationService:
    def __init__(self, *, authorizer: ScopeAuthorizer, store: HistoryAdministrationStore) -> None:
        self._authorizer = authorizer
        self._store = store

    async def configure(self, command: ConfigureHistory) -> HistoryConfigurationOutcome:
        if type(command) is not ConfigureHistory:
            raise TypeError("history configuration requires an exact command")
        command = ConfigureHistory.model_validate(command)
        result = await self._authorized(
            command.actor, command.scope, lambda: self._store.configure_history(command)
        )
        if type(result) in {
            CiEconomicsReadForbidden,
            CiEconomicsReadUnavailable,
            HistoryConfigurationConflict,
            HistoryConfigurationInvalid,
        }:
            return result
        if type(result) is HistoryConfigured and (
            result.snapshot.scope == command.scope
            and result.snapshot.configuration_revision == command.expected_revision + 1
            and result.snapshot.configuration == command.configuration
        ):
            return result
        raise RuntimeError("history store returned an undeclared or foreign configuration outcome")

    async def status(self, *, actor: str, scope: RepositoryScope) -> HistoryStatusOutcome:
        result = await self._authorized(actor, scope, lambda: self._store.history_status(scope))
        if type(result) in {CiEconomicsReadForbidden, CiEconomicsReadUnavailable}:
            return result
        if type(result) is HistoryStatus and result.scope == scope:
            return result
        raise RuntimeError("history store returned an undeclared or foreign status")

    async def repair(
        self, command: RepairHistoryGaps
    ) -> HistoryGapRepairResult | HistoryAccessFailure:
        command = RepairHistoryGaps.model_validate(command)
        result = await self._authorized(
            command.actor, command.scope, lambda: self._store.repair_history_gaps(command)
        )
        if isinstance(result, (CiEconomicsReadForbidden, CiEconomicsReadUnavailable)):
            return result
        result = HistoryGapRepairResult.model_validate(result)
        if result.operation_id != command.operation_id or (
            result.receipt is not None and result.receipt.request != command.request
        ):
            raise RuntimeError("history gap repair receipt crosses command scope")
        return result

    async def _authorized[T](
        self, actor: str, scope: RepositoryScope, operation: Callable[[], Awaitable[T]]
    ) -> T | HistoryAccessFailure:
        return await run_authorized(
            self._authorizer,
            actor=actor,
            scope=scope,
            deadline_seconds=HISTORY_ADMINISTRATION_DEADLINE_SECONDS,
            operation=operation,
        )

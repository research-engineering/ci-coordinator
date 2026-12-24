from collections.abc import Callable
from typing import Protocol

from ci_coordinator.app.ci_economics import (
    CiEconomicsReadForbidden,
    CiEconomicsReadUnavailable,
)
from ci_coordinator.app.ci_economics_access import run_authorized
from ci_coordinator.ci_economics.archive_analytics import summarize_archive
from ci_coordinator.ci_economics.archive_analytics_models import (
    AnalyticsQuery,
    AnalyticsRead,
    AnalyticsReport,
    AnalyticsSnapshot,
    AnalyticsUnavailable,
    PurposeMapping,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.config_control.contracts import ScopeAuthorizer

ANALYTICS_DEADLINE_SECONDS = 20
type AnalyticsOutcome = (
    AnalyticsReport | AnalyticsUnavailable | CiEconomicsReadForbidden | CiEconomicsReadUnavailable
)


class HistoryAnalyticsStore(Protocol):
    async def read_analytics(
        self, query: AnalyticsQuery, mapping: PurposeMapping | None
    ) -> AnalyticsRead | AnalyticsUnavailable: ...


class CiHistoryAnalyticsUseCase(Protocol):
    async def read(self, *, actor: str, query: AnalyticsQuery) -> AnalyticsOutcome: ...


class CiHistoryAnalyticsService:
    def __init__(
        self,
        *,
        authorizer: ScopeAuthorizer,
        store: HistoryAnalyticsStore,
        purpose_mapping: Callable[[RepositoryScope, int], PurposeMapping | None] | None = None,
    ) -> None:
        self._authorizer = authorizer
        self._store = store
        self._purpose_mapping = purpose_mapping

    async def read(self, *, actor: str, query: AnalyticsQuery) -> AnalyticsOutcome:
        query = AnalyticsQuery.model_validate(query)
        return await run_authorized(
            self._authorizer,
            actor=actor,
            scope=query.scope,
            deadline_seconds=ANALYTICS_DEADLINE_SECONDS,
            operation=lambda: self._analyze(query),
        )

    async def _analyze(self, query: AnalyticsQuery) -> AnalyticsReport | AnalyticsUnavailable:
        mapping = (
            None
            if self._purpose_mapping is None
            else self._purpose_mapping(query.scope, query.generation)
        )
        if mapping is not None:
            mapping = PurposeMapping.model_validate(mapping)
            if (mapping.installation_id, mapping.repository_id, mapping.generation) != (
                query.installation_id,
                query.repository_id,
                query.generation,
            ):
                raise RuntimeError("purpose mapping crosses analytics query scope")
        stored = await self._store.read_analytics(query, mapping)
        if type(stored) is AnalyticsUnavailable:
            return AnalyticsUnavailable.model_validate(stored)
        if type(stored) is not AnalyticsRead:
            raise RuntimeError("archive analytics store returned an undeclared outcome")
        snapshot = AnalyticsSnapshot.model_validate(stored.snapshot)
        if snapshot.query != query or (mapping is not None and snapshot.mapping != mapping):
            raise RuntimeError("archive analytics response crosses query scope")
        return summarize_archive(snapshot, collection_incomplete=stored.collection_incomplete)

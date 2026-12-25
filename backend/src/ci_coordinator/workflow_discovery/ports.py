"""Capabilities required by the workflow-discovery use case."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.workflow_discovery.outcomes import (
    SnapshotAnalysisOutcome,
    SnapshotReadOutcome,
    WorkflowDiscoveryOutcome,
)
from ci_coordinator.workflow_discovery.source import RepositoryWorkflowSnapshot


class WorkflowDiscoveryUseCase(Protocol):
    async def __call__(
        self,
        *,
        actor: str,
        scope: RepositoryScope,
        revision: str | None,
    ) -> WorkflowDiscoveryOutcome: ...


class WorkflowSnapshotReader(Protocol):
    def read(
        self,
        *,
        scope: RepositoryScope,
        revision: str | None,
    ) -> AbstractAsyncContextManager[SnapshotReadOutcome]:
        """Hold the snapshot admission until the returned context closes."""
        ...


type WorkflowSnapshotAnalysis = Callable[
    [RepositoryWorkflowSnapshot, bool],
    Awaitable[SnapshotAnalysisOutcome],
]

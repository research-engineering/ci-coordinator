"""Process isolation for CPU-bound analysis of one workflow snapshot."""

from __future__ import annotations

from anyio import BrokenWorkerProcess, CapacityLimiter
from anyio import to_process as _to_process

from ci_coordinator.workflow_discovery import (
    RepositoryWorkflowSnapshot,
    SnapshotAnalysisOutcome,
    WorkflowDiscoveryUnavailable,
    analyze_workflow_snapshot,
)


async def analyze_workflow_snapshot_in_worker(
    snapshot: RepositoryWorkflowSnapshot,
    default_branch_head: bool,
) -> SnapshotAnalysisOutcome:
    """Run one cancellable analysis; the held snapshot admission bounds concurrency."""
    try:
        return await _to_process.run_sync(
            analyze_workflow_snapshot,
            snapshot,
            default_branch_head,
            cancellable=True,
            limiter=CapacityLimiter(1),
        )
    except (BrokenWorkerProcess, OSError):
        return WorkflowDiscoveryUnavailable("unavailable")

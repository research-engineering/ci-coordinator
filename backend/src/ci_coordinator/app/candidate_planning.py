"""Deterministic candidate planning from one active configuration epoch."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import datetime
from typing import Protocol

from ci_coordinator.app.dynamic_plan import DynamicPlanCommand
from ci_coordinator.config_control.planning_projection import (
    DynamicCiPlanningProjection,
    project_dynamic_ci_planning,
)
from ci_coordinator.config_epochs import ActiveConfigEpochSnapshot
from ci_coordinator.identity_admission import workflow_path_from_ref
from ci_coordinator.observability import (
    PlannerFallbackReason,
    PlannerOmissionState,
    RuntimeDiagnosticObserver,
    RuntimeMetrics,
)
from ci_coordinator.plan_issuance import PlanRequest
from ci_coordinator.planning_core import (
    DeterministicPlan,
    PlanningPolicy,
    PlanningRejected,
    full_ci_fallback_plan,
    plan,
)
from ci_coordinator.repo_context import PlanningInput, PolicySnapshot
from ci_coordinator.repo_context.freshness import PathMatchLimitExceeded, PathPatternMatcher
from ci_coordinator.verification_core import VerifiedPlan, verify


class LoadedRepositoryContext(Protocol):
    @property
    def planning_input(self) -> PlanningInput: ...


class RepositoryContextProvider(Protocol):
    async def load(
        self,
        request: PlanRequest,
        projection: DynamicCiPlanningProjection | PolicySnapshot,
    ) -> LoadedRepositoryContext: ...


class BaseRevisionVerifier(Protocol):
    async def is_verified(
        self,
        request: PlanRequest,
        *,
        workflow_path: str,
        policy_activated_at: datetime,
    ) -> bool:
        """Tell whether the base commit passed this workflow under the active policy."""
        ...


class DeterministicCandidatePlanner:
    """Build a verified candidate or withhold it so issuance falls back to Full CI."""

    def __init__(
        self,
        contexts: RepositoryContextProvider,
        runtime_metrics: RuntimeMetrics | None = None,
        diagnostics: RuntimeDiagnosticObserver | None = None,
        *,
        base_revisions: BaseRevisionVerifier | None = None,
    ) -> None:
        self._contexts = contexts
        self._base_revisions = base_revisions
        self._runtime_metrics = runtime_metrics
        self._diagnostics = diagnostics

    async def build_candidate(
        self,
        command: DynamicPlanCommand,
        active_epoch: ActiveConfigEpochSnapshot,
    ) -> VerifiedPlan | None:
        projection = project_dynamic_ci_planning(active_epoch.draft)
        if projection is None:
            return None
        policy = PlanningPolicy.from_projection(projection)
        try:
            context = await self._contexts.load(command.request, projection)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self._runtime_metrics is not None:
                self._runtime_metrics.planning_unavailable("candidate", "candidate_exception")
            if self._diagnostics is not None:
                self._diagnostics.unexpected_failure("candidate_context", error)
            return None
        deterministic = plan(context.planning_input, policy)
        if isinstance(deterministic, PlanningRejected):
            deterministic = full_ci_fallback_plan(
                context.planning_input,
                policy,
                "planner_rejected:" + ";".join(deterministic.reasons),
            )
        elif deterministic.omitted_obligations and not await self._base_admits_omission(
            command, active_epoch
        ):
            deterministic = full_ci_fallback_plan(
                context.planning_input, policy, "base_revision_unverified"
            )
        verified = verify(context.planning_input, policy, deterministic)
        if self._runtime_metrics is not None:
            # The verifier keeps an admitted plan and replaces a rejected one.
            if verified.source_plan != deterministic:
                self._runtime_metrics.verifier_rejection(verified.fallback.reason)
            elif deterministic.fallback.triggered:
                self._runtime_metrics.planner_fallback(
                    _planner_fallback_reason(context.planning_input, deterministic)
                )
            else:
                for state in _omission_states(context.planning_input, verified):
                    self._runtime_metrics.planner_omission(state)
        return verified

    async def _base_admits_omission(
        self,
        command: DynamicPlanCommand,
        active_epoch: ActiveConfigEpochSnapshot,
    ) -> bool:
        """Require the base an omission is relative to be known good for this event.

        Repository context already binds a pull request to the default branch. The base
        of a push or merge group is only the preceding commit, which may itself have
        failed or never have run.
        """
        if command.request.event_name == "pull_request":
            return True
        workflow_path = workflow_path_from_ref(
            repository=command.identity.repository,
            workflow_ref=command.identity.workflow_ref,
        )
        if (
            self._base_revisions is None
            or workflow_path is None
            or active_epoch.activated_at is None
        ):
            return False
        try:
            return await self._base_revisions.is_verified(
                command.request,
                workflow_path=workflow_path,
                policy_activated_at=active_epoch.activated_at,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self._runtime_metrics is not None:
                self._runtime_metrics.planning_unavailable("candidate", "candidate_exception")
            if self._diagnostics is not None:
                self._diagnostics.unexpected_failure("candidate_context", error)
            return False


def _planner_fallback_reason(
    planning_input: PlanningInput,
    candidate: DeterministicPlan,
) -> PlannerFallbackReason:
    reason = candidate.fallback.reason or ""
    if planning_input.full_ci_invalidating:
        return "context_invalidated"
    if reason == "base_revision_unverified":
        return "base_revision_unverified"
    if reason == "path_match_limit_exceeded":
        return "path_match_limit_exceeded"
    return "unknown_changed_paths" if reason.startswith("unknown changed paths: ") else "other"


def _omission_states(
    planning_input: PlanningInput,
    verified: VerifiedPlan,
) -> Iterator[PlannerOmissionState]:
    """Compare omitted checks with the graph after planning, within a separate work limit."""

    matcher = PathPatternMatcher()
    graph_paths = tuple(node.path for node in planning_input.dependency_graph.nodes)
    obligations = {item.obligation_id: item for item in verified.catalog.obligations}
    for omitted in verified.omitted_obligations:
        patterns = obligations[omitted.obligation_id].responsibility_paths
        try:
            all_matched = all(
                next(matcher.matches(pattern, graph_paths), None) is not None
                for pattern in patterns
            )
        except PathMatchLimitExceeded:
            yield "not_compared"
        else:
            yield "paths_matched" if all_matched else "path_unmatched"

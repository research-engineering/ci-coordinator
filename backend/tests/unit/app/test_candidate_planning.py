from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Literal, Never

import pytest
from package_b_support import HEAD_SHA, make_input
from planning_command_support import dynamic_plan_command as _command
from prometheus_support import prometheus_samples

from ci_coordinator.app import (
    DeterministicCandidatePlanner,
    DynamicPlanCommand,
    candidate_planning,
)
from ci_coordinator.config_control import ValidatedEpochDraft, admit_policy_document
from ci_coordinator.config_control.planning_projection import (
    DynamicCiPlanningProjection,
    project_dynamic_ci_planning,
)
from ci_coordinator.config_epochs import ActiveConfigEpoch, ActiveConfigEpochSnapshot
from ci_coordinator.integrations.github.repository_context import (
    GitHubRepositoryContextProvider,
)
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.plan_issuance import PlanRequest
from ci_coordinator.planning_core import planner as planner_module
from ci_coordinator.repo_context import (
    DEPENDENCY_GRAPH_PATH,
    DependencyGraphArtifact,
    DependencyGraphNode,
    DiffBuildInput,
    DiffFileChangeInput,
    DiffSource,
    GraphProvenance,
    PlanningInput,
    PolicySnapshot,
    RepositoryEpoch,
    build_dependency_graph,
    build_diff_context,
    build_planning_input,
)
from ci_coordinator.repo_context.freshness import PathPatternMatcher

NOW = datetime(2026, 7, 15, tzinfo=UTC)
type _Event = Literal["pull_request", "push", "merge_group"]


class _UnavailableTransportFactory:
    def for_installation(self, installation_id: int, *, repository_id: int | None) -> Never:
        assert type(installation_id) is int and type(repository_id) is int
        raise RuntimeError("provider unavailable")


class _FailingContexts:
    def __init__(self, failure: BaseException) -> None:
        self._failure = failure
        self.calls = 0

    async def load(self, request: object, projection: object) -> Never:
        del request, projection
        self.calls += 1
        raise self._failure


@dataclass(frozen=True)
class _Context:
    planning_input: PlanningInput


@dataclass(frozen=True)
class _AdmittedContexts:
    changed_path: str
    graph_sha: str
    backend_path: str = "backend/service.py"

    async def load(
        self, request: object, projection: DynamicCiPlanningProjection | PolicySnapshot
    ) -> _Context:
        del request
        return _Context(
            make_input(
                DiffFileChangeInput(path=self.changed_path, status="modified"),
                graph_nodes=(
                    DependencyGraphNode(self.backend_path, (), ("backend",)),
                    DependencyGraphNode("ci/pipeline.yml", (), ()),
                    DependencyGraphNode("docs/guide.md", (), ()),
                ),
                graph_retrieved_for_sha=self.graph_sha,
                config_epoch_id=projection.epoch_id,
                compiled_policy_hash=projection.compiled_policy_hash,
                policy_hash=projection.policy_hash,
            )
        )


def test_provider_unavailability_produces_a_verified_full_ci_candidate() -> None:
    planner = DeterministicCandidatePlanner(
        GitHubRepositoryContextProvider(_UnavailableTransportFactory())
    )

    result = asyncio.run(planner.build_candidate(_command(NOW), _active_epoch()))

    assert result is not None
    assert result.fallback.triggered is True
    assert result.fallback.reason is not None
    assert tuple(
        (obligation.obligation_id, obligation.depth, obligation.required_witness_ids)
        for obligation in result.selected_obligations
    ) == (
        ("backend-tests", "full", ("python-tests",)),
        ("dependency-graph", "full", ("graph-check",)),
    )
    assert tuple(
        (witness.witness_id, witness.depth, witness.required_by_obligation_ids)
        for witness in result.selected_witnesses
    ) == (
        ("graph-check", "full", ("dependency-graph",)),
        ("python-tests", "full", ("backend-tests",)),
    )
    assert result.catalog.catalog_hash == result.source_plan.catalog_hash


def test_ordinary_context_failure_withholds_the_candidate() -> None:
    metrics = RuntimeMetrics()
    planner = DeterministicCandidatePlanner(
        _FailingContexts(RuntimeError("unavailable")),
        metrics,
    )

    result = asyncio.run(planner.build_candidate(_command(NOW), _active_epoch()))

    assert result is None
    assert (
        prometheus_samples(metrics)[
            (
                "ci_coordinator_planning_unavailable_total",
                (("reason", "candidate_exception"), ("stage", "candidate")),
            )
        ]
        == 1
    )


@pytest.mark.parametrize(
    ("changed_path", "graph_sha", "max_match_steps", "base_verified", "expected"),
    (
        ("docs/guide.md", HEAD_SHA, None, True, {}),
        ("docs/new.md", HEAD_SHA, None, True, {"planner_fallbacks": "unknown_changed_paths"}),
        ("docs/guide.md", "d" * 40, None, True, {"planner_fallbacks": "context_invalidated"}),
        ("docs/guide.md", HEAD_SHA, 0, True, {"planner_fallbacks": "path_match_limit_exceeded"}),
        (
            "docs/guide.md",
            HEAD_SHA,
            None,
            False,
            {"planner_fallbacks": "base_revision_unverified"},
        ),
        ("ci/pipeline.yml", HEAD_SHA, None, True, {"verifier_rejections": "global_risk_changed"}),
    ),
    ids=(
        "selective",
        "new-file",
        "stale-graph",
        "match-limit",
        "unverified-base",
        "global-risk",
    ),
)
def test_planner_decisions_are_counted_apart_from_verifier_rejections(
    changed_path: str,
    graph_sha: str,
    max_match_steps: int | None,
    base_verified: bool,
    expected: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if max_match_steps is not None:
        monkeypatch.setattr(
            planner_module,
            "PathPatternMatcher",
            partial(PathPatternMatcher, max_steps=max_match_steps),
        )
    metrics = RuntimeMetrics()
    planner = DeterministicCandidatePlanner(
        _AdmittedContexts(changed_path, graph_sha),
        metrics,
        base_revisions=_BaseRevisions(base_verified),
    )

    result = asyncio.run(planner.build_candidate(_event_command("push"), _active_epoch()))

    assert result is not None
    assert result.fallback.triggered is bool(expected)
    assert {
        name.removeprefix("ci_coordinator_").removesuffix("_total"): labels[0][1]
        for (name, labels), value in prometheus_samples(metrics).items()
        if value
        and name
        in {"ci_coordinator_planner_fallbacks_total", "ci_coordinator_verifier_rejections_total"}
    } == expected


@pytest.mark.parametrize(
    ("backend_path", "changed_path", "max_match_steps", "expected"),
    (
        ("backend/service.py", "docs/guide.md", None, {"paths_matched"}),
        ("server/service.py", "docs/guide.md", None, {"path_unmatched"}),
        ("backend/service.py", "docs/guide.md", 0, {"not_compared"}),
        ("backend/service.py", "docs/new.md", None, set()),
    ),
    ids=("matched", "renamed", "match-limit", "full-ci"),
)
def test_omissions_are_counted_by_their_graph_coverage_without_changing_the_plan(
    backend_path: str,
    changed_path: str,
    max_match_steps: int | None,
    expected: set[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if max_match_steps is not None:
        monkeypatch.setattr(
            candidate_planning,
            "PathPatternMatcher",
            partial(PathPatternMatcher, max_steps=max_match_steps),
        )
    contexts = _AdmittedContexts(changed_path, HEAD_SHA, backend_path)
    bases = _BaseRevisions(True)
    metrics = RuntimeMetrics()

    result = asyncio.run(
        DeterministicCandidatePlanner(contexts, metrics, base_revisions=bases).build_candidate(
            _event_command("push"), _active_epoch()
        )
    )

    assert result is not None
    assert result == asyncio.run(
        DeterministicCandidatePlanner(contexts, base_revisions=bases).build_candidate(
            _event_command("push"), _active_epoch()
        )
    )
    assert len(result.omitted_obligations) == len(expected)
    assert {
        labels[0][1]: value
        for (name, labels), value in prometheus_samples(metrics).items()
        if name == "ci_coordinator_planner_omissions_total" and value
    } == dict.fromkeys(expected, 1)


def test_observe_only_epoch_withholds_candidate_without_loading_context() -> None:
    contexts = _FailingContexts(AssertionError("context must not be loaded"))
    planner = DeterministicCandidatePlanner(contexts)

    result = asyncio.run(planner.build_candidate(_command(NOW), _active_epoch(dynamic=False)))

    assert result is None
    assert contexts.calls == 0


def test_cancellation_propagates_without_becoming_a_fallback() -> None:
    planner = DeterministicCandidatePlanner(_FailingContexts(asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(planner.build_candidate(_command(NOW), _active_epoch()))


def test_local_projection_failure_is_not_misclassified_as_provider_unavailability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_projection(_: object) -> Never:
        raise AssertionError("local projection defect")

    monkeypatch.setattr(
        "ci_coordinator.app.candidate_planning.project_dynamic_ci_planning",
        fail_projection,
    )
    planner = DeterministicCandidatePlanner(_FailingContexts(RuntimeError("must not run")))

    with pytest.raises(AssertionError, match="local projection defect"):
        asyncio.run(planner.build_candidate(_command(NOW), _active_epoch()))


@dataclass
class _BaseRevisions:
    outcome: bool | BaseException
    calls: list[tuple[PlanRequest, str, datetime]] = field(default_factory=list)

    async def is_verified(
        self, request: PlanRequest, *, workflow_path: str, policy_activated_at: datetime
    ) -> bool:
        self.calls.append((request, workflow_path, policy_activated_at))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@dataclass(frozen=True)
class _LoadedContext:
    planning_input: PlanningInput


class _ChangedFile:
    """Load one complete and fresh context whose diff changes exactly one known file."""

    def __init__(self, path: str) -> None:
        self._path = path

    async def load(self, request: PlanRequest, projection: object) -> _LoadedContext:
        del projection
        planning = project_dynamic_ci_planning(_admitted_draft())
        assert planning is not None
        policy = PolicySnapshot.from_projection(planning)
        epoch = RepositoryEpoch(
            request.installation_id,
            request.repository_id,
            request.owner,
            request.repository,
            request.event_name,
            request.ref,
            request.base_sha,
            request.head_sha,
        )
        diff = build_diff_context(
            DiffBuildInput(
                request.base_sha,
                request.head_sha,
                (DiffFileChangeInput(self._path, "modified"),),
                DiffSource("github", True, 1, 1, 1000),
            )
        )
        graph = build_dependency_graph(
            epoch,
            diff,
            policy,
            DependencyGraphArtifact(
                GraphProvenance(
                    "configured", "dependency-graph/v1", "test@1", request.head_sha, True, ()
                ),
                tuple(
                    DependencyGraphNode(path, (), ())
                    for path in sorted({"backend/service.py", self._path})
                ),
                policy.global_risk_paths,
            ),
        )
        return _LoadedContext(build_planning_input(epoch, diff, graph, policy))


def _event_command(event: _Event) -> DynamicPlanCommand:
    command = _command(NOW)
    queue_ref = "refs/heads/gh-readonly-queue/main/pr-7"
    request = replace(
        command.request,
        event_name=event,
        ref={
            "pull_request": "refs/pull/7/merge",
            "push": command.request.ref,
            "merge_group": queue_ref,
        }[event],
        pull_request_number=7 if event == "pull_request" else None,
        merge_group_head_ref=queue_ref if event == "merge_group" else None,
    )
    return DynamicPlanCommand(
        request,
        replace(
            command.identity,
            event_name=event,
            ref=request.ref,
            workflow_ref=(
                f"example-org/ci-coordinator/.github/workflows/full-check.yml@{request.ref}"
            ),
        ),
    )


@pytest.mark.parametrize("event", ["push", "merge_group"])
def test_verified_base_revision_keeps_the_proved_omission(event: _Event) -> None:
    command, active = _event_command(event), _active_epoch()
    bases = _BaseRevisions(True)
    planner = DeterministicCandidatePlanner(_ChangedFile("docs/guide.md"), base_revisions=bases)

    result = asyncio.run(planner.build_candidate(command, active))

    assert result is not None
    assert result.fallback.triggered is False
    assert [item.obligation_id for item in result.omitted_obligations] == ["backend-tests"]
    assert bases.calls == [
        (command.request, ".github/workflows/full-check.yml", active.activated_at)
    ]


@pytest.mark.parametrize("event", ["push", "merge_group"])
@pytest.mark.parametrize(
    "bases",
    [_BaseRevisions(False), _BaseRevisions(RuntimeError("provider unavailable")), None],
    ids=["unverified", "unavailable", "not-composed"],
)
def test_unverified_base_revision_selects_every_obligation(
    event: _Event, bases: _BaseRevisions | None
) -> None:
    metrics = RuntimeMetrics()
    planner = DeterministicCandidatePlanner(
        _ChangedFile("docs/guide.md"), metrics, base_revisions=bases
    )

    result = asyncio.run(planner.build_candidate(_event_command(event), _active_epoch()))

    assert result is not None
    assert result.fallback.triggered is True
    assert result.fallback.reason == "base_revision_unverified"
    assert result.omitted_obligations == ()
    assert [(item.obligation_id, item.depth) for item in result.selected_obligations] == [
        ("backend-tests", "full"),
        ("dependency-graph", "full"),
    ]
    assert {
        labels: value
        for (name, labels), value in prometheus_samples(metrics).items()
        if name == "ci_coordinator_planner_fallbacks_total" and value
    } == {(("reason", "base_revision_unverified"),): 1}


def test_base_revision_needs_a_known_workflow_and_policy_activation() -> None:
    command = _event_command("push")
    unknown_workflow = DynamicPlanCommand(
        command.request, replace(command.identity, workflow_ref=None)
    )
    bases = _BaseRevisions(True)
    planner = DeterministicCandidatePlanner(_ChangedFile("docs/guide.md"), base_revisions=bases)

    for candidate, active in (
        (unknown_workflow, _active_epoch()),
        (command, replace(_active_epoch(), activated_at=None)),
    ):
        result = asyncio.run(planner.build_candidate(candidate, active))
        assert result is not None
        assert result.fallback.reason == "base_revision_unverified"
    assert bases.calls == []


@pytest.mark.parametrize(
    ("event", "path", "omitted"),
    [("pull_request", "docs/guide.md", True), ("push", "backend/service.py", False)],
    ids=["pull-request-base-is-bound-by-context", "nothing-omitted"],
)
def test_base_revision_is_read_only_when_an_omission_depends_on_it(
    event: _Event, path: str, omitted: bool
) -> None:
    bases = _BaseRevisions(AssertionError("base evidence must not be read"))
    planner = DeterministicCandidatePlanner(_ChangedFile(path), base_revisions=bases)

    result = asyncio.run(planner.build_candidate(_event_command(event), _active_epoch()))

    assert result is not None
    assert result.fallback.triggered is False
    assert bool(result.omitted_obligations) is omitted
    assert bases.calls == []


def test_cancelled_base_evidence_propagates() -> None:
    planner = DeterministicCandidatePlanner(
        _ChangedFile("docs/guide.md"), base_revisions=_BaseRevisions(asyncio.CancelledError())
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(planner.build_candidate(_event_command("push"), _active_epoch()))


def _active_epoch(*, dynamic: bool = True) -> ActiveConfigEpochSnapshot:
    draft = _admitted_draft(dynamic=dynamic)
    return ActiveConfigEpochSnapshot(
        ActiveConfigEpoch(draft.scope, draft.epoch_id, 1),
        draft,
        NOW - timedelta(days=1),
    )


def _admitted_draft(*, dynamic: bool = True) -> ValidatedEpochDraft:
    source = {
        "schemaVersion": "ci-repository-policy/v1",
        "repository": {
            "installationId": 100,
            "repositoryId": 200,
            "owner": "example-org",
            "name": "ci-coordinator",
            "defaultBranch": "main",
            "rules": [
                {
                    "name": "main",
                    "on": {"event": "push", "branches": ["main"]},
                    "mode": "observe",
                    "expectedSignals": [
                        {
                            "kind": "workflow",
                            "name": "CI",
                            "workflowFile": "ci.yml",
                            "source": "native",
                            "requiredConclusion": "success",
                            "required": True,
                        }
                    ],
                }
            ],
            "dynamicCi": {
                "planningEnabled": True,
                "policyVersion": "p1",
                "riskClasses": ["backend"],
                "agentAdvice": {
                    "enabled": False,
                    "modelIdAllowlist": [],
                    "promptHashAllowlist": [],
                    "minConfidence": 0.7,
                    "promptInjectionEvalRequired": False,
                },
                "dependencyGraph": {
                    "source": "configured",
                    "globalRiskPaths": [".github/workflows/**"],
                },
                "fallbackTimeoutSeconds": 60,
                "obligations": [
                    {
                        "obligationId": "backend-tests",
                        "responsibility": {
                            "paths": ["backend/**"],
                            "riskClasses": ["backend"],
                        },
                        "requiredWitnessIds": ["python-tests"],
                        "defaultDepth": "targeted",
                        "fullDepth": "full",
                        "omitAllowed": True,
                    },
                    {
                        "obligationId": "dependency-graph",
                        "responsibility": {
                            "paths": [DEPENDENCY_GRAPH_PATH],
                            "riskClasses": [],
                        },
                        "requiredWitnessIds": ["graph-check"],
                        "defaultDepth": "full",
                        "fullDepth": "full",
                        "omitAllowed": False,
                    },
                ],
                "witnesses": [
                    {
                        "witnessId": "python-tests",
                        "executionProfileId": "python-linux",
                        "supportedDepths": ["targeted", "full"],
                    },
                    {
                        "witnessId": "graph-check",
                        "executionProfileId": "python-linux",
                        "supportedDepths": ["full"],
                    },
                ],
                "executionProfiles": [
                    {
                        "profileId": "python-linux",
                        "runnerProfileId": "ubuntu-24.04",
                        "permissionProfileId": "contents-read",
                        "credentialProfileId": "none",
                        "fixtureProfileId": "unit",
                        "serviceProfileIds": [],
                        "capacityClassId": "self-hosted-default",
                        "shardingPolicy": {
                            "maxShards": 8,
                            "maxParallel": 8,
                            "maxItemsPerShard": 1000,
                            "setupSecondsPerShard": 10.0,
                            "cpuWeight": 1.0,
                            "wallWeight": 1.0,
                            "operatorWeight": 1.0,
                        },
                    }
                ],
            },
        },
    }
    if not dynamic:
        repository = source["repository"]
        assert isinstance(repository, dict)
        repository["dynamicCi"] = None
    result = admit_policy_document(
        json.dumps(source, separators=(",", ":")).encode("utf-8"),
        "json",
    )
    assert isinstance(result, ValidatedEpochDraft)
    return result

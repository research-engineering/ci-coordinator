from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from package_b_support import make_catalog, make_policy

from ci_coordinator.integrations.github.capacity_context import CAPACITY_MANIFEST_PATH
from ci_coordinator.integrations.github.contracts import (
    GitHubRequest,
    GitHubTransportFailure,
    GitHubTransportResult,
)
from ci_coordinator.integrations.github.repository_context import (
    DEPENDENCY_GRAPH_PATH,
    GitHubRepositoryContext,
)
from ci_coordinator.planning_core import DeterministicPlan, plan
from ci_coordinator.repo_context import (
    DiffBuildInput,
    DiffContext,
    DiffFileChangeInput,
    DiffSource,
    RepositoryEpoch,
    build_diff_context,
)
from ci_coordinator.validation_contract import ValidationObligation
from ci_coordinator.verification_core import verify

from .test_github_repository_context import (
    BASE_SHA,
    HEAD_SHA,
    _comparison,
    _contents_response,
    _file,
    _graph,
    _policy,
    _provider,
    _request,
    _response,
    _Transport,
    _valid_handler,
)


@pytest.mark.parametrize(
    "baseline",
    [
        b"{}",
        _graph().replace(b'"dependents":[]', b'"dependents":["src/module.py"]'),
        _graph().replace(b'"invalidatesWhenChanged":[]', b'"invalidatesWhenChanged":["ci/**"]'),
        _graph().replace(b"test-generator@v1", b"test-generator@v2"),
        _graph() + b"\n",
        None,
    ],
    ids=["malformed", "removed-edge", "removed-invalidator", "generator", "bytes", "unavailable"],
)
def test_candidate_graph_cannot_replace_the_base_authority(baseline: bytes | None) -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if (
            request.operation == "workflow_catalog.get_content"
            and request.query[0].value == BASE_SHA
        ):
            if baseline is None:
                return GitHubTransportFailure(kind="unavailable", message="baseline unavailable")
            return _response(_contents_response(DEPENDENCY_GRAPH_PATH, baseline))
        return _valid_handler()(request)

    transport = _Transport(handler)
    context = asyncio.run(_provider(transport).load(_request(), _policy()))

    assert not context.diff.full_ci_invalidating
    assert "graph_provenance_untrusted" in context.dependency_graph.invalidating_reasons
    assert context.planning_input.full_ci_invalidating
    assert [
        request.query[0].value
        for request in transport.requests
        if request.operation == "workflow_catalog.get_content"
    ] == [HEAD_SHA, BASE_SHA]


@pytest.mark.parametrize(
    "change",
    [
        DiffFileChangeInput(DEPENDENCY_GRAPH_PATH, "modified"),
        DiffFileChangeInput(DEPENDENCY_GRAPH_PATH, "added"),
        DiffFileChangeInput(DEPENDENCY_GRAPH_PATH, "removed"),
        DiffFileChangeInput("old-graph.json", "renamed", previous_path=DEPENDENCY_GRAPH_PATH),
        DiffFileChangeInput(DEPENDENCY_GRAPH_PATH, "renamed", previous_path="old-graph.json"),
        DiffFileChangeInput(CAPACITY_MANIFEST_PATH, "modified"),
        DiffFileChangeInput("old-tests.json", "renamed", previous_path=CAPACITY_MANIFEST_PATH),
    ],
    ids=[
        "modified",
        "added",
        "removed",
        "renamed-from",
        "renamed-to",
        "manifest-modified",
        "manifest-renamed-from",
    ],
)
def test_planning_input_invalidation_is_not_owned_by_candidate_metadata(
    change: DiffFileChangeInput,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ci_coordinator.integrations.github import repository_context

    async def changed_diff(
        epoch: RepositoryEpoch, *_args: object, **_kwargs: object
    ) -> DiffContext:
        return build_diff_context(
            DiffBuildInput(
                base_sha=epoch.base_sha,
                head_sha=epoch.head_sha,
                files=(change,),
                source=DiffSource("github", True, 1, 1, 1_000),
            )
        )

    monkeypatch.setattr(repository_context, "load_diff", changed_diff)
    transport = _Transport(_valid_handler())
    context = asyncio.run(_provider(transport).load(_request(), _policy()))

    assert not context.diff.full_ci_invalidating
    assert context.planning_input.full_ci_invalidating
    assert "graph_provenance_untrusted" in context.dependency_graph.invalidating_reasons
    assert not any(
        request.operation == "workflow_catalog.get_content" for request in transport.requests
    )


EXECUTION_SHA = "e" * 40
# The base branch gained this edge after the pull request recorded its base commit.
_NEWER_GRAPH = _graph().replace(b'"dependents":[]', b'"dependents":["src/module.py"]')


@pytest.mark.parametrize("prepared", [False, True], ids=["cold", "prepared"])
@pytest.mark.parametrize(
    ("executed", "selective"),
    [(_graph(), True), (_NEWER_GRAPH, False), (None, False)],
    ids=["same-graph", "newer-graph", "unavailable"],
)
def test_plan_requires_the_graph_of_the_executed_tree(
    prepared: bool, executed: bytes | None, selective: bool
) -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if (
            request.operation == "workflow_catalog.get_content"
            and request.query[0].value == EXECUTION_SHA
        ):
            if executed is None:
                return GitHubTransportFailure(kind="unavailable", message="no merge commit")
            return _response(_contents_response(DEPENDENCY_GRAPH_PATH, executed))
        return _valid_handler()(request)

    async def scenario() -> tuple[GitHubRepositoryContext, list[str]]:
        transport = _Transport(handler)
        provider = _provider(transport)
        request = replace(_request("pull_request"), execution_sha=EXECUTION_SHA)
        if prepared:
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
            assert await provider.prepare(epoch, _policy()) == "prepared"
            transport.requests.clear()
        context = await provider.load(request, _policy())
        return context, [
            call.query[0].value
            for call in transport.requests
            if call.operation == "workflow_catalog.get_content"
        ]

    context, graph_reads = asyncio.run(scenario())

    assert graph_reads == ([EXECUTION_SHA] if prepared else [HEAD_SHA, BASE_SHA, EXECUTION_SHA])
    assert not context.diff.full_ci_invalidating
    assert context.planning_input.full_ci_invalidating is not selective
    assert context.dependency_graph.fresh is selective


def test_unchanged_graph_keeps_selective_planning_reachable() -> None:
    graph = _graph().replace(
        b'"nodes":[', b'"nodes":[{"dependents":[],"path":"docs/guide.md","riskClasses":[]},'
    )

    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "workflow_catalog.get_content":
            return _response(_contents_response(DEPENDENCY_GRAPH_PATH, graph))
        return _valid_handler()(request)

    transport = _Transport(handler)
    context = asyncio.run(_provider(transport).load(_request(), _policy()))
    policy = make_policy(
        policy_hash=_policy().policy_hash,
        config_epoch_id=_policy().epoch_id,
        compiled_policy_hash=_policy().compiled_policy_hash,
    )
    candidate = plan(context.planning_input, policy)

    assert isinstance(candidate, DeterministicPlan)
    verified = verify(context.planning_input, policy, candidate)
    assert not verified.fallback.triggered
    assert [item.obligation_id for item in verified.omitted_obligations] == ["docs-lint"]
    assert [item.obligation_id for item in verified.selected_obligations] == [
        "backend-tests",
        "required-baseline",
    ]


@pytest.mark.parametrize("checked", [False, True], ids=["unchecked", "checked"])
def test_graph_outdated_by_an_earlier_merge_is_used_only_under_its_required_check(
    checked: bool,
) -> None:
    # An earlier change made src/b.py depend on src/a.py and did not rebuild the graph,
    # so base, head and execution commits agree on a graph without that edge.
    graph = json.loads(_graph())
    graph["nodes"] = [
        {"path": path, "dependents": [], "riskClasses": []} for path in ("src/a.py", "src/b.py")
    ]
    outdated = json.dumps(graph).encode()

    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "workflow_catalog.get_content":
            return _response(_contents_response(DEPENDENCY_GRAPH_PATH, outdated))
        if request.operation == "diff.compare":
            return _response(_comparison([_file("src/a.py")]))
        return _valid_handler()(request)

    template = make_catalog()
    baseline = template.obligations[-1]
    policy = make_policy(
        policy_hash=_policy().policy_hash,
        config_epoch_id=_policy().epoch_id,
        compiled_policy_hash=_policy().compiled_policy_hash,
        catalog=replace(
            template,
            obligations=(
                *(
                    ValidationObligation(
                        name, (path,), (), ("backend-witness",), "targeted", "full", True
                    )
                    for name, path in (("a-tests", "src/a.py"), ("b-tests", "src/b.py"))
                ),
                baseline if checked else replace(baseline, responsibility_paths=("ci/**",)),
            ),
            witnesses=tuple(
                item
                for item in template.witnesses
                if item.witness_id in {"backend-witness", "baseline-witness"}
            ),
        ),
    )
    context = asyncio.run(_provider(_Transport(handler)).load(_request(), _policy()))
    candidate = plan(context.planning_input, policy)

    assert isinstance(candidate, DeterministicPlan)
    verified = verify(context.planning_input, policy, candidate)
    assert not verified.fallback.triggered
    selected = [item.obligation_id for item in verified.selected_obligations]
    if checked:
        # The omission is possible only in a run that also rebuilds and compares the graph.
        assert selected == ["a-tests", "required-baseline"]
    else:
        assert selected == ["a-tests", "b-tests", "required-baseline"]


def test_unavailable_graph_baseline_produces_verified_full_ci() -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if (
            request.operation == "workflow_catalog.get_content"
            and request.query[0].value == BASE_SHA
        ):
            return GitHubTransportFailure(kind="unavailable", message="no baseline")
        return _valid_handler()(request)

    context = asyncio.run(_provider(_Transport(handler)).load(_request(), _policy()))
    policy = make_policy(
        policy_hash=_policy().policy_hash,
        config_epoch_id=_policy().epoch_id,
        compiled_policy_hash=_policy().compiled_policy_hash,
    )
    candidate = plan(context.planning_input, policy)

    assert isinstance(candidate, DeterministicPlan)
    verified = verify(context.planning_input, policy, candidate)
    assert verified.fallback.triggered
    assert not verified.omitted_obligations
    assert tuple((item.obligation_id, item.depth) for item in verified.selected_obligations) == (
        ("backend-tests", "full"),
        ("docs-lint", "standard"),
        ("required-baseline", "full"),
    )


def test_cancellation_during_baseline_read_is_not_an_admitted_fallback() -> None:
    cancellation = asyncio.CancelledError("baseline cancelled")

    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if (
            request.operation == "workflow_catalog.get_content"
            and request.query[0].value == BASE_SHA
        ):
            raise cancellation
        return _valid_handler()(request)

    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(_provider(_Transport(handler)).load(_request(), _policy()))
    assert caught.value is cancellation

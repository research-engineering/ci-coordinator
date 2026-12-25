from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import replace

import pytest

from ci_coordinator.kernel import path_patterns
from ci_coordinator.planning_core import DeterministicPlan, PlanningPolicy, PlanningRejected, plan
from ci_coordinator.repo_context import DependencyGraphNode, DiffFileChangeInput
from ci_coordinator.validation_contract import ValidationObligation
from ci_coordinator.verification_core import verify

from .conftest import MakeInput, MakePolicy


def test_docs_change_omits_unaffected_obligation_and_binds_complete_proof(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    policy = make_policy()
    candidate = require_candidate(
        plan(
            make_input(DiffFileChangeInput(path="docs/guide.md", status="modified")),
            policy,
        )
    )

    assert candidate.fallback.triggered is False
    assert [item.obligation_id for item in candidate.selected_obligations] == [
        "docs-lint",
        "required-baseline",
    ]
    assert [item.obligation_id for item in candidate.omitted_obligations] == ["backend-tests"]
    assert [item.witness_id for item in candidate.selected_witnesses] == [
        "baseline-witness",
        "docs-witness",
        "shared-quality",
    ]
    proof = candidate.omitted_obligations[0].proof
    assert proof.policy_hash == policy.policy_hash
    assert proof.catalog_hash == policy.catalog_hash
    # The proof names the required graph check and never claims freshness by itself.
    assert proof.predicates.to_identity_mapping().keys() == {
        "graphCheckRequired",
        "knownDiff",
        "noGlobalRiskFile",
        "noImpactIntersection",
        "omissionAllowedByPolicy",
        "surfaceKnown",
    }
    assert (
        "required graph check rebuilds the dependency graph of the executed tree"
        in proof.assumptions
    )
    assert proof.predicates.no_impact_intersection is True
    assert proof.predicates.no_global_risk_file is True
    assert proof.invalidates_when == (
        "changed path is unknown",
        "dependency graph is stale",
        "diff is truncated",
        "policy changes",
        "validation catalog changes",
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda item: replace(item, responsibility_paths=("ci/**",)),
        lambda item: replace(item, responsibility_paths=(".ci-coordinator/**", "ci/**")),
        lambda item: replace(item, omit_allowed=True),
    ],
    ids=["undeclared", "covered-only-by-a-pattern", "omittable"],
)
def test_omission_requires_a_mandatory_check_of_the_dependency_graph(
    change: Callable[[ValidationObligation], ValidationObligation],
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    policy = make_policy()
    *others, baseline = policy.catalog.obligations
    catalog = replace(policy.catalog, obligations=(*others, change(baseline)))
    policy = replace(policy, catalog=catalog)

    candidate = require_candidate(
        plan(make_input(DiffFileChangeInput(path="docs/guide.md", status="modified")), policy)
    )

    assert candidate.fallback.triggered is False
    assert candidate.omitted_obligations == ()
    assert [item.obligation_id for item in candidate.selected_obligations] == [
        "backend-tests",
        "docs-lint",
        "required-baseline",
    ]


@pytest.mark.parametrize("changed_path", ("server/app.py", "docs/guide.md"))
def test_obligation_without_any_graph_node_in_its_surface_is_selected(
    changed_path: str,
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    policy = make_policy()
    input = make_input(
        DiffFileChangeInput(path=changed_path, status="modified"),
        graph_nodes=(
            DependencyGraphNode("docs/guide.md", (), ("docs",)),
            DependencyGraphNode("server/app.py", (), ()),
        ),
    )

    candidate = require_candidate(plan(input, policy))

    assert candidate.fallback.triggered is False
    assert {item.obligation_id: item.depth for item in candidate.selected_obligations}[
        "backend-tests"
    ] == "targeted"
    assert {
        item.obligation_id: item.message for item in candidate.evidence if item.kind == "selected"
    }["backend-tests"] == "dependency graph contains no part of the responsibility surface"
    verified = verify(input, policy, candidate)
    assert verified.source_plan == candidate
    assert verified.selected_obligations == candidate.selected_obligations


@pytest.mark.parametrize(
    "surface_node",
    (
        DependencyGraphNode("src/service.py", (), ()),
        DependencyGraphNode("lib/service.py", (), ("backend",)),
    ),
    ids=("path", "risk-class"),
)
def test_unaffected_surface_node_permits_omission(
    surface_node: DependencyGraphNode,
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    policy = make_policy()
    input = make_input(
        DiffFileChangeInput(path="docs/guide.md", status="modified"),
        graph_nodes=(DependencyGraphNode("docs/guide.md", (), ("docs",)), surface_node),
    )

    candidate = require_candidate(plan(input, policy))

    assert [item.obligation_id for item in candidate.omitted_obligations] == ["backend-tests"]
    assert [item.message for item in candidate.evidence if item.kind == "omitted"] == [
        "deterministic proof showed no impact on this obligation"
    ]
    assert verify(input, policy, candidate).omitted_obligations == candidate.omitted_obligations


def test_small_change_in_a_large_graph_spends_no_work_on_matched_surfaces(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    # Comparing every pattern with every node would exceed the work limit of one pass.
    checks, parts = 30, 32
    policy = _policy_with_responsibility_paths(
        make_policy,
        *(
            tuple(f"services/team{check:02}/part{part:02}/**" for part in range(parts))
            for check in range(checks)
        ),
    )
    input = make_input(
        DiffFileChangeInput(path="docs/readme.md", status="modified"),
        graph_nodes=(
            DependencyGraphNode("docs/readme.md", (), ()),
            *(
                DependencyGraphNode(
                    f"services/team{index % checks:02}/part{index // checks % parts:02}"
                    f"/src/module_{index:04}/handler.py",
                    (),
                    (),
                )
                for index in range(9_000)
            ),
        ),
    )

    candidate = require_candidate(plan(input, policy))

    assert candidate.fallback.reason is None
    assert len(candidate.omitted_obligations) == checks
    verified = verify(input, policy, candidate)
    assert verified.source_plan == candidate
    assert verified.omitted_obligations == candidate.omitted_obligations


def test_large_impact_parses_each_pattern_and_checks_each_path_once(
    make_input: MakeInput,
    make_policy: MakePolicy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    impacted = tuple(f"libs/core/module_{index:04}.py" for index in range(3_000))
    policy = _policy_with_responsibility_paths(
        make_policy,
        *(
            (
                *(("libs/*.py",) if check < 2 else ()),
                *(f"packages/service_{check}/part_{part}/**" for part in range(8)),
            )
            for check in range(30)
        ),
    )
    surfaces = tuple(f"packages/service_{check}/part_0/main.py" for check in range(30))
    input = make_input(
        DiffFileChangeInput(path="libs/core/hub.py", status="modified"),
        graph_nodes=(
            DependencyGraphNode("libs/core/hub.py", impacted, ()),
            *(DependencyGraphNode(path, (), ()) for path in (*impacted, *surfaces)),
        ),
    )
    patterns = {
        pattern
        for obligation in policy.catalog.obligations
        if obligation.omit_allowed
        for pattern in obligation.responsibility_paths
    } | set(input.dependency_graph.global_risk_paths)
    parsed: Counter[str] = Counter()
    checked: Counter[str] = Counter()
    tokenize = path_patterns._tokenize
    is_safe_relative_path = path_patterns.is_safe_relative_path

    def count_parse(pattern: str) -> object:
        parsed[pattern] += 1
        assert parsed[pattern] == 1
        return tokenize(pattern)

    def count_check(path: object) -> bool:
        checked[str(path)] += 1
        assert checked[str(path)] == 1
        return is_safe_relative_path(path)

    monkeypatch.setattr(path_patterns, "_tokenize", count_parse)
    monkeypatch.setattr(path_patterns, "is_safe_relative_path", count_check)

    candidate = require_candidate(plan(input, policy))

    assert candidate.fallback.triggered is False
    assert len(candidate.omitted_obligations) == 30
    assert set(parsed) == patterns
    assert set(impacted) <= set(checked)
    parsed.clear()
    checked.clear()

    verified = verify(input, policy, candidate)

    assert verified.omitted_obligations == candidate.omitted_obligations
    assert set(parsed) == patterns
    assert set(impacted) <= set(checked)


@pytest.mark.parametrize(
    ("patterns", "impacted"),
    (
        (("*a" * 255 + "*x",), tuple(f"{index:02}/{'a' * 4_000}x" for index in range(20))),
        (
            tuple(f"packages/service_{index:04}/**" for index in range(4_096)),
            tuple(f"libs/core/module_{index:04}.py" for index in range(3_000)),
        ),
    ),
    ids=("costly-pattern", "many-pairs"),
)
def test_matching_above_the_work_limit_selects_full_ci(
    patterns: tuple[str, ...],
    impacted: tuple[str, ...],
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    policy = _policy_with_responsibility_paths(
        make_policy,
        *(patterns[start : start + 32] for start in range(0, len(patterns), 32)),
    )
    input = make_input(
        DiffFileChangeInput(path="libs/core/hub.py", status="modified"),
        graph_nodes=(
            DependencyGraphNode("libs/core/hub.py", impacted, ()),
            *(DependencyGraphNode(path, (), ()) for path in impacted),
        ),
    )

    candidate = require_candidate(plan(input, policy))

    assert candidate.fallback.triggered is True
    assert candidate.fallback.reason == "path_match_limit_exceeded"
    assert candidate.omitted_obligations == ()
    assert {item.depth for item in candidate.selected_obligations} == {"full"}
    verified = verify(input, policy, candidate)
    assert verified.source_plan == candidate
    assert verified.fallback == candidate.fallback


def test_shared_witness_depth_is_maximum_of_requiring_obligation_depths(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    candidate = require_candidate(
        plan(
            make_input(DiffFileChangeInput(path="ci/pipeline.yml", status="modified")),
            make_policy(),
        )
    )

    assert candidate.fallback.triggered is False
    assert [item.depth for item in candidate.selected_obligations] == [
        "targeted",
        "smoke",
        "standard",
    ]
    shared = next(
        item for item in candidate.selected_witnesses if item.witness_id == "shared-quality"
    )
    assert shared.depth == "targeted"
    assert shared.required_by_obligation_ids == ("backend-tests", "docs-lint")


def test_unknown_path_fallback_selects_every_obligation_at_its_full_depth(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    candidate = require_candidate(
        plan(
            make_input(DiffFileChangeInput(path="src/unknown.py", status="modified")),
            make_policy(),
        )
    )

    assert candidate.fallback.triggered is True
    assert candidate.omitted_obligations == ()
    assert [item.depth for item in candidate.selected_obligations] == [
        "full",
        "standard",
        "full",
    ]
    assert all(item.depth in {"standard", "full"} for item in candidate.selected_witnesses)


@pytest.mark.parametrize(
    ("mismatch", "reason"),
    [
        (
            lambda policy: replace(policy, config_epoch_id="f" * 64),
            "planning_config_epoch_mismatch",
        ),
        (
            lambda policy: replace(policy, compiled_policy_hash="f" * 64),
            "planning_compiled_policy_hash_mismatch",
        ),
        (
            lambda policy: replace(policy, policy_hash="f" * 64),
            "planning_policy_hash_mismatch",
        ),
    ],
)
def test_every_planning_identity_coordinate_rejects_mismatch(
    mismatch: Callable[[PlanningPolicy], PlanningPolicy],
    reason: str,
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    result = plan(
        make_input(DiffFileChangeInput(path="docs/guide.md", status="modified")),
        mismatch(make_policy()),
    )

    assert result == PlanningRejected((reason,))


def test_non_catalog_input_invalidation_runs_full_validation(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    candidate = require_candidate(
        plan(
            make_input(DiffFileChangeInput(path="docs/guide.md", status="unknown")),
            make_policy(),
        )
    )

    assert candidate.fallback.triggered is True
    assert candidate.fallback.reason == "unknown_file_status"
    assert [item.depth for item in candidate.selected_obligations] == [
        "full",
        "standard",
        "full",
    ]


def test_plan_identity_is_deterministic(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    input = make_input(DiffFileChangeInput(path="docs/guide.md", status="modified"))
    policy = make_policy()

    assert plan(input, policy) == plan(input, policy)


def test_constructor_rejects_missing_required_witness(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    candidate = require_candidate(
        plan(
            make_input(DiffFileChangeInput(path="docs/guide.md", status="modified")),
            make_policy(),
        )
    )
    forged_witnesses = tuple(
        item for item in candidate.selected_witnesses if item.witness_id != "docs-witness"
    )

    with pytest.raises(ValueError, match="exactly close obligation requirements"):
        replace(candidate, selected_witnesses=forged_witnesses)


def test_constructor_rejects_missing_witness_reverse_edge(
    make_input: MakeInput,
    make_policy: MakePolicy,
) -> None:
    candidate = require_candidate(
        plan(
            make_input(DiffFileChangeInput(path="ci/pipeline.yml", status="modified")),
            make_policy(),
        )
    )
    forged_witnesses = tuple(
        replace(item, required_by_obligation_ids=("docs-lint",))
        if item.witness_id == "shared-quality"
        else item
        for item in candidate.selected_witnesses
    )

    with pytest.raises(ValueError, match="reverse edges"):
        replace(candidate, selected_witnesses=forged_witnesses)


def _policy_with_responsibility_paths(
    make_policy: MakePolicy,
    *responsibility_paths: tuple[str, ...],
) -> PlanningPolicy:
    catalog = make_policy().catalog
    graph_check = catalog.obligations[-1]
    return make_policy(
        catalog=replace(
            catalog,
            obligations=(
                *(
                    ValidationObligation(
                        obligation_id=f"check-{index:03}",
                        responsibility_paths=paths,
                        responsibility_risk_classes=(),
                        required_witness_ids=tuple(item.witness_id for item in catalog.witnesses),
                        default_depth="targeted",
                        full_depth="full",
                        omit_allowed=True,
                    )
                    for index, paths in enumerate(responsibility_paths)
                ),
                graph_check,
            ),
        )
    )


def require_candidate(value: DeterministicPlan | PlanningRejected) -> DeterministicPlan:
    if isinstance(value, PlanningRejected):
        pytest.fail("unexpected planning rejection: " + ", ".join(value.reasons))
    return value

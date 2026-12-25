from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping

import pytest

from ci_coordinator.config_control import (
    RepositoryScope,
    ValidatedEpochDraft,
    admit_policy_document,
)
from ci_coordinator.planning_core import ConservativeEpochCoverageComparator
from ci_coordinator.repo_context import DEPENDENCY_GRAPH_PATH

from ._epoch_support import admitted_dynamic_epoch, dynamic_policy_source

type FieldPath = tuple[str | int, ...]

SCOPE = RepositoryScope(100, 200)
DYNAMIC_CI: FieldPath = ("dynamicCi",)
OBLIGATION: FieldPath = ("dynamicCi", "obligations", 0)
PATHS: FieldPath = (*OBLIGATION, "responsibility", "paths")
RISK_CLASSES: FieldPath = (*OBLIGATION, "responsibility", "riskClasses")
OMIT_ALLOWED: FieldPath = (*OBLIGATION, "omitAllowed")


def test_conservative_comparator_proves_equal_compiled_coverage() -> None:
    active = admitted_dynamic_epoch(pretty=False)
    target = admitted_dynamic_epoch(pretty=True)

    relation = asyncio.run(
        ConservativeEpochCoverageComparator(active, target).compare(
            scope=SCOPE,
            active_epoch_id=active.epoch_id,
            target_epoch_id=target.epoch_id,
        )
    )

    assert active.epoch_id != target.epoch_id
    assert relation == "equal"


def test_conservative_comparator_proves_only_unidirectional_strengthening() -> None:
    active = admitted_dynamic_epoch(default_depth="smoke")
    stronger = admitted_dynamic_epoch(
        default_depth="standard",
        full_depth="exhaustive",
        omit_allowed=False,
    )
    weaker = admitted_dynamic_epoch(default_depth="smoke", full_depth="targeted")

    stronger_relation = asyncio.run(
        ConservativeEpochCoverageComparator(active, stronger).compare(
            scope=SCOPE,
            active_epoch_id=active.epoch_id,
            target_epoch_id=stronger.epoch_id,
        )
    )
    weaker_relation = asyncio.run(
        ConservativeEpochCoverageComparator(active, weaker).compare(
            scope=SCOPE,
            active_epoch_id=active.epoch_id,
            target_epoch_id=weaker.epoch_id,
        )
    )

    assert stronger_relation == "greater"
    assert weaker_relation == "less"


@pytest.mark.parametrize(
    ("active_check", "target_check", "target_omits", "expected"),
    [
        ((["**"], False), (["**", DEPENDENCY_GRAPH_PATH], False), True, "less"),
        (([DEPENDENCY_GRAPH_PATH], True), ([DEPENDENCY_GRAPH_PATH], False), True, "incomparable"),
        ((["**", DEPENDENCY_GRAPH_PATH], False), (["**"], False), True, "equal"),
        (([DEPENDENCY_GRAPH_PATH], False), (["**", DEPENDENCY_GRAPH_PATH], False), True, "equal"),
        ((["**"], False), (["**", DEPENDENCY_GRAPH_PATH], False), False, "greater"),
    ],
    ids=[
        "target-names-the-graph",
        "target-requires-the-graph-check",
        "target-drops-the-graph-check",
        "both-require-the-graph-check",
        "target-has-nothing-to-omit",
    ],
)
def test_comparator_counts_a_graph_check_that_first_enables_omission(
    active_check: tuple[list[str], bool],
    target_check: tuple[list[str], bool],
    target_omits: bool,
    expected: str,
) -> None:
    active = admitted_dynamic_epoch(second_obligation=active_check)
    target = admitted_dynamic_epoch(omit_allowed=target_omits, second_obligation=target_check)

    relation = asyncio.run(
        ConservativeEpochCoverageComparator(active, target).compare(
            scope=SCOPE,
            active_epoch_id=active.epoch_id,
            target_epoch_id=target.epoch_id,
        )
    )

    assert relation == expected


def test_conservative_comparator_rejects_mixed_or_unmodeled_changes() -> None:
    active = admitted_dynamic_epoch(default_depth="smoke")
    mixed = admitted_dynamic_epoch(default_depth="standard", full_depth="standard")
    changed_context = admitted_dynamic_epoch(
        default_depth="smoke",
        fallback_timeout_seconds=61,
    )

    mixed_relation = asyncio.run(
        ConservativeEpochCoverageComparator(active, mixed).compare(
            scope=SCOPE,
            active_epoch_id=active.epoch_id,
            target_epoch_id=mixed.epoch_id,
        )
    )
    context_relation = asyncio.run(
        ConservativeEpochCoverageComparator(active, changed_context).compare(
            scope=SCOPE,
            active_epoch_id=active.epoch_id,
            target_epoch_id=changed_context.epoch_id,
        )
    )

    assert mixed_relation == "incomparable"
    assert context_relation == "incomparable"


def test_conservative_comparator_rejects_unbound_epoch_identity_as_unknown() -> None:
    active = admitted_dynamic_epoch()
    target = admitted_dynamic_epoch(
        default_depth="exhaustive",
        full_depth="exhaustive",
    )

    relation = asyncio.run(
        ConservativeEpochCoverageComparator(active, target).compare(
            scope=SCOPE,
            active_epoch_id="f" * 64,
            target_epoch_id=target.epoch_id,
        )
    )

    assert relation == "unknown"


@pytest.mark.parametrize(
    ("changes", "relation", "reverse_relation"),
    (
        ({PATHS: ["migrations/**", "src/**"]}, "greater", "less"),
        ({PATHS: ["migrations/**"]}, "incomparable", "incomparable"),
        ({RISK_CLASSES: ["alpha", "beta"]}, "greater", "less"),
        ({RISK_CLASSES: ["beta"]}, "incomparable", "incomparable"),
        (
            {PATHS: ["migrations/**", "src/**"], RISK_CLASSES: ["alpha", "beta"]},
            "greater",
            "less",
        ),
        ({OMIT_ALLOWED: False}, "greater", "less"),
        ({(*OBLIGATION, "defaultDepth"): "full"}, "greater", "less"),
        ({(*OBLIGATION, "fullDepth"): "exhaustive"}, "greater", "less"),
    ),
    ids=(
        "path-superset",
        "path-disjoint",
        "risk-superset",
        "risk-disjoint",
        "path-and-risk-superset",
        "omission-forbidden",
        "default-depth",
        "full-depth",
    ),
)
def test_comparator_orders_each_obligation_coverage_field(
    changes: Mapping[FieldPath, object],
    relation: str,
    reverse_relation: str,
) -> None:
    base = _epoch()
    changed = _epoch(changes)

    assert _compare(base, changed) == relation
    assert _compare(changed, base) == reverse_relation


@pytest.mark.parametrize(
    "changes",
    (
        {("rules", 0, "name"): "release"},
        {("dynamicCi", "dependencyGraph", "source"): "generated"},
        {("dynamicCi", "dependencyGraph", "globalRiskPaths"): ["docs/**"]},
        {("dynamicCi", "agentAdvice", "minConfidence"): 0.8},
        {("dynamicCi", "fallbackTimeoutSeconds"): 61},
        {(*OBLIGATION, "obligationId"): "renamed-quality"},
        {(*OBLIGATION, "requiredWitnessIds"): ["node-quality"]},
        {("dynamicCi", "witnesses", 0, "supportedDepths"): ["standard", "full"]},
        {("dynamicCi", "executionProfiles", 0, "runnerProfileId"): "ubuntu-26-04"},
    ),
    ids=(
        "outer-rule",
        "graph-source",
        "global-risk-paths",
        "agent-advice",
        "fallback-timeout",
        "obligation-identity",
        "required-witnesses",
        "witness",
        "execution-profile",
    ),
)
def test_comparator_does_not_order_a_change_outside_the_coverage_fields(
    changes: Mapping[FieldPath, object],
) -> None:
    base = _epoch()
    changed = _epoch(changes)

    assert _compare(base, changed) == "incomparable"
    assert _compare(changed, base) == "incomparable"


def test_comparator_ignores_responsibility_when_neither_policy_permits_omission() -> None:
    base = _epoch({OMIT_ALLOWED: False})
    changed = _epoch({OMIT_ALLOWED: False, PATHS: ["migrations/**"], RISK_CLASSES: ["beta"]})

    assert _compare(base, changed) == "equal"
    assert _compare(changed, base) == "equal"


@pytest.mark.parametrize(
    "changes",
    (
        {},
        {("rules", 0, "name"): "release"},
        {("rules", 0, "expectedSignals", 0, "name"): "Renamed CI"},
        {("defaultBranch",): "trunk", ("rules", 0, "on", "branches"): ["trunk"]},
    ),
    ids=("same-policy", "rule", "signal", "default-branch"),
)
def test_policy_without_dynamic_ci_covers_every_other_policy(
    changes: Mapping[FieldPath, object],
) -> None:
    full_ci = _epoch({DYNAMIC_CI: None})
    changed_full_ci = _epoch({**changes, DYNAMIC_CI: None})
    selective = _epoch(changes)

    assert _compare(full_ci, changed_full_ci) == "equal"
    assert _compare(changed_full_ci, full_ci) == "equal"
    assert _compare(selective, full_ci) == "greater"
    assert _compare(full_ci, selective) == "incomparable"


def _compare(active: ValidatedEpochDraft, target: ValidatedEpochDraft) -> str:
    return asyncio.run(
        ConservativeEpochCoverageComparator(active, target).compare(
            scope=SCOPE,
            active_epoch_id=active.epoch_id,
            target_epoch_id=target.epoch_id,
        )
    )


def _epoch(changes: Mapping[FieldPath, object] | None = None) -> ValidatedEpochDraft:
    """Admit two omittable obligations and two witnesses, then replace the given fields."""

    document = json.loads(dynamic_policy_source())
    dynamic = document["repository"]["dynamicCi"]
    dynamic["riskClasses"] = ["alpha", "beta"]
    dynamic["witnesses"].append({**dynamic["witnesses"][0], "witnessId": "node-quality"})
    dynamic["obligations"][0]["responsibility"]["riskClasses"] = ["alpha"]
    dynamic["obligations"].append(
        {
            **dynamic["obligations"][0],
            "obligationId": "second-quality",
            "responsibility": {"paths": ["other/**"], "riskClasses": ["alpha", "beta"]},
            "requiredWitnessIds": ["node-quality", "python-quality"],
        }
    )
    for path, value in (changes or {}).items():
        owner = document["repository"]
        for key in path[:-1]:
            owner = owner[key]
        owner[path[-1]] = value
    result = admit_policy_document(json.dumps(document).encode("utf-8"), "json")
    assert isinstance(result, ValidatedEpochDraft), result
    return result

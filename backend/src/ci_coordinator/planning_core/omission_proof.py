from __future__ import annotations

from dataclasses import dataclass

from ci_coordinator.kernel import hash_object, utf16_sort_key
from ci_coordinator.planning_core.impact import ImpactAnalysis
from ci_coordinator.planning_core.model import OmissionPredicates, OmissionProof
from ci_coordinator.planning_core.policy import PlanningPolicy
from ci_coordinator.repo_context import DEPENDENCY_GRAPH_PATH, PlanningInput
from ci_coordinator.repo_context.freshness import PathPatternMatcher
from ci_coordinator.validation_contract import ValidationCatalog, ValidationObligation


@dataclass(frozen=True, slots=True)
class NotOmittable:
    reason: str


def build_omission_proof(
    input: PlanningInput,
    policy: PlanningPolicy,
    obligation: ValidationObligation,
    impact: ImpactAnalysis,
    matcher: PathPatternMatcher,
) -> OmissionProof | NotOmittable:
    if not obligation.omit_allowed:
        return NotOmittable("policy does not allow omission")
    if not _graph_check_is_required(policy.catalog):
        return NotOmittable("policy has no required check of the dependency graph")
    if impact.global_risk_paths:
        return NotOmittable("global risk paths changed: " + ", ".join(impact.global_risk_paths))
    first_matches = (
        next(matcher.matches(pattern, impact.impacted_paths), None)
        for pattern in obligation.responsibility_paths
    )
    impacted_path = min(
        (path for path in first_matches if path is not None),
        key=utf16_sort_key,
        default=None,
    )
    if impacted_path is not None:
        return NotOmittable("impact intersects responsibility path " + impacted_path)
    impact_risks = set(impact.impacted_risk_classes)
    impacted_risk_class = next(
        (
            risk_class
            for risk_class in obligation.responsibility_risk_classes
            if risk_class in impact_risks
        ),
        None,
    )
    if impacted_risk_class is not None:
        return NotOmittable("impact intersects responsibility risk class " + impacted_risk_class)
    if not _surface_is_known(obligation, impact, matcher):
        return NotOmittable("dependency graph contains no part of the responsibility surface")
    return OmissionProof(
        obligation_id=obligation.obligation_id,
        rule_id=obligation.obligation_id + ":no-impact",
        repo_epoch_hash=hash_object(input.repo_epoch.to_identity_mapping()),
        diff_hash=input.diff.diff_hash,
        policy_hash=policy.policy_hash,
        graph_hash=input.dependency_graph.graph_hash,
        catalog_hash=policy.catalog_hash,
        predicates=OmissionPredicates(),
        assumptions=tuple(
            sorted(
                {
                    "base revision is admitted for the triggering event",
                    "dependency graph includes all known dependents for changed paths",
                    "required graph check rebuilds the dependency graph of the executed tree",
                    "validation catalog is closed over obligation and witness identities",
                },
                key=utf16_sort_key,
            )
        ),
        invalidates_when=tuple(
            sorted(
                {
                    "changed path is unknown",
                    "dependency graph is stale",
                    "diff is truncated",
                    "policy changes",
                    "validation catalog changes",
                },
                key=utf16_sort_key,
            )
        ),
    )


def catalog_permits_omission(catalog: ValidationCatalog) -> bool:
    """Tell whether any plan of this catalog may omit an obligation."""

    return _graph_check_is_required(catalog) and any(
        obligation.omit_allowed for obligation in catalog.obligations
    )


def _graph_check_is_required(catalog: ValidationCatalog) -> bool:
    """Tell whether every plan of this catalog runs a check that owns the graph artifact.

    The artifact cannot prove by itself which tree it describes. The check rebuilds it on
    the executed tree, so an outdated graph fails the same run that relied on it.
    """

    return any(
        not obligation.omit_allowed and DEPENDENCY_GRAPH_PATH in obligation.responsibility_paths
        for obligation in catalog.obligations
    )


def _surface_is_known(
    obligation: ValidationObligation,
    impact: ImpactAnalysis,
    matcher: PathPatternMatcher,
) -> bool:
    return not impact.graph_risk_classes.isdisjoint(obligation.responsibility_risk_classes) or any(
        next(matcher.matches(pattern, impact.graph_paths), None) is not None
        for pattern in obligation.responsibility_paths
    )

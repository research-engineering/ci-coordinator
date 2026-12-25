from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

import ci_coordinator.config_control as config_control
from ci_coordinator.config_control import ValidatedEpochDraft, admit_policy_document
from ci_coordinator.config_control.planning_projection import (
    __all__ as planning_projection_public_symbols,
)
from ci_coordinator.config_control.planning_projection import project_dynamic_ci_planning
from ci_coordinator.planning_core import AgentAdvicePolicy, PlanningPolicy

from ._epoch_support import (
    admitted_dynamic_epoch as _admitted_dynamic_epoch,
)
from ._epoch_support import dynamic_policy_source as _dynamic_policy_source


def test_admitted_projection_binds_closed_catalog_to_planning_policy() -> None:
    draft = _admitted_dynamic_epoch()

    projection = project_dynamic_ci_planning(draft)
    assert projection is not None
    policy = PlanningPolicy.from_projection(projection)

    assert policy.config_epoch_id == draft.epoch_id
    assert policy.compiled_policy_hash == draft.epoch_hash
    assert policy.policy_hash == projection.policy_hash
    assert policy.catalog is projection.validation_catalog
    assert [item.obligation_id for item in policy.catalog.obligations] == ["repository-quality"]
    assert [item.witness_id for item in policy.catalog.witnesses] == ["python-quality"]
    assert policy.agent_advice.enabled is False


def test_projection_has_a_bounded_typed_public_contract() -> None:
    assert config_control.__all__ == [
        "PolicySourceFormat",
        "PolicyPhase",
        "PolicyDiagnostic",
        "RepositoryScope",
        "ValidatedEpochDraft",
        "PolicyAdmissionResult",
        "admit_policy_document",
    ]
    assert {
        "DynamicCiPlanningProjection",
        "ExecutableWitness",
        "ExecutionProfile",
        "ShardingPolicy",
        "ValidationCatalog",
        "ValidationDepth",
        "ValidationObligation",
        "project_dynamic_ci_planning",
    } == set(planning_projection_public_symbols)


def _hybrid(rules: list[dict[str, Any]]) -> None:
    rules[0]["mode"] = "hybrid"


def _wider_window(rules: list[dict[str, Any]]) -> None:
    rules[0]["timing"] = {
        "expectedSignalTimeoutSeconds": 7200,
        "absenceVerificationWindowSeconds": 600,
        "absencePollLookbackSeconds": 7200,
        "lateFindingWindowSeconds": 172800,
        "mutableDecisionWindowSeconds": 600,
    }


def _other_signal(rules: list[dict[str, Any]]) -> None:
    rules[0]["expectedSignals"][0]["name"] = "Another CI"


def _preceding_overlapping_rule(rules: list[dict[str, Any]]) -> None:
    rules.insert(0, {**rules[0], "name": "first", "mode": "hybrid"})


@pytest.mark.parametrize(
    "change", [_hybrid, _wider_window, _other_signal, _preceding_overlapping_rule]
)
def test_policy_rules_change_the_epoch_but_no_runtime_planning_fact(
    change: Callable[[list[dict[str, Any]]], None],
) -> None:
    # Rules are recorded, not evaluated. Evaluating them (ROADMAP CI-073) must also
    # update the guides, the example policy and the proposal screen that say so.
    baseline = _admitted_dynamic_epoch()
    document = json.loads(_dynamic_policy_source())
    change(document["repository"]["rules"])
    changed = admit_policy_document(json.dumps(document).encode(), "json")
    assert isinstance(changed, ValidatedEpochDraft)
    assert changed.epoch_hash != baseline.epoch_hash

    before, after = (project_dynamic_ci_planning(draft) for draft in (baseline, changed))
    assert before is not None and after is not None
    assert (
        replace(
            after,
            _admitted_epoch=baseline,
            epoch_id=baseline.epoch_id,
            compiled_policy_hash=baseline.epoch_hash,
        )
        == before
    )

    document["repository"]["dynamicCi"] = None
    observe_only = admit_policy_document(json.dumps(document).encode(), "json")
    assert isinstance(observe_only, ValidatedEpochDraft)
    assert project_dynamic_ci_planning(observe_only) is None


@pytest.mark.parametrize(
    "model_id",
    ["model", "m" * 256, "\u00e9" * 129, "\U0001f600" * 256, "model\0suffix"],
    ids=["short", "ascii-limit", "over-256-bytes", "four-byte-limit", "nul"],
)
def test_every_admitted_model_identifier_reaches_the_planning_policy(model_id: str) -> None:
    draft = admit_policy_document(_source_with_model_id(model_id), "json")
    assert isinstance(draft, ValidatedEpochDraft)
    projection = project_dynamic_ci_planning(draft)
    assert projection is not None

    assert PlanningPolicy.from_projection(projection).agent_advice.model_id_allowlist == (model_id,)


@pytest.mark.parametrize("model_id", ["", "m" * 257, "\U0001f600" * 257])
def test_model_identifier_outside_the_policy_schema_stops_at_admission_and_at_planning(
    model_id: str,
) -> None:
    rejected = admit_policy_document(_source_with_model_id(model_id), "json")

    assert isinstance(rejected, tuple)
    assert rejected[0].instance_pointer == ("/repository/dynamicCi/agentAdvice/modelIdAllowlist/0")
    with pytest.raises(ValueError, match="model_id_allowlist"):
        AgentAdvicePolicy(model_id_allowlist=(model_id,))


def _source_with_model_id(model_id: str) -> bytes:
    document = json.loads(_dynamic_policy_source())
    document["repository"]["dynamicCi"]["agentAdvice"] = {
        "enabled": True,
        "modelIdAllowlist": [model_id],
        "promptHashAllowlist": ["a" * 64],
        "minConfidence": 0.7,
        "promptInjectionEvalRequired": True,
    }
    return json.dumps(document).encode()


def test_projection_rejects_compiled_catalog_with_copied_epoch_identity() -> None:
    draft = _admitted_dynamic_epoch()
    altered = replace(
        draft,
        compiled_policy_bytes=draft.compiled_policy_bytes.replace(
            b"repository-quality", b"repository-changed"
        ),
    )

    with pytest.raises(ValueError, match="compiled policy bytes do not match epoch hash"):
        project_dynamic_ci_planning(altered)


def test_policy_rejects_projection_facts_changed_after_epoch_admission() -> None:
    projection = project_dynamic_ci_planning(_admitted_dynamic_epoch())
    assert projection is not None
    obligation = projection.validation_catalog.obligations[0]
    altered = replace(
        projection,
        validation_catalog=replace(
            projection.validation_catalog,
            obligations=(replace(obligation, omit_allowed=False),),
        ),
    )

    with pytest.raises(ValueError, match="planning projection facts"):
        PlanningPolicy.from_projection(altered)

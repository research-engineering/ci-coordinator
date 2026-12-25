from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from ci_coordinator.target_authority_producers import (
    OwnerProjectionPolicy,
    ProjectionRule,
    TargetArtifactSources,
    TargetAuthorityProducerError,
    produce_observation,
    produce_registration,
    project_registration,
)
from ci_coordinator.target_authority_relation import (
    AuthorityField,
    EpochComponent,
    ExpectedTargetAuthorityRelation,
    TargetAuthorityEpoch,
    UnactivatedRelationClosure,
    close_target_authority_relation,
)

from .factories import ProducerFixture, digest, observed_candidate, producer_fixture

WITNESS_ID = "validation_witness:python-quality"
PROFILE_ID = "validation_profile:python-linux"
WORKFLOW_ID = "workflow:.github/workflows/ci.yml"


def test_independent_producers_close_the_exact_transition_relation() -> None:
    fixture = producer_fixture()

    registration = produce_registration(
        fixture.expected,
        fixture.target_artifacts,
        fixture.policy,
        fixture.registration_producer,
    )
    observation = produce_observation(
        fixture.candidates,
        fixture.policy,
        fixture.observation_producer,
        fixture.subject,
        fixture.expected.epoch,
    )
    closure = close_target_authority_relation(
        fixture.baseline,
        fixture.delta,
        registration.inventory,
        observation.inventory,
        observation.raw_domain,
        observation.projection_ledger,
    )

    assert isinstance(closure, UnactivatedRelationClosure)
    assert closure.to_mapping()["authorityState"] == "unactivated"


def test_observation_rejects_a_policy_that_omits_an_enumerated_candidate() -> None:
    fixture = producer_fixture()
    policy = OwnerProjectionPolicy(
        fixture.subject,
        fixture.policy.workflow_manifest_digest,
        fixture.policy.target_artifact_epoch_digest,
        fixture.policy.observation_authority_domain_digest,
        fixture.policy.registration_declaration_domain_digest,
        fixture.policy.rules[:-1],
    )
    epoch = _epoch_with_owner(fixture.expected.epoch, policy.policy_digest)

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_observation(
            fixture.candidates,
            policy,
            fixture.observation_producer,
            fixture.subject,
            epoch,
        )

    assert raised.value.code == "candidate_classification_domain_mismatch"


def test_observation_rejects_candidate_omission_from_the_bound_domain() -> None:
    fixture = producer_fixture()
    candidates = replace(
        fixture.candidates,
        candidates=fixture.candidates.candidates[:-1],
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_observation(
            candidates,
            fixture.policy,
            fixture.observation_producer,
            fixture.subject,
            fixture.expected.epoch,
        )

    assert raised.value.code == "owner_policy_domain_mismatch"


def test_observation_rejects_stale_candidate_evidence() -> None:
    fixture = producer_fixture()
    first = fixture.policy.rules[0]
    rules = (replace(first, evidence_digest=digest("stale")), *fixture.policy.rules[1:])
    policy = OwnerProjectionPolicy(
        fixture.subject,
        fixture.policy.workflow_manifest_digest,
        fixture.policy.target_artifact_epoch_digest,
        fixture.policy.observation_authority_domain_digest,
        fixture.policy.registration_declaration_domain_digest,
        rules,
    )
    epoch = _epoch_with_owner(fixture.expected.epoch, policy.policy_digest)

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_observation(
            fixture.candidates,
            policy,
            fixture.observation_producer,
            fixture.subject,
            epoch,
        )

    assert raised.value.code == "candidate_evidence_mismatch"


def test_observation_rejects_correlated_candidates_that_disagree_on_full_row() -> None:
    fixture = producer_fixture()
    original = next(
        candidate
        for candidate in fixture.candidates.candidates
        if candidate.candidate_id == "workflow:.github/workflows/ci.yml"
    )
    conflicting = observed_candidate(
        "workflow_blob:.github/workflows/ci.yml",
        "workflow_blob",
        original.source_locator,
        revision=2,
    )
    candidates = replace(
        fixture.candidates,
        candidates=tuple(
            conflicting if candidate.candidate_id == conflicting.candidate_id else candidate
            for candidate in fixture.candidates.candidates
        ),
    )
    policy = replace(
        fixture.policy,
        observation_authority_domain_digest=candidates.authority_domain_digest,
        rules=tuple(
            replace(rule, evidence_digest=conflicting.evidence_digest)
            if rule.candidate_id == conflicting.candidate_id
            else rule
            for rule in fixture.policy.rules
        ),
    )
    epoch = _epoch_with_owner(fixture.expected.epoch, policy.policy_digest)

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_observation(
            candidates,
            policy,
            fixture.observation_producer,
            fixture.subject,
            epoch,
        )

    assert raised.value.code == "correlated_projection_mismatch"


def test_observation_rejects_cross_epoch_candidate_components() -> None:
    fixture = producer_fixture()
    candidates = replace(fixture.candidates, target_policy_digest=digest("other-policy"))

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_observation(
            candidates,
            fixture.policy,
            fixture.observation_producer,
            fixture.subject,
            fixture.expected.epoch,
        )

    assert raised.value.code == "observation_epoch_mismatch"


def test_observation_rejects_forged_target_artifact_epoch() -> None:
    fixture = producer_fixture()
    candidates = replace(
        fixture.candidates,
        target_artifact_epoch_digest=digest("other-target-artifacts"),
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_observation(
            candidates,
            fixture.policy,
            fixture.observation_producer,
            fixture.subject,
            fixture.expected.epoch,
        )

    assert raised.value.code == "owner_policy_source_mismatch"


def test_registration_rejects_owner_policy_key_domain_omission() -> None:
    fixture = producer_fixture()
    policy = OwnerProjectionPolicy(
        fixture.subject,
        fixture.policy.workflow_manifest_digest,
        fixture.policy.target_artifact_epoch_digest,
        fixture.policy.observation_authority_domain_digest,
        fixture.policy.registration_declaration_domain_digest,
        tuple(rule for rule in fixture.policy.rules if rule.candidate_id != WITNESS_ID),
    )
    epoch = _epoch_with_owner(fixture.expected.epoch, policy.policy_digest)
    expected = ExpectedTargetAuthorityRelation(
        fixture.expected.subject,
        epoch,
        fixture.expected.baseline_digest,
        fixture.expected.delta_digest,
        fixture.expected.rows,
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_registration(
            expected,
            fixture.target_artifacts,
            policy,
            fixture.registration_producer,
        )

    assert raised.value.code == "registration_key_domain_mismatch"


def test_registration_rejects_changed_target_artifact_sources() -> None:
    fixture = producer_fixture()
    version = "c" * 40
    changed_sources = TargetArtifactSources(
        fixture.target_artifacts.policy,
        replace(fixture.target_artifacts.registry, generator_version=version),
        replace(fixture.target_artifacts.lab_profile, expected_coordinator_commit=version),
        fixture.target_artifacts.scenarios,
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_registration(
            fixture.expected,
            changed_sources,
            fixture.policy,
            fixture.registration_producer,
        )

    assert raised.value.code == "owner_policy_source_mismatch"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("disposition", "owner_approved_non_authority"),
        ("semantic_owner", "another-owner"),
        ("source_locator", "git:another-source"),
    ],
)
def test_registration_rejects_owner_metadata_that_contradicts_the_expected_row(
    field: str,
    value: Any,
) -> None:
    fixture = producer_fixture()
    rules = tuple(
        replace(rule, **{field: value}) if rule.candidate_id == WORKFLOW_ID else rule
        for rule in fixture.policy.rules
    )

    assert _registration_error(fixture, rules) == "registration_owner_projection_mismatch"


def test_registration_rejects_a_declaration_without_an_owner_rule() -> None:
    fixture = producer_fixture()
    rules = tuple(
        replace(rule, candidate_id=f"{WITNESS_ID}-renamed")
        if rule.candidate_id == WITNESS_ID
        else rule
        for rule in fixture.policy.rules
    )

    assert _registration_error(fixture, rules) == "registration_declaration_unclassified"


def test_registration_rejects_stale_declaration_evidence() -> None:
    fixture = producer_fixture()
    rules = tuple(
        replace(rule, evidence_digest=digest("stale")) if rule.candidate_id == WITNESS_ID else rule
        for rule in fixture.policy.rules
    )

    assert _registration_error(fixture, rules) == "registration_declaration_evidence_mismatch"


def test_registration_rejects_a_declaration_projected_across_row_families() -> None:
    fixture = producer_fixture()

    assert (
        _registration_error(fixture, _rules_with_exchanged_rows(fixture))
        == "registration_declaration_family_mismatch"
    )


def test_registration_rejects_a_declaration_that_contradicts_the_expected_row() -> None:
    fixture = producer_fixture()
    expected = replace(
        fixture.expected,
        rows=tuple(
            replace(
                row,
                fields=(
                    replace(row.fields[0], field=AuthorityField.present({"other": True})),
                    *row.fields[1:],
                ),
            )
            if row.key.family == "validation_witness"
            else row
            for row in fixture.expected.rows
        ),
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_registration(
            expected,
            fixture.target_artifacts,
            fixture.policy,
            fixture.registration_producer,
        )

    assert raised.value.code == "registration_declaration_row_mismatch"


def test_registration_rejects_declarations_from_another_repository_scope() -> None:
    fixture = producer_fixture()
    candidates = replace(
        fixture.registration_candidates,
        scope=replace(fixture.subject.scope, repository_id=99),
    )
    policy = replace(
        fixture.policy,
        registration_declaration_domain_digest=candidates.candidate_set_digest,
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        project_registration(
            _expected_for(fixture, policy),
            candidates,
            policy,
            fixture.registration_producer,
        )

    assert raised.value.code == "registration_scope_mismatch"


@pytest.mark.parametrize("component", ["policy", "catalog", "registry"])
def test_registration_rejects_declarations_from_another_target_epoch(component: str) -> None:
    fixture = producer_fixture()
    change: dict[str, Any] = {component: EpochComponent.present(digest("another-epoch"))}
    epoch = replace(fixture.expected.epoch, **change)

    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_registration(
            replace(fixture.expected, epoch=epoch),
            fixture.target_artifacts,
            fixture.policy,
            fixture.registration_producer,
        )

    assert raised.value.code == "registration_epoch_mismatch"


def test_observation_rejects_candidates_from_another_repository_scope() -> None:
    fixture = producer_fixture()
    candidates = replace(
        fixture.candidates,
        scope=replace(fixture.subject.scope, repository_id=99),
    )
    policy = replace(
        fixture.policy,
        observation_authority_domain_digest=candidates.authority_domain_digest,
    )
    epoch = _epoch_with_owner(fixture.expected.epoch, policy.policy_digest)

    assert (
        _observation_error(replace(fixture, candidates=candidates, policy=policy), epoch)
        == "observation_scope_mismatch"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"phase": "native_baseline"},
        {"registry": EpochComponent.unknown("not observed")},
        {"owner": EpochComponent.unknown("not observed")},
    ],
    ids=["native-phase", "unknown-registry", "unknown-owner"],
)
def test_observation_requires_one_complete_adapted_target_epoch(change: dict[str, Any]) -> None:
    fixture = producer_fixture()
    epoch = replace(fixture.expected.epoch, **change)

    assert _observation_error(fixture, epoch) == "observation_epoch_incomplete"


def test_observation_rejects_a_candidate_projected_across_row_families() -> None:
    fixture = producer_fixture()
    policy = replace(fixture.policy, rules=_rules_with_exchanged_rows(fixture))
    epoch = _epoch_with_owner(fixture.expected.epoch, policy.policy_digest)

    assert _observation_error(replace(fixture, policy=policy), epoch) == "candidate_family_mismatch"


def test_owner_policy_must_be_the_owner_component_of_the_target_epoch() -> None:
    fixture = producer_fixture()
    epoch = _epoch_with_owner(fixture.expected.epoch, digest("another-owner"))

    assert _observation_error(fixture, epoch) == "owner_policy_epoch_mismatch"


def _rules_with_exchanged_rows(fixture: ProducerFixture) -> tuple[ProjectionRule, ...]:
    by_id = {rule.candidate_id: rule for rule in fixture.policy.rules}
    exchanged = {WITNESS_ID: by_id[PROFILE_ID], PROFILE_ID: by_id[WITNESS_ID]}
    return tuple(
        replace(rule, row_key=other.row_key, source_locator=other.source_locator)
        if (other := exchanged.get(rule.candidate_id)) is not None
        else rule
        for rule in fixture.policy.rules
    )


def _registration_error(fixture: ProducerFixture, rules: tuple[ProjectionRule, ...]) -> str:
    policy = replace(fixture.policy, rules=rules)
    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_registration(
            _expected_for(fixture, policy),
            fixture.target_artifacts,
            policy,
            fixture.registration_producer,
        )
    return raised.value.code


def _observation_error(fixture: ProducerFixture, epoch: TargetAuthorityEpoch) -> str:
    with pytest.raises(TargetAuthorityProducerError) as raised:
        produce_observation(
            fixture.candidates,
            fixture.policy,
            fixture.observation_producer,
            fixture.subject,
            epoch,
        )
    return raised.value.code


def _expected_for(
    fixture: ProducerFixture, policy: OwnerProjectionPolicy
) -> ExpectedTargetAuthorityRelation:
    return replace(
        fixture.expected,
        epoch=_epoch_with_owner(fixture.expected.epoch, policy.policy_digest),
    )


def _epoch_with_owner(epoch: TargetAuthorityEpoch, owner_digest: str) -> TargetAuthorityEpoch:
    return replace(epoch, owner=EpochComponent.present(owner_digest))

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from ci_coordinator.target_authority_relation import (
    AuthorityIntroduction,
    AuthorityTransitionDelta,
    BaselineDisposition,
    ExpectedTargetAuthorityRelation,
    PhaseZeroBaseline,
    ProducerIdentity,
    RelationRejected,
    TargetAuthorityKey,
    TargetAuthorityRow,
    apply_transition,
)
from ci_coordinator.target_authority_relation.limits import MAX_RELATION_ROWS

from .factories import (
    RelationFixture,
    digest,
    native_epoch,
    relation_fixture,
    row,
    subject,
    target_epoch,
)


def test_closed_delta_conserves_every_baseline_member_and_attributes_successors() -> None:
    fixture = relation_fixture()

    assert isinstance(fixture.expected, ExpectedTargetAuthorityRelation)
    assert len(fixture.expected.rows) == 3
    assert fixture.expected.baseline_digest == fixture.baseline.baseline_digest
    assert fixture.expected.delta_digest == fixture.delta.delta_digest


@pytest.mark.parametrize(
    ("mutate", "code"),
    (
        (
            lambda fixture: replace(
                fixture.delta,
                dispositions=fixture.delta.dispositions[1:],
            ),
            "missing_baseline_disposition",
        ),
        (
            lambda fixture: replace(
                fixture.delta,
                dispositions=tuple(
                    sorted(
                        (
                            *fixture.delta.dispositions,
                            BaselineDisposition(
                                row("provider_gate", "unseen-gate").key,
                                "retired",
                                (),
                                "not present in baseline",
                            ),
                        ),
                        key=lambda item: item.sort_key,
                    )
                ),
            ),
            "extra_baseline_disposition",
        ),
        (
            lambda fixture: replace(
                fixture.delta,
                dispositions=tuple(
                    replace(item, successors=(row(revision=2),))
                    if item.kind == "retained"
                    else item
                    for item in fixture.delta.dispositions
                ),
            ),
            "invalid_retention",
        ),
        (
            lambda fixture: replace(
                fixture.delta,
                dispositions=tuple(
                    replace(
                        item,
                        successors=(
                            next(
                                row for row in fixture.baseline.rows if row.key == item.predecessor
                            ),
                        ),
                    )
                    if item.kind == "replaced"
                    else item
                    for item in fixture.delta.dispositions
                ),
            ),
            "invalid_replacement",
        ),
    ),
)
def test_transition_counterexamples_produce_no_expected_relation(
    mutate: Callable[[RelationFixture], AuthorityTransitionDelta],
    code: str,
) -> None:
    fixture = relation_fixture()
    mutant = mutate(fixture)

    outcome = apply_transition(fixture.baseline, mutant)

    assert isinstance(outcome, RelationRejected)
    assert code in {finding.code for finding in outcome.findings}


def test_empty_phase_zero_baseline_is_unrepresentable() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        PhaseZeroBaseline(
            subject(),
            native_epoch(),
            ProducerIdentity("baseline", "1"),
            digest("native-owner"),
            (),
        )


def test_complete_retirement_cannot_create_vacuous_expected_relation() -> None:
    baseline_row = row()
    baseline = PhaseZeroBaseline(
        subject(),
        native_epoch(),
        ProducerIdentity("baseline", "1"),
        digest("native-owner"),
        (baseline_row,),
    )
    delta = AuthorityTransitionDelta(
        subject(),
        baseline.baseline_digest,
        target_epoch(),
        ProducerIdentity("transition", "1"),
        digest("target-owner"),
        (BaselineDisposition(baseline_row.key, "retired", (), "retired by owner"),),
    )

    outcome = apply_transition(baseline, delta)

    assert isinstance(outcome, RelationRejected)
    assert {finding.code for finding in outcome.findings} == {"relation_became_empty"}


def test_successor_key_collision_is_rejected() -> None:
    fixture = relation_fixture()
    collision = AuthorityIntroduction(fixture.expected.rows[0], "duplicate successor")
    delta = replace(
        fixture.delta,
        introductions=tuple(
            sorted((*fixture.delta.introductions, collision), key=lambda item: item.sort_key)
        ),
    )

    outcome = apply_transition(fixture.baseline, delta)

    assert isinstance(outcome, RelationRejected)
    assert "successor_key_collision" in {finding.code for finding in outcome.findings}


def test_retired_key_cannot_be_reintroduced_as_a_disguised_replacement() -> None:
    fixture = relation_fixture()
    retained = next(item for item in fixture.delta.dispositions if item.kind == "retained")
    disguised_retirement = replace(
        retained,
        kind="retired",
        successors=(),
        reason="claimed retirement",
    )
    delta = replace(
        fixture.delta,
        dispositions=tuple(
            sorted(
                (
                    disguised_retirement,
                    *(item for item in fixture.delta.dispositions if item is not retained),
                ),
                key=lambda item: item.sort_key,
            )
        ),
        introductions=tuple(
            sorted(
                (
                    *fixture.delta.introductions,
                    AuthorityIntroduction(retained.successors[0], "disguised replacement"),
                ),
                key=lambda item: item.sort_key,
            )
        ),
    )

    outcome = apply_transition(fixture.baseline, delta)

    assert isinstance(outcome, RelationRejected)
    assert "invalid_introduction" in {finding.code for finding in outcome.findings}


_RETIRED = row("job", ".github/workflows/full.yml#lint")
_OTHER = row("job", ".github/workflows/full.yml#test")


@pytest.mark.parametrize(
    ("decisions", "rejected"),
    [
        pytest.param(
            {_RETIRED: ("retired",), _OTHER: ("replaced", _RETIRED)},
            _OTHER,
            id="retired-row-returns",
        ),
        pytest.param(
            {_RETIRED: ("retired",), _OTHER: ("replaced", replace(_RETIRED, semantic_owner="x"))},
            _OTHER,
            id="retired-key-returns-changed",
        ),
        pytest.param(
            {_RETIRED: ("replaced", _OTHER), _OTHER: ("replaced", _RETIRED)},
            _RETIRED,
            id="unchanged-rows-swap-decisions",
        ),
        pytest.param(
            {
                _RETIRED: ("replaced", replace(_RETIRED, semantic_owner="x")),
                _OTHER: ("retired",),
            },
            None,
            id="own-replacement",
        ),
        pytest.param(
            {
                _RETIRED: ("replaced", replace(_OTHER, semantic_owner="x")),
                _OTHER: ("replaced", row("job", ".github/workflows/full.yml#unit")),
            },
            None,
            id="rename-chain",
        ),
    ],
)
def test_retired_or_unchanged_member_cannot_return_through_another_decision(
    decisions: dict[TargetAuthorityRow, tuple[Any, ...]],
    rejected: TargetAuthorityRow | None,
) -> None:
    fixture = relation_fixture()
    members = tuple(sorted(decisions, key=lambda item: item.key.sort_key))
    baseline = replace(fixture.baseline, rows=members)
    delta = replace(
        fixture.delta,
        baseline_digest=baseline.baseline_digest,
        dispositions=tuple(
            BaselineDisposition(
                member.key, decisions[member][0], tuple(decisions[member][1:]), "owner decision"
            )
            for member in members
        ),
    )

    outcome = apply_transition(baseline, delta)

    if rejected is None:
        assert isinstance(outcome, ExpectedTargetAuthorityRelation)
        return
    assert isinstance(outcome, RelationRejected)
    assert {finding.code for finding in outcome.findings} == {"invalid_replacement"}
    assert f"job:{rejected.key.member_id}" in {item.coordinate for item in outcome.findings}


def test_transition_disposition_count_is_bounded_before_comparison() -> None:
    dispositions = tuple(
        BaselineDisposition(
            TargetAuthorityKey("job", f"job-{index:05d}"),
            "retired",
            (),
            "bounded fixture",
        )
        for index in range(MAX_RELATION_ROWS + 1)
    )

    with pytest.raises(ValueError, match="dispositions exceed the relation bound"):
        AuthorityTransitionDelta(
            subject(),
            digest("baseline"),
            target_epoch(),
            ProducerIdentity("transition", "1"),
            digest("target-owner"),
            dispositions,
        )


def test_owner_approval_must_equal_its_exact_epoch_owner() -> None:
    with pytest.raises(ValueError, match="native owner epoch"):
        PhaseZeroBaseline(
            subject(),
            native_epoch(),
            ProducerIdentity("baseline", "1"),
            digest("other-owner"),
            (row(),),
        )

    fixture = relation_fixture()
    with pytest.raises(ValueError, match="adapted owner epoch"):
        replace(fixture.delta, owner_approval_digest=digest("other-owner"))


def test_transition_of_another_subject_is_rejected() -> None:
    fixture = relation_fixture()

    outcome = apply_transition(
        fixture.baseline,
        replace(fixture.delta, subject=replace(subject(), authority_id="another-authority")),
    )

    assert isinstance(outcome, RelationRejected)
    assert {finding.code for finding in outcome.findings} == {"subject_mismatch"}


def test_phase_zero_baseline_rejects_unknown_row_fields() -> None:
    fixture = relation_fixture()

    with pytest.raises(ValueError, match="baseline cannot contain unknown row fields"):
        replace(fixture.baseline, rows=(row(unknown_field="activeState"),))


def test_expected_relation_rejects_unknown_row_fields() -> None:
    fixture = relation_fixture()

    with pytest.raises(ValueError, match="relation cannot contain unknown row fields"):
        replace(fixture.expected, rows=(row(unknown_field="activeState"),))


@pytest.mark.parametrize(
    ("kind", "successors", "reason"),
    [
        ("renamed", (row(),), "kind is not admitted"),
        ("retained", (), "requires exactly one successor"),
        ("retained", (row(member_id="a.yml"), row(member_id="b.yml")), "exactly one successor"),
        ("replaced", (), "requires a successor"),
        ("retired", (row(),), "cannot have a successor"),
        ("replaced", (row(unknown_field="activeState"),), "cannot contain unknown fields"),
    ],
    ids=[
        "unadmitted-kind",
        "retained-without-successor",
        "retained-with-two-successors",
        "replaced-without-successor",
        "retired-with-successor",
        "unknown-successor",
    ],
)
def test_baseline_disposition_rejects_a_successor_set_its_kind_does_not_admit(
    kind: str,
    successors: tuple[TargetAuthorityRow, ...],
    reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        BaselineDisposition(row().key, kind, successors, "owner decision")  # type: ignore[arg-type]


def test_authority_introduction_rejects_an_unknown_row() -> None:
    with pytest.raises(ValueError, match="requires one complete exact row"):
        AuthorityIntroduction(row(unknown_field="activeState"), "owner decision")


@pytest.mark.parametrize("member", ["dispositions", "introductions"])
@pytest.mark.parametrize("defect", ["duplicate", "unordered"])
def test_transition_members_must_be_canonical_and_unique(member: str, defect: str) -> None:
    fixture = relation_fixture()
    introductions = tuple(
        AuthorityIntroduction(row("validation_profile", member_id), "owner decision")
        for member_id in ("backend-tests", "frontend-tests")
    )
    delta = replace(fixture.delta, introductions=introductions)
    first, second = getattr(delta, member)
    change: dict[str, Any] = {
        member: (first, first, second) if defect == "duplicate" else (second, first)
    }

    with pytest.raises(ValueError, match=f"{member} must be canonical and unique"):
        replace(delta, **change)

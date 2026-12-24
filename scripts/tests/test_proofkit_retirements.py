from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass

import pytest
from scripts.proofkit_common import JsonObject
from scripts.proofkit_retirements import (
    admitted_proof_owner_retirements,
    applied_requirement_replacements,
    normalized_owner_rows,
    owner_binding_digest,
    proof_like_path_patterns_for_range,
    retired_proof_owner_paths,
)


def test_owner_rows_normalize_historical_set_order_without_weakening_manifest() -> None:
    document = {
        "bindings": [
            {
                "requirementId": "REQ-1",
                "scenarioId": "SCN-1",
                "witnessId": "WIT-1",
                "witnessKind": "test",
                "witnessPath": "scripts/retired.py",
                "commandIds": ["test", "lint", "test"],
                "environmentClasses": ["python-3.14", "local"],
            }
        ]
    }

    assert normalized_owner_rows(document, ["scripts/retired.py"]) == [
        {
            "requirementId": "REQ-1",
            "scenarioId": "SCN-1",
            "witnessId": "WIT-1",
            "witnessKind": "test",
            "witnessPath": "scripts/retired.py",
            "commandIds": ["lint", "test"],
            "environmentClasses": ["local", "python-3.14"],
        }
    ]


def test_retirement_manifest_still_rejects_noncanonical_current_sets() -> None:
    manifest = {
        "schemaVersion": 2,
        "requirementReplacements": [],
        "transitions": [
            {
                "transitionId": "retirement",
                "baselineVariants": [
                    {
                        "bindingState": "unbound",
                        "bindingSetSha256": "0" * 64,
                        "affectedRequirementIds": [],
                    }
                ],
                "paths": ["scripts/retired.py"],
                "disposition": {
                    "kind": "obsolete",
                    "authorityRefs": ["REQ-Z", "REQ-A"],
                    "rationale": "The owner is obsolete.",
                },
            }
        ],
    }

    with pytest.raises(ValueError, match="authority refs canonical order"):
        retired_proof_owner_paths(manifest)


_RETIRED_TEST = "scripts/tests/test_retired.py"
_SOURCE = "backend/src/ci_coordinator/owner.py"


def _bindings(
    *rows: tuple[str, str, str], requirement_ids: tuple[str, ...] = ("REQ-OWNER",)
) -> JsonObject:
    return {
        "requirements": [{"requirementId": identifier} for identifier in requirement_ids],
        "bindings": [
            {
                "requirementId": requirement_id,
                "scenarioId": f"scenario-{index}",
                "witnessId": f"witness-{index}",
                "witnessKind": witness_kind,
                "witnessPath": witness_path,
                "commandIds": ["test"],
                "environmentClasses": ["local"],
            }
            for index, (requirement_id, witness_kind, witness_path) in enumerate(rows)
        ],
    }


def _admit_retirement(
    base: JsonObject,
    head: JsonObject,
    *,
    path: str = _RETIRED_TEST,
    missing_at_head: tuple[str, ...] = (),
    replacements: tuple[tuple[str, str], ...] = (),
) -> set[str]:
    return admitted_proof_owner_retirements(
        base_bindings=base,
        deleted_proof_like_paths=[path],
        head_bindings=head,
        head_path_exists=lambda candidate: candidate not in {path, *missing_at_head},
        manifest=_manifest(
            _transition(base, path), replacements=[_pair(*pair) for pair in replacements]
        ),
    )


def _transition(base: JsonObject, *paths: str) -> JsonObject:
    rows = normalized_owner_rows(base, paths)
    return {
        "transitionId": "retirement",
        "baselineVariants": [
            {
                "bindingState": "bound" if rows else "unbound",
                "bindingSetSha256": owner_binding_digest(rows),
                "affectedRequirementIds": sorted({str(row["requirementId"]) for row in rows}),
            }
        ],
        "paths": sorted(paths),
        "disposition": {
            "kind": "obsolete",
            "authorityRefs": ["REQ-OWNER"],
            "rationale": "The owner is obsolete.",
        },
    }


def _manifest(*transitions: JsonObject, replacements: list[JsonObject]) -> JsonObject:
    return {
        "schemaVersion": 2,
        "requirementReplacements": replacements,
        "transitions": list(transitions),
    }


def _pair(previous: str, following: str) -> JsonObject:
    return {"nextRequirementId": following, "previousRequirementId": previous}


@pytest.mark.parametrize(
    "retained",
    (
        (("technical", _SOURCE),),
        (("technical", _SOURCE), ("falsification", "backend/tests/unit/conftest.py")),
        (("technical", _SOURCE), ("contract", "scripts/tests/test_successor.py")),
        (("technical", _SOURCE), ("falsification", "scripts/tests/test_missing.py")),
    ),
)
def test_retirement_cannot_remove_the_last_executable_test(
    retained: tuple[tuple[str, str], ...],
) -> None:
    head_rows = tuple(("REQ-OWNER", kind, path) for kind, path in retained)
    base = _bindings(*head_rows[:1], ("REQ-OWNER", "falsification", _RETIRED_TEST))

    with pytest.raises(ValueError, match=r"without a live head witness: REQ-OWNER$"):
        _admit_retirement(
            base, _bindings(*head_rows), missing_at_head=("scripts/tests/test_missing.py",)
        )


def test_retirement_admits_a_requirement_with_another_live_executable_test() -> None:
    source = ("REQ-OWNER", "technical", _SOURCE)
    base = _bindings(source, ("REQ-OWNER", "falsification", _RETIRED_TEST))
    head = _bindings(source, ("REQ-OWNER", "falsification", "scripts/tests/test_successor.py"))

    assert _admit_retirement(base, head) == {_RETIRED_TEST}


def test_retirement_does_not_demand_a_test_that_the_baseline_never_had() -> None:
    retired = "backend/src/ci_coordinator/retired.py"
    base = _bindings(("REQ-OWNER", "technical", _SOURCE), ("REQ-OWNER", "technical", retired))
    head = _bindings(("REQ-OWNER", "technical", _SOURCE))

    assert _admit_retirement(base, head, path=retired) == {retired}


def test_replacement_does_not_excuse_a_requirement_that_remains_at_head() -> None:
    base = _bindings(
        ("REQ-OWNER", "contract", "compose.yaml"),
        ("REQ-OWNER", "falsification", _RETIRED_TEST),
        ("REQ-OTHER", "falsification", "scripts/tests/test_other.py"),
        requirement_ids=("REQ-OTHER", "REQ-OWNER"),
    )
    head = _bindings(
        ("REQ-OWNER", "contract", "compose.yaml"),
        ("REQ-OTHER", "falsification", "scripts/tests/test_other.py"),
        requirement_ids=("REQ-OTHER", "REQ-OWNER"),
    )

    with pytest.raises(ValueError, match=r"without a live head witness: REQ-OWNER$"):
        _admit_retirement(base, head, replacements=(("REQ-OWNER", "REQ-OTHER"),))


def test_replacement_applies_after_the_previous_requirement_left_the_head() -> None:
    base = _bindings(
        ("REQ-OWNER", "contract", "compose.yaml"),
        ("REQ-OWNER", "falsification", _RETIRED_TEST),
    )
    head = _bindings(
        ("REQ-NEXT", "falsification", "scripts/tests/test_next.py"),
        requirement_ids=("REQ-NEXT",),
    )

    assert _admit_retirement(base, head, replacements=(("REQ-OWNER", "REQ-NEXT"),)) == {
        _RETIRED_TEST
    }
    with pytest.raises(ValueError, match=r"without a live head witness: REQ-OWNER$"):
        _admit_retirement(base, head)


def test_applied_replacements_report_only_pairs_used_by_the_range() -> None:
    base = _bindings(requirement_ids=("REQ-KEPT", "REQ-OWNER"))
    head = _bindings(requirement_ids=("REQ-KEPT", "REQ-NEXT"))
    manifest = {
        "schemaVersion": 2,
        "requirementReplacements": [
            {"nextRequirementId": "REQ-A", "previousRequirementId": "REQ-HISTORICAL"},
            {"nextRequirementId": "REQ-B", "previousRequirementId": "REQ-KEPT"},
            {"nextRequirementId": "REQ-NEXT", "previousRequirementId": "REQ-OWNER"},
        ],
        "transitions": [],
    }

    assert applied_requirement_replacements(
        base_bindings=base, head_bindings=head, manifest=manifest
    ) == [{"nextRequirementId": "REQ-NEXT", "previousRequirementId": "REQ-OWNER"}]


_ALSO_RETIRED = "scripts/tests/test_retired_as_well.py"
_SUCCESSOR = "scripts/tests/test_successor.py"
_UNDECLARED = "scripts/tests/test_undeclared.py"


@dataclass(slots=True)
class _RetirementRange:
    base: JsonObject
    head: JsonObject
    deleted: set[str]
    present: set[str]
    manifest: JsonObject

    @property
    def transition(self) -> JsonObject:
        transition: JsonObject = self.manifest["transitions"][0]
        return transition

    @property
    def variant(self) -> JsonObject:
        variant: JsonObject = self.transition["baselineVariants"][0]
        return variant

    def declare_current_base(self) -> None:
        """Commit the edited base, so that only the rule under test can reject the range."""
        self.transition.update(_transition(self.base, _RETIRED_TEST, _ALSO_RETIRED))

    def admit(self) -> set[str]:
        return admitted_proof_owner_retirements(
            base_bindings=self.base,
            deleted_proof_like_paths=sorted(self.deleted),
            head_bindings=self.head,
            head_path_exists=self.present.__contains__,
            manifest=self.manifest,
        )


def _admissible_range() -> _RetirementRange:
    base = _bindings(
        ("REQ-OWNER", "falsification", _RETIRED_TEST),
        ("REQ-OWNER", "falsification", _ALSO_RETIRED),
    )
    return _RetirementRange(
        base=base,
        head=_bindings(("REQ-OWNER", "falsification", _SUCCESSOR)),
        deleted={_RETIRED_TEST, _ALSO_RETIRED},
        present={_SUCCESSOR},
        manifest=_manifest(_transition(base, _RETIRED_TEST, _ALSO_RETIRED), replacements=[]),
    )


def test_retirement_returns_exactly_the_declared_deleted_paths() -> None:
    subject = _admissible_range()
    subject.deleted.add(_UNDECLARED)
    historical = _transition(_bindings(), "scripts/tests/test_retired_earlier.py")
    subject.manifest["transitions"].append(historical | {"transitionId": "historical"})

    assert subject.admit() == {_RETIRED_TEST, _ALSO_RETIRED}


def test_retirement_admits_paths_that_the_baseline_left_unbound() -> None:
    subject = _admissible_range()
    subject.base["bindings"].clear()
    subject.declare_current_base()

    assert subject.variant["bindingState"] == "unbound"
    assert subject.admit() == {_RETIRED_TEST, _ALSO_RETIRED}


def _unbind_one_path_at_base(subject: _RetirementRange) -> None:
    subject.base["bindings"].pop()
    subject.declare_current_base()


def _declare_an_unbound_base_as_bound(subject: _RetirementRange) -> None:
    subject.base["bindings"].clear()
    subject.declare_current_base()
    subject.variant.update(bindingState="bound")


def _retain_only_an_unrelated_witness(subject: _RetirementRange) -> None:
    subject.head = _bindings(
        ("REQ-OTHER", "falsification", _SUCCESSOR), requirement_ids=("REQ-OTHER", "REQ-OWNER")
    )


def _degrade_the_witness_class(subject: _RetirementRange) -> None:
    retired = "scripts/retired_owner.py"
    contract = ("REQ-OWNER", "contract", "docs/owner.md")
    subject.base = _bindings(contract, ("REQ-OWNER", "technical", retired))
    subject.head = _bindings(contract)
    subject.deleted = {retired}
    subject.present = {"docs/owner.md"}
    subject.transition.update(_transition(subject.base, retired))


@pytest.mark.parametrize(
    ("change", "message"),
    (
        pytest.param(
            lambda subject: subject.manifest["transitions"].append(deepcopy(subject.transition)),
            rf"path is declared more than once: {_RETIRED_TEST}$",
            id="path-declared-twice",
        ),
        pytest.param(
            lambda subject: subject.deleted.remove(_ALSO_RETIRED),
            rf"only partially present in the range: {_ALSO_RETIRED}$",
            id="partial-transition",
        ),
        pytest.param(
            lambda subject: subject.present.add(_RETIRED_TEST),
            r"retains a head path: retirement$",
            id="head-path-retained",
        ),
        pytest.param(
            lambda subject: subject.head["bindings"].append(subject.base["bindings"][0]),
            r"retains a head binding: retirement$",
            id="head-binding-retained",
        ),
        pytest.param(
            _unbind_one_path_at_base,
            rf"mixed baseline binding state: {_ALSO_RETIRED}$",
            id="mixed-baseline-state",
        ),
        pytest.param(
            _declare_an_unbound_base_as_bound,
            r"baseline variant changed: retirement$",
            id="wrong-baseline-state",
        ),
        pytest.param(
            lambda subject: subject.base["bindings"][0].update(commandIds=["lint"]),
            r"baseline variant changed: retirement$",
            id="wrong-binding-digest",
        ),
        pytest.param(
            lambda subject: subject.variant.update(
                affectedRequirementIds=["REQ-OTHER", "REQ-OWNER"]
            ),
            r"baseline variant changed: retirement$",
            id="wrong-affected-requirements",
        ),
        pytest.param(
            _retain_only_an_unrelated_witness,
            r"without a live head witness: REQ-OWNER$",
            id="unrelated-witness",
        ),
        pytest.param(
            lambda subject: subject.present.clear(),
            r"without a live head witness: REQ-OWNER$",
            id="absent-witness-file",
        ),
        pytest.param(
            lambda subject: subject.head["requirements"].clear(),
            r"without a live head witness: REQ-OWNER$",
            id="removed-requirement-without-replacement",
        ),
        pytest.param(
            _degrade_the_witness_class,
            r"without a live head witness: REQ-OWNER$",
            id="contract-only-witness",
        ),
    ),
)
def test_retirement_rejects_each_incoherent_range(
    change: Callable[[_RetirementRange], object], message: str
) -> None:
    subject = _admissible_range()
    change(subject)

    with pytest.raises(ValueError, match=message):
        subject.admit()


@pytest.mark.parametrize(
    ("change", "message"),
    (
        pytest.param(
            lambda subject: subject.manifest.update(schemaVersion=1),
            "schema version is unsupported",
            id="schema-version",
        ),
        pytest.param(
            lambda subject: subject.manifest.update(
                requirementReplacements=[_pair("REQ-A", "REQ-A")]
            ),
            "replacement must change identity",
            id="replacement-by-itself",
        ),
        pytest.param(
            lambda subject: subject.manifest.update(
                requirementReplacements=[_pair("REQ-B", "REQ-D"), _pair("REQ-A", "REQ-C")]
            ),
            "replacements must be canonically ordered",
            id="unordered-replacements",
        ),
        pytest.param(
            lambda subject: subject.manifest.update(
                requirementReplacements=[_pair("REQ-A", "REQ-C"), _pair("REQ-A", "REQ-D")]
            ),
            "previous requirement ids must be unique",
            id="two-replacements-of-one-requirement",
        ),
        pytest.param(
            lambda subject: subject.manifest.update(
                requirementReplacements=[_pair("REQ-A", "REQ-C"), _pair("REQ-B", "REQ-C")]
            ),
            "next requirement ids must be unique",
            id="one-replacement-of-two-requirements",
        ),
        pytest.param(
            lambda subject: subject.transition["disposition"].update(kind="moved"),
            "disposition must be explicit obsolete",
            id="disposition-kind",
        ),
        pytest.param(
            lambda subject: subject.transition["disposition"].update(authorityRefs=[]),
            "authority refs must be a non-empty string array",
            id="disposition-authority",
        ),
        pytest.param(
            lambda subject: subject.transition["disposition"].update(rationale=""),
            "retirement rationale must be a non-empty string",
            id="disposition-rationale",
        ),
        pytest.param(
            lambda subject: subject.transition["baselineVariants"].clear(),
            "baseline variants must be a non-empty array",
            id="no-baseline-variant",
        ),
        pytest.param(
            lambda subject: subject.variant.update(bindingState="mixed"),
            "baseline binding state is unsupported",
            id="unknown-baseline-state",
        ),
        pytest.param(
            lambda subject: subject.variant.update(bindingSetSha256="A" * 64),
            "baseline digest must be lowercase SHA-256",
            id="digest-format",
        ),
        pytest.param(
            lambda subject: subject.variant.update(bindingState="unbound"),
            "unbound proof owner retirement cannot affect requirements",
            id="unbound-state-with-requirements",
        ),
        *(
            pytest.param(
                lambda subject, select=select: select(subject).update(comment="unreviewed"),
                "fields must equal",
                id=f"unknown-{name}-field",
            )
            for name, select in (
                ("manifest", lambda subject: subject.manifest),
                ("transition", lambda subject: subject.transition),
                ("disposition", lambda subject: subject.transition["disposition"]),
                ("variant", lambda subject: subject.variant),
            )
        ),
    ),
)
def test_retirement_rejects_each_inexact_manifest(
    change: Callable[[_RetirementRange], object], message: str
) -> None:
    subject = _admissible_range()
    change(subject)

    with pytest.raises(ValueError, match=message):
        subject.admit()


def test_head_profile_cannot_narrow_the_proof_owner_universe() -> None:
    def profile(*patterns: str) -> JsonObject:
        return {"proofs": {"proofLikePaths": list(patterns)}}

    assert proof_like_path_patterns_for_range(
        profile("docs/**", "scripts/**"), profile("backend/**", "docs/**")
    ) == ["backend/**", "docs/**", "scripts/**"]
    with pytest.raises(ValueError, match="head repo profile proof-like paths must be a non-empty"):
        proof_like_path_patterns_for_range(profile("docs/**"), {"proofs": {}})

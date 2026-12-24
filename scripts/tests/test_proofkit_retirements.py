from __future__ import annotations

import pytest
from scripts.proofkit_common import JsonObject
from scripts.proofkit_retirements import (
    admitted_proof_owner_retirements,
    applied_requirement_replacements,
    normalized_owner_rows,
    owner_binding_digest,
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
    rows = normalized_owner_rows(base, [path])
    return admitted_proof_owner_retirements(
        base_bindings=base,
        deleted_proof_like_paths=[path],
        head_bindings=head,
        head_path_exists=lambda candidate: candidate not in {path, *missing_at_head},
        manifest={
            "schemaVersion": 2,
            "requirementReplacements": [
                {"nextRequirementId": following, "previousRequirementId": previous}
                for previous, following in replacements
            ],
            "transitions": [
                {
                    "transitionId": "retirement",
                    "baselineVariants": [
                        {
                            "bindingState": "bound",
                            "bindingSetSha256": owner_binding_digest(rows),
                            "affectedRequirementIds": sorted(
                                {str(row["requirementId"]) for row in rows}
                            ),
                        }
                    ],
                    "paths": [path],
                    "disposition": {
                        "kind": "obsolete",
                        "authorityRefs": ["REQ-OWNER"],
                        "rationale": "The owner is obsolete.",
                    },
                }
            ],
        },
    )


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

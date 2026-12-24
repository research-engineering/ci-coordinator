from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest
from scripts.bounded_git import run_git
from scripts.python_coverage_policy import (
    changed_paths_for_coverage,
    evaluate_coverage_report,
    load_coverage_policy,
)


def test_owner_and_changed_critical_floors_are_independently_enforced(
    tmp_path: Path,
) -> None:
    policy_path, coverage_path = _fixture(tmp_path)

    owner_failure = evaluate_coverage_report(
        coverage_path,
        repo_root=tmp_path,
        changed_paths=(),
        policy_path=policy_path,
    )
    changed_failure = evaluate_coverage_report(
        coverage_path,
        repo_root=tmp_path,
        changed_paths=("backend/src/example/a.py",),
        policy_path=policy_path,
    )

    assert owner_failure["state"] == "failed"
    assert owner_failure["violations"] == [
        {
            "dimension": "branches",
            "minimumPercent": 80,
            "observedPercent": 75.0,
            "scope": "owner",
            "subject": "example",
        }
    ]
    assert changed_failure["state"] == "failed"
    violations = cast(list[dict[str, object]], changed_failure["violations"])
    assert {violation["scope"] for violation in violations} == {
        "changed-critical",
        "owner",
    }


@pytest.mark.parametrize(
    "covered,changed_paths,expected",
    [
        (8, (), []),
        (7, (), [("owner", 80, 75.0)]),
        (9, ("backend/src/example/a.py",), []),
        (8, ("backend/src/example/a.py",), [("changed-critical", 90, 80.0)]),
    ],
)
def test_statement_floors_are_enforced_without_a_branch_violation(
    tmp_path: Path,
    covered: int,
    changed_paths: tuple[str, ...],
    expected: list[tuple[str, int, float]],
) -> None:
    policy_path, coverage_path = _fixture(tmp_path)
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    coverage["files"] = {
        "src/example/a.py": {"summary": _summary(covered, 10, 10, 10)},
        "src/example/b.py": {"summary": _summary(8, 10, 10, 10)},
    }
    coverage_path.write_text(json.dumps(coverage), encoding="utf-8")

    report = evaluate_coverage_report(
        coverage_path,
        repo_root=tmp_path,
        changed_paths=changed_paths,
        policy_path=policy_path,
    )

    violations = cast(list[dict[str, object]], report["violations"])
    assert all(violation["dimension"] == "statements" for violation in violations)
    assert [
        (violation["scope"], violation["minimumPercent"], violation["observedPercent"])
        for violation in violations
    ] == expected
    assert report["state"] == ("failed" if expected else "passed")


@pytest.mark.parametrize("ci", [{"CI": "true"}, {"GITHUB_ACTIONS": "true"}])
@pytest.mark.parametrize("base_ref", ["", "  "])
def test_ci_without_a_base_selects_every_critical_file(
    tmp_path: Path, ci: dict[str, str], base_ref: str
) -> None:
    policy_path, coverage_path = _fixture(tmp_path)
    commits = [_commit(tmp_path, "base")]
    (tmp_path / "backend/src/example/a.py").write_text("VALUE = 2\n", encoding="utf-8")
    commits.append(_commit(tmp_path, "head"))

    unknown_base = changed_paths_for_coverage(tmp_path, {**ci, "PROOFKIT_BASE_REF": base_ref})
    known_base = changed_paths_for_coverage(
        tmp_path, {**ci, "PROOFKIT_BASE_REF": commits[0], "PROOFKIT_HEAD_REF": commits[1]}
    )

    assert unknown_base is None
    assert known_base == ("backend/src/example/a.py",)
    selected = [
        [
            row["path"]
            for row in cast(
                list[dict[str, object]],
                evaluate_coverage_report(
                    coverage_path,
                    repo_root=tmp_path,
                    changed_paths=changed_paths,
                    policy_path=policy_path,
                )["changedCritical"],
            )
        ]
        for changed_paths in (unknown_base, known_base)
    ]
    assert selected == [["src/example/a.py", "src/example/b.py"], ["src/example/a.py"]]


def test_full_scope_checks_every_critical_file(tmp_path: Path) -> None:
    policy_path, coverage_path = _fixture(tmp_path)

    report = evaluate_coverage_report(
        coverage_path,
        repo_root=tmp_path,
        changed_paths=None,
        policy_path=policy_path,
    )

    changed_critical = cast(list[dict[str, object]], report["changedCritical"])
    assert [row["path"] for row in changed_critical] == [
        "src/example/a.py",
        "src/example/b.py",
    ]


def test_policy_rejects_duplicate_ownership(tmp_path: Path) -> None:
    policy_path, _coverage_path = _fixture(tmp_path)
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    policy["ownerGroups"].append(
        {
            "branchPercent": 0,
            "ownerId": "second",
            "paths": ["src/example/a.py"],
            "statementPercent": 0,
        }
    )
    policy_path.write_text(json.dumps(policy), encoding="utf-8")

    with pytest.raises(ValueError, match="exactly one owner"):
        load_coverage_policy(tmp_path, policy_path=policy_path)


def test_report_rejects_missing_policy_path(tmp_path: Path) -> None:
    policy_path, coverage_path = _fixture(tmp_path)
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    del coverage["files"]["src/example/b.py"]
    coverage_path.write_text(json.dumps(coverage), encoding="utf-8")

    with pytest.raises(ValueError, match="omits policy paths"):
        evaluate_coverage_report(
            coverage_path,
            repo_root=tmp_path,
            changed_paths=(),
            policy_path=policy_path,
        )


def test_report_rejects_inconsistent_or_symlinked_evidence(tmp_path: Path) -> None:
    policy_path, coverage_path = _fixture(tmp_path)
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    coverage["files"]["src/example/a.py"]["summary"]["covered_lines"] = 11
    coverage_path.write_text(json.dumps(coverage), encoding="utf-8")

    with pytest.raises(ValueError, match="inconsistent"):
        evaluate_coverage_report(
            coverage_path,
            repo_root=tmp_path,
            changed_paths=(),
            policy_path=policy_path,
        )

    target = tmp_path / "coverage-target.json"
    coverage_path.replace(target)
    coverage_path.symlink_to(target)
    with pytest.raises(ValueError, match="invalid JSON document"):
        evaluate_coverage_report(
            coverage_path,
            repo_root=tmp_path,
            changed_paths=(),
            policy_path=policy_path,
        )


def test_report_admits_bounded_evidence_outside_repository(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    evidence = tmp_path / "evidence"
    policy_path, coverage_path = _fixture(repository)
    evidence.mkdir()
    external_coverage_path = evidence / "coverage.json"
    coverage_path.replace(external_coverage_path)

    report = evaluate_coverage_report(
        external_coverage_path,
        repo_root=repository,
        changed_paths=(),
        policy_path=policy_path,
    )

    assert report["policyId"] == "fixture"


def _commit(root: Path, message: str) -> str:
    run_git(root, ("init", "--quiet"))
    run_git(root, ("add", "--all"))
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
    run_git(root, (*identity, "commit", "--quiet", "--message", message))
    return run_git(root, ("rev-parse", "HEAD")).stdout.strip()


def _fixture(root: Path) -> tuple[Path, Path]:
    for relative_path in ("backend/src/example/a.py", "backend/src/example/b.py"):
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("VALUE = 1\n", encoding="utf-8")
    policy = {
        "changedCriticalMinimum": {"branchPercent": 90, "statementPercent": 90},
        "nonClaims": ["bounded fixture"],
        "ownerGroups": [
            {
                "branchPercent": 80,
                "ownerId": "example",
                "paths": ["src/example/a.py", "src/example/b.py"],
                "statementPercent": 80,
            }
        ],
        "policyId": "fixture",
        "schemaVersion": "ci-coordinator-python-coverage-policy/v1",
        "sourceRoot": "backend",
    }
    coverage = {
        "files": {
            "src/example/a.py": {"summary": _summary(9, 10, 8, 10)},
            "src/example/b.py": {"summary": _summary(9, 10, 7, 10)},
        },
        "totals": _summary(18, 20, 15, 20),
    }
    policy_path = root / "policy.json"
    coverage_path = root / "coverage.json"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    coverage_path.write_text(json.dumps(coverage), encoding="utf-8")
    return policy_path, coverage_path


def _summary(
    covered_statements: int,
    statement_count: int,
    covered_branches: int,
    branch_count: int,
) -> dict[str, int]:
    return {
        "covered_lines": covered_statements,
        "num_statements": statement_count,
        "covered_branches": covered_branches,
        "num_branches": branch_count,
    }

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path

import pytest
from scripts import proofkit_requirements
from scripts.bounded_git import BoundedGitCommandError, BoundedGitError
from scripts.proofkit_common import JsonObject
from scripts.proofkit_requirements import (
    REPO_ROOT,
    _parse_json_report,
    assert_binding_witness_paths_exist,
    assert_blocking_requirements_have_executable_tests,
    assert_required_binding_tuples,
    removed_required_binding_tuples,
    requirement_transition_base_ref,
    requirement_transition_report,
    validate_required_binding_tuples,
    validate_requirement_source_replacements,
)
from scripts.proofkit_route_sources import RouteAuthority


def _bindings() -> list[dict[str, object]]:
    return [
        {
            "requirementId": "REQ-1",
            "witnessPath": "owner.py",
            "commandIds": ["test", "typecheck"],
        },
        {
            "requirementId": "REQ-2",
            "witnessPath": "owner.py",
            "commandIds": ["test"],
        },
    ]


def _owners() -> list[dict[str, object]]:
    return [
        {
            "requirementId": "REQ-1",
            "witnessPath": "owner.py",
            "requiredCommandIds": ["test", "typecheck"],
        }
    ]


def test_required_binding_tuple_validator_accepts_exact_closure() -> None:
    assert validate_required_binding_tuples(_bindings(), _owners()) == 2


def test_required_binding_tuple_validator_rejects_missing_exact_tuple() -> None:
    bindings = deepcopy(_bindings())
    bindings[0]["commandIds"] = ["test"]

    with pytest.raises(ValueError, match=r"REQ-1 \| owner\.py \| typecheck"):
        validate_required_binding_tuples(bindings, _owners())


@pytest.mark.parametrize(
    "mutation, message",
    [
        (
            lambda owners: owners.append(deepcopy(owners[0])),
            "owners must be unique and sorted",
        ),
        (
            lambda owners: owners[0].update(requiredCommandIds=["typecheck", "test"]),
            "command ids must be unique and sorted",
        ),
        (lambda owners: owners[0].update(extra=True), "must contain exactly"),
    ],
)
def test_required_binding_tuple_validator_rejects_noncanonical_contract(
    mutation: object, message: str
) -> None:
    owners = _owners()
    assert callable(mutation)
    mutation(owners)

    with pytest.raises(ValueError, match=message):
        validate_required_binding_tuples(_bindings(), owners)


def _tuple_manifest(*owners: Mapping[str, object]) -> JsonObject:
    return {
        "schemaVersion": 1,
        "contractId": "ci-coordinator.required-binding-tuples",
        "owners": [dict(owner) for owner in owners],
    }


def _write_tuple_manifest(root: Path, manifest: JsonObject) -> None:
    path = root / "proofkit/required-binding-tuples.v1.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _without_owners(manifest: JsonObject) -> None:
    del manifest["owners"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param(lambda manifest: manifest.update(owners=[]), "must not be empty", id="empty"),
        pytest.param(_without_owners, "fields are not exact", id="missing"),
        pytest.param(
            lambda manifest: manifest.update(ownerz=manifest.pop("owners")),
            "fields are not exact",
            id="misspelt",
        ),
        pytest.param(
            lambda manifest: manifest.update(note="unowned"), "fields are not exact", id="unknown"
        ),
        pytest.param(
            lambda manifest: manifest.update(schemaVersion=True),
            "schemaVersion must be 1",
            id="schema-type",
        ),
        pytest.param(
            lambda manifest: manifest.update(contractId="other"),
            "contractId is invalid",
            id="contract",
        ),
    ],
)
def test_required_binding_tuple_manifest_must_be_exact_and_nonempty(
    tmp_path: Path, change: Callable[[JsonObject], object], message: str
) -> None:
    bindings = {"bindings": _bindings()}
    manifest = _tuple_manifest(*_owners())
    _write_tuple_manifest(tmp_path, manifest)
    assert assert_required_binding_tuples(tmp_path, bindings=bindings) == 2

    change(manifest)
    _write_tuple_manifest(tmp_path, manifest)
    with pytest.raises(ValueError, match=message):
        assert_required_binding_tuples(tmp_path, bindings=bindings)


def test_required_binding_tuple_leaves_the_manifest_only_with_its_route(tmp_path: Path) -> None:
    second = {"requirementId": "REQ-2", "witnessPath": "owner.py", "requiredCommandIds": ["test"]}
    _repository(tmp_path)
    _write_tuple_manifest(tmp_path, _tuple_manifest(*_owners(), second))
    _git(tmp_path, "add", "--all")
    _git(tmp_path, "commit", "--quiet", "--message", "base")

    def removed(base: str | None = "HEAD") -> tuple[tuple[str, str, str], ...]:
        return removed_required_binding_tuples(
            base, repo_root=tmp_path, bindings={"bindings": bindings}
        )

    bindings = _bindings()
    assert removed() == ()
    _write_tuple_manifest(tmp_path, _tuple_manifest(*_owners()))
    with pytest.raises(ValueError, match=r"routes remain:\nREQ-2 \| owner\.py \| test$"):
        removed()
    assert removed(None) == ()

    bindings = _bindings()[:1]
    assert removed() == (("REQ-2", "owner.py", "test"),)


def test_requirements_report_names_its_transition_base_or_its_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = _git(REPO_ROOT, "rev-parse", "HEAD")

    def passed(command: str, *_arguments: object, **_keywords: object) -> JsonObject:
        return {"command": command, "inputPath": "probe", "state": "passed", "summary": {}}

    monkeypatch.setattr(proofkit_requirements, "run_proofkit", passed)
    monkeypatch.setattr(proofkit_requirements, "run_proofkit_with_input", passed)
    for base in (head, None):
        monkeypatch.setattr(
            proofkit_requirements,
            "requirement_transition_base_ref",
            lambda _files, *, repo_root, env, selected=base: selected,
        )
        report = proofkit_requirements.requirements_report(env={}, proofkit_executable="unused")
        summary = report["summary"]
        assert isinstance(summary, dict)
        assert summary["transitionBaseCommit"] == base


def test_optional_git_fallback_does_not_hide_execution_bound_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def reject_command(_root: Path, _args: object) -> str:
        raise BoundedGitCommandError("unknown ref")

    monkeypatch.setattr(proofkit_requirements, "_git", reject_command)
    assert proofkit_requirements._try_git(tmp_path, ("rev-parse", "missing")) is None

    def reject_execution(_root: Path, _args: object) -> str:
        raise BoundedGitError("output exceeded bound")

    monkeypatch.setattr(proofkit_requirements, "_git", reject_execution)
    with pytest.raises(BoundedGitError, match="output exceeded bound"):
        proofkit_requirements._try_git(tmp_path, ("rev-parse", "missing"))


@pytest.mark.parametrize(
    ("command", "report_kind"),
    (
        ("requirement-bindings", "proofkit.requirement-proof-bindings"),
        ("requirement-source-admission", "proofkit.requirement-source-admission"),
        ("requirement-source-transition", "proofkit.requirement-source-transition"),
    ),
)
def test_requirement_commands_require_their_exact_v1_report_contract(
    command: str, report_kind: str
) -> None:
    report = {
        "diagnostics": [],
        "nonClaims": [],
        "reportId": "ci-coordinator.test",
        "reportKind": report_kind,
        "ruleResults": [],
        "schemaVersion": 1,
        "state": "passed",
        "summary": {},
    }

    assert _parse_json_report(command, "test-input", json.dumps(report)) == report

    for mutation, diagnostic in (
        ({"schemaVersion": 2}, "schemaVersion must be 1"),
        ({"reportKind": "proofkit.foreign"}, "reportKind is invalid"),
        ({"unexpected": True}, "report keys differ"),
    ):
        invalid = {**report, **mutation}
        with pytest.raises(ValueError, match=diagnostic):
            _parse_json_report(command, "test-input", json.dumps(invalid))


@pytest.mark.parametrize(
    "command",
    (
        "requirement-bindings",
        "requirement-source-admission",
        "requirement-source-transition",
    ),
)
def test_requirement_commands_reject_duplicate_report_state(command: str) -> None:
    source = (
        '{"diagnostics":[],"nonClaims":[],"reportId":"ci-coordinator.test",'
        f'"reportKind":"{proofkit_requirements._PROOFKIT_REPORT_KINDS[command]}",'
        '"ruleResults":[],"schemaVersion":1,"state":"failed","state":"passed",'
        '"summary":{}}'
    )

    with pytest.raises(ValueError, match="duplicate key"):
        _parse_json_report(command, "test-input", source)


def _requirement_bindings(*rows: tuple[str, str]) -> dict[str, object]:
    return {
        "requirements": [
            {"requirementId": "REQ-CI-CORE-001", "claimLevel": "blocking"},
            {"requirementId": "REQ-CI-CORE-002", "claimLevel": "deferred"},
        ],
        "bindings": [
            {
                "requirementId": "REQ-CI-CORE-001",
                "witnessKind": witness_kind,
                "witnessPath": witness_path,
            }
            for witness_kind, witness_path in rows
        ],
    }


@pytest.mark.parametrize(
    ("witness_kind", "witness_path"),
    (
        ("contract", "docs/architecture/owner.md"),
        ("contract", "scripts/tests/test_owner.py"),
        ("technical", "backend/src/ci_coordinator/owner.py"),
        ("falsification", "scripts/owner_check.py"),
        ("falsification", "backend/tests/unit/conftest.py"),
        ("falsification", "backend/tests/unit/owner_support.py"),
        ("falsification", "scripts/tests/test_owner.json"),
        ("falsification", "frontend/tests/ownerFixture.ts"),
    ),
)
def test_blocking_requirement_without_an_executable_test_is_rejected(
    witness_kind: str, witness_path: str
) -> None:
    bindings = _requirement_bindings(
        ("contract", "docs/architecture/other.md"), (witness_kind, witness_path)
    )

    with pytest.raises(ValueError, match=r"executable test: REQ-CI-CORE-001$"):
        assert_blocking_requirements_have_executable_tests(bindings)


@pytest.mark.parametrize(
    "witness_path",
    (
        "scripts/tests/test_owner.py",
        "scripts/conformance/owner_test.py",
        "frontend/tests/owner.test.ts",
        "frontend/tests/owner.test.tsx",
        "frontend/tests/browser/owner.spec.ts",
        "tooling/owner/main_test.go",
    ),
)
def test_blocking_requirement_with_one_executable_test_is_admitted(witness_path: str) -> None:
    assert_blocking_requirements_have_executable_tests(
        _requirement_bindings(
            ("contract", "docs/architecture/owner.md"), ("falsification", witness_path)
        )
    )


def test_requirements_report_rejects_a_document_only_blocking_requirement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    authority = RouteAuthority(
        binding_projection=_requirement_bindings(("contract", "docs/architecture/owner.md")),
        source_count=1,
    )
    monkeypatch.setattr(
        proofkit_requirements, "load_route_authority", lambda *, repo_root: authority
    )

    with pytest.raises(ValueError, match=r"executable test: REQ-CI-CORE-001$"):
        proofkit_requirements.requirements_report(
            repo_root=tmp_path, env={}, proofkit_executable="unused"
        )


_REMOVED_SOURCE = "docs/specs/previous/requirements.v1.json"
_NEXT_SOURCE = "docs/specs/next/requirements.v1.json"


def _git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(root), *arguments),
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    )
    return result.stdout.strip()


def _repository(root: Path) -> None:
    _git(root, "init", "--quiet")
    _git(root, "config", "user.name", "Requirement Probe")
    _git(root, "config", "user.email", "requirements@example.invalid")


def _commit_source(root: Path, path: str, requirement_id: str) -> str:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(_source(requirement_id)), encoding="utf-8")
    _git(root, "add", "--all")
    _git(root, "commit", "--quiet", "--message", requirement_id)
    return _git(root, "rev-parse", "HEAD")


def _source(requirement_id: str) -> JsonObject:
    return {"sourceId": "ci-coordinator.probe", "requirements": [{"requirementId": requirement_id}]}


def _replacement(previous: str, following: str) -> JsonObject:
    return {"nextRequirementId": following, "previousRequirementId": previous}


@pytest.fixture
def replaced_source(tmp_path: Path) -> tuple[Path, str, JsonObject]:
    """A repository whose complete requirement source moved to another path and identity."""
    _repository(tmp_path)
    base = _commit_source(tmp_path, _REMOVED_SOURCE, "REQ-PREVIOUS")
    (tmp_path / _REMOVED_SOURCE).unlink()
    _commit_source(tmp_path, _NEXT_SOURCE, "REQ-NEXT")
    manifest: JsonObject = {
        "schemaVersion": 2,
        "requirementReplacements": [_replacement("REQ-PREVIOUS", "REQ-NEXT")],
        "transitions": [
            {
                "transitionId": "source-replacement",
                "baselineVariants": [
                    {
                        "bindingState": "unbound",
                        "bindingSetSha256": "0" * 64,
                        "affectedRequirementIds": [],
                    }
                ],
                "paths": [_REMOVED_SOURCE],
                "disposition": {
                    "kind": "obsolete",
                    "authorityRefs": ["REQ-NEXT"],
                    "rationale": "The requirement moved to its successor.",
                },
            }
        ],
    }
    return tmp_path, base, manifest


def _validate_replacement(root: Path, base: str | None, manifest: JsonObject) -> int:
    path = root / "proofkit/proof-owner-retirements.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return validate_requirement_source_replacements(
        [_REMOVED_SOURCE], [_NEXT_SOURCE], base, repo_root=root
    )


def test_removed_requirement_source_is_admitted_with_its_retirement_and_replacement(
    replaced_source: tuple[Path, str, JsonObject],
) -> None:
    assert _validate_replacement(*replaced_source) == 1


@pytest.mark.parametrize(
    ("change", "message"),
    (
        pytest.param(
            lambda manifest: manifest["transitions"][0].update(paths=["docs/specs/other.json"]),
            rf"lacks proof-owner retirement: {_REMOVED_SOURCE}$",
            id="undeclared-removal",
        ),
        pytest.param(
            lambda manifest: manifest["requirementReplacements"].clear(),
            r"lacks live requirement replacements: REQ-PREVIOUS$",
            id="no-replacement",
        ),
        pytest.param(
            lambda manifest: manifest.update(
                requirementReplacements=[_replacement("REQ-PREVIOUS", "REQ-ABSENT")]
            ),
            r"lacks live requirement replacements: REQ-PREVIOUS$",
            id="replacement-is-not-live",
        ),
        pytest.param(
            lambda manifest: manifest["requirementReplacements"].append(
                _replacement("REQ-UNRELATED", "REQ-OTHER")
            ),
            r"does not belong to a removed source: REQ-UNRELATED$",
            id="unrelated-replacement",
        ),
    ),
)
def test_removed_requirement_source_without_a_live_successor_is_rejected(
    replaced_source: tuple[Path, str, JsonObject],
    change: Callable[[JsonObject], object],
    message: str,
) -> None:
    root, base, manifest = replaced_source
    change(manifest)

    with pytest.raises(ValueError, match=message):
        _validate_replacement(root, base, manifest)


def test_removed_requirement_source_needs_a_base_revision(
    replaced_source: tuple[Path, str, JsonObject],
) -> None:
    root, _base, manifest = replaced_source

    with pytest.raises(ValueError, match="requires an explicit base revision"):
        _validate_replacement(root, None, manifest)


def test_transition_base_prefers_dirty_sources_then_the_configured_range(tmp_path: Path) -> None:
    _repository(tmp_path)
    first, second, third = (
        _commit_source(tmp_path, _NEXT_SOURCE, identifier)
        for identifier in ("REQ-FIRST", "REQ-SECOND", "REQ-THIRD")
    )

    def base(configured: str | None = None) -> str | None:
        environment = {} if configured is None else {"PROOFKIT_BASE_REF": configured}
        return requirement_transition_base_ref([_NEXT_SOURCE], repo_root=tmp_path, env=environment)

    assert base(first) == first
    assert base() == second
    _git(tmp_path, "update-ref", "refs/remotes/origin/master", first)
    assert base() == first
    (tmp_path / _NEXT_SOURCE).write_text("{}", encoding="utf-8")
    assert base(first) == third
    _git(tmp_path, "add", "--all")
    assert base(first) == third


def test_only_a_changed_requirement_source_is_submitted_as_a_transition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _repository(tmp_path)
    previous = _commit_source(tmp_path, _NEXT_SOURCE, "REQ-PREVIOUS")
    current = _commit_source(tmp_path, _NEXT_SOURCE, "REQ-NEXT")
    submitted: list[tuple[str, object, object]] = []

    def submit(
        command: str, value: Mapping[str, object], *, repo_root: Path, executable: str
    ) -> JsonObject:
        assert (repo_root, executable) == (tmp_path, "proofkit")
        submitted.append((command, value["previous"], value["next"]))
        return {"command": command}

    monkeypatch.setattr(proofkit_requirements, "run_proofkit_with_input", submit)

    def report(base: str | None, previous_files: tuple[str, ...]) -> list[JsonObject]:
        return requirement_transition_report(
            _NEXT_SOURCE, base, previous_files, repo_root=tmp_path, executable="proofkit"
        )

    assert report(previous, (_NEXT_SOURCE,)) == [{"command": "requirement-source-transition"}]
    assert submitted == [
        ("requirement-source-transition", _source("REQ-PREVIOUS"), _source("REQ-NEXT"))
    ]
    assert report(current, (_NEXT_SOURCE,)) == []
    assert report(previous, ()) == []
    assert report(None, (_NEXT_SOURCE,)) == []
    assert len(submitted) == 1


def test_binding_witness_must_be_a_file_inside_the_repository(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/owner.py").touch()
    (tmp_path / "outside.py").touch()
    (root / "scripts/link.py").symlink_to(tmp_path / "outside.py")

    def admit(path: str) -> None:
        assert_binding_witness_paths_exist([{"witnessPath": path}], repo_root=root)

    admit("scripts/owner.py")
    for path, message in (
        ("scripts/absent.py", r"does not exist: scripts/absent\.py$"),
        ("../outside.py", r"does not exist: \.\./outside\.py$"),
        ("scripts", r"is not a repository-owned file: scripts$"),
        ("scripts/link.py", r"is not a repository-owned file: scripts/link\.py$"),
        (str(root / "scripts/owner.py"), "must be a repository-relative file"),
    ):
        with pytest.raises(ValueError, match=message):
            admit(path)

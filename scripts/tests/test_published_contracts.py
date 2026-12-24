from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from scripts import proofkit_requirements
from scripts.bounded_git import run_git
from scripts.published_contracts import LEDGER_PATH, validate_published_contracts

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
POLICY_SCHEMA = "docs/specs/ci-coordinator-core/repository-policy.schema.v1.json"
PACKAGED_POLICY_SCHEMA = (
    "backend/src/ci_coordinator/config_control/resources/repository-policy.schema.v1.json"
)


def test_published_contracts_match_their_release() -> None:
    assert validate_published_contracts(REPOSITORY_ROOT, None) == 15


@pytest.mark.parametrize("maximum", [31, 33])
def test_policy_schema_bound_cannot_change_in_place(tmp_path: Path, maximum: int) -> None:
    root = _repository(tmp_path)
    schema = (root / POLICY_SCHEMA).read_text(encoding="utf-8")
    assert schema.count('"maxItems": 32') >= 1

    changed = schema.replace('"maxItems": 32', f'"maxItems": {maximum}', 1)
    (root / POLICY_SCHEMA).write_text(changed, encoding="utf-8")
    (root / PACKAGED_POLICY_SCHEMA).write_text(changed, encoding="utf-8")

    with pytest.raises(ValueError, match=r"changed in place.*repository-policy\.schema\.v1\.json"):
        validate_published_contracts(root, None)


def test_new_schema_version_is_admitted_beside_the_published_one(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    base = _commit(root)
    next_version = POLICY_SCHEMA.replace(".v1.json", ".v2.json")
    (root / next_version).write_text('{"$id": "repository-policy.schema.v2.json"}\n')

    assert validate_published_contracts(root, base) == 15


def test_ledger_entry_cannot_follow_a_changed_contract(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    base = _commit(root)
    contract = root / POLICY_SCHEMA
    contract.write_bytes(contract.read_bytes() + b"\n")
    digest = hashlib.sha256(contract.read_bytes()).hexdigest()
    _edit_entry(root, POLICY_SCHEMA, digest)

    assert validate_published_contracts(root, None) == 15
    with pytest.raises(ValueError, match="cannot be changed or removed"):
        validate_published_contracts(root, base)


def test_ledger_entry_cannot_be_removed(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    base = _commit(root)
    _edit_entry(root, POLICY_SCHEMA, None)

    with pytest.raises(ValueError, match="cannot be changed or removed"):
        validate_published_contracts(root, base)


def test_added_entry_must_match_the_bytes_of_its_release(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    release = _commit(root)
    added = root / "docs/specs/added.schema.v1.json"
    added.write_text("{}\n")
    ledger = json.loads((root / LEDGER_PATH).read_text())
    entry = {
        "path": "docs/specs/added.schema.v1.json",
        "sha256": hashlib.sha256(added.read_bytes()).hexdigest(),
    }
    ledger["releases"].append({"sourceCommit": release, "contracts": [entry]})
    (root / LEDGER_PATH).write_text(json.dumps(ledger))

    with pytest.raises(ValueError, match="does not match its release"):
        validate_published_contracts(root, release)

    ledger["releases"][-1]["sourceCommit"] = published = _commit(root)
    (root / LEDGER_PATH).write_text(json.dumps(ledger))
    assert published != release
    assert validate_published_contracts(root, release) == 16


def test_requirement_admission_applies_the_ledger_to_the_transition_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Reached(Exception):
        pass

    observed: list[tuple[Path, str | None]] = []

    def record(repo_root: Path, base_ref: str | None) -> int:
        observed.append((repo_root, base_ref))
        raise Reached

    monkeypatch.setattr(proofkit_requirements, "resolve_proofkit_executable", lambda _: "proofkit")
    monkeypatch.setattr(
        proofkit_requirements, "requirement_transition_base_ref", lambda *_, **__: "base"
    )
    monkeypatch.setattr(proofkit_requirements, "validate_published_contracts", record)

    with pytest.raises(Reached):
        proofkit_requirements.requirements_report(repo_root=REPOSITORY_ROOT)
    assert observed == [(REPOSITORY_ROOT, "base")]


def _repository(root: Path) -> Path:
    ledger = json.loads((REPOSITORY_ROOT / LEDGER_PATH).read_text(encoding="utf-8"))
    paths = [entry["path"] for release in ledger["releases"] for entry in release["contracts"]]
    for path in (LEDGER_PATH, PACKAGED_POLICY_SCHEMA, *paths):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPOSITORY_ROOT / path, root / path)
    run_git(root, ("init", "--quiet"))
    return root


def _commit(root: Path) -> str:
    run_git(root, ("add", "--all"))
    run_git(
        root,
        (
            *("-c", "user.name=test", "-c", "user.email=test@example.invalid"),
            *("commit", "--quiet", "--message", "snapshot"),
        ),
    )
    return run_git(root, ("rev-parse", "HEAD")).stdout.strip()


def _edit_entry(root: Path, path: str, digest: str | None) -> None:
    ledger = json.loads((root / LEDGER_PATH).read_text(encoding="utf-8"))
    (release,) = ledger["releases"]
    if digest is None:
        release["contracts"] = [row for row in release["contracts"] if row["path"] != path]
    else:
        next(row for row in release["contracts"] if row["path"] == path)["sha256"] = digest
    (root / LEDGER_PATH).write_text(json.dumps(ledger), encoding="utf-8")

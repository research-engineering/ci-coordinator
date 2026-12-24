"""Published contract files keep the exact bytes of the release that published them."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from scripts.bounded_git import git_stdout_bytes, run_git
from scripts.proofkit_common import parse_json_object, safe_repo_path
from scripts.repository_source_admission import read_bounded_repository_bytes

LEDGER_PATH: Final = "docs/specs/ci-coordinator-core/published-contracts.v1.json"
_MAX_CONTRACT_BYTES: Final = 1024 * 1024


class _ClosedModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Contract(_ClosedModel):
    path: Annotated[str, Field(min_length=1, max_length=300)]
    sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class _Release(_ClosedModel):
    source_commit: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$", alias="sourceCommit")]
    contracts: Annotated[list[_Contract], Field(min_length=1)]


class _Ledger(_ClosedModel):
    schema_version: Annotated[int, Field(ge=1, le=1, alias="schemaVersion")]
    ledger_id: Annotated[Literal["ci-coordinator.published-contracts/v1"], Field(alias="ledgerId")]
    releases: Annotated[list[_Release], Field(min_length=1)]
    non_claims: Annotated[list[str], Field(min_length=1, alias="nonClaims")]


@dataclass(frozen=True, slots=True)
class _Publication:
    source_commit: str
    sha256: str


def validate_published_contracts(repo_root: Path, base_ref: str | None) -> int:
    """Reject changed contract bytes and, relative to a base commit, changed ledger entries."""
    ledger = _publications(_read(repo_root, LEDGER_PATH), LEDGER_PATH)
    changed = [
        path
        for path, publication in ledger.items()
        if _sha256(_read(repo_root, path)) != publication.sha256
    ]
    if changed:
        raise ValueError(
            "published contract changed in place; publish a new schema version instead: "
            + ", ".join(changed)
        )
    if base_ref is None:
        return len(ledger)
    previous_source = _read_at(repo_root, base_ref, LEDGER_PATH)
    previous = {} if previous_source is None else _publications(previous_source, LEDGER_PATH)
    rewritten = [path for path, entry in previous.items() if ledger.get(path) != entry]
    if rewritten:
        raise ValueError(
            "published contract ledger entries cannot be changed or removed: "
            + ", ".join(rewritten)
        )
    for path, publication in ledger.items():
        if path in previous:
            continue
        source = _read_at(repo_root, publication.source_commit, path)
        if source is None or _sha256(source) != publication.sha256:
            raise ValueError(f"published contract entry does not match its release: {path}")
    return len(ledger)


def _publications(source: bytes, label: str) -> dict[str, _Publication]:
    value = parse_json_object(source.decode("utf-8", errors="strict"), label)
    try:
        ledger = _Ledger.model_validate(value)
    except ValidationError as error:
        raise ValueError(f"published contract ledger is invalid: {error}") from error
    publications: dict[str, _Publication] = {}
    for release in ledger.releases:
        for contract in release.contracts:
            path = safe_repo_path(contract.path)
            if path in publications:
                raise ValueError(f"published contract is listed twice: {path}")
            publications[path] = _Publication(release.source_commit, contract.sha256)
    return publications


def _read(repo_root: Path, path: str) -> bytes:
    return read_bounded_repository_bytes(
        repo_root, PurePosixPath(path), maximum_bytes=_MAX_CONTRACT_BYTES
    )


def _read_at(repo_root: Path, commit: str, path: str) -> bytes | None:
    listed = run_git(repo_root, ("ls-tree", "--name-only", commit, "--", path)).stdout
    if not listed:
        return None
    result = run_git(
        repo_root, ("cat-file", "blob", f"{commit}:{path}"), decode_errors="surrogateescape"
    )
    return git_stdout_bytes(result)


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()

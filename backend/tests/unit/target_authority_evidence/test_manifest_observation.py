from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from target_authority_producers.factories import (
    REQUESTER_DOCUMENT,
    WORKFLOW_PATH,
    ObservationEdit,
)

from ci_coordinator.target_authority_evidence import (
    TargetAuthorityEvidenceError,
    decode_target_authority_evidence,
    encode_target_authority_evidence,
)
from ci_coordinator.target_authority_producers import ObservedCandidate
from ci_coordinator.target_authority_relation import AuthorityField

from .factories import EvidenceFixture, evidence_fixture

SECOND = ".github/workflows/reusable.yaml"
README = ".github/workflows/README.md"
NESTED = ".github/workflows/shared/setup.yml"
ABSENT = ".github/workflows/absent.yml"
PROVIDER_REPOSITORY = "provider_repository:example-org/consumer"


def test_observation_that_covers_every_manifest_file_is_admitted() -> None:
    fixture = _evidence(lambda candidates: candidates)

    assert {
        candidate.candidate_id
        for candidate in fixture.values.observation_candidates.candidates
        if candidate.kind in {"workflow_blob", "workflow", "job", "provider_repository"}
    } == {
        *(f"workflow_blob:{path}" for path in (WORKFLOW_PATH, SECOND, README, NESTED)),
        *(f"workflow:{path}" for path in (WORKFLOW_PATH, SECOND)),
        *(
            f"job:{WORKFLOW_PATH}#{job}"
            for job in ("ci-invocation", "gate", "plan", "plan-request", "test")
        ),
        f"job:{SECOND}#request",
        PROVIDER_REPOSITORY,
    }
    assert (
        decode_target_authority_evidence(encode_target_authority_evidence(fixture.admitted))
        == fixture.admitted
    )


@pytest.mark.parametrize(
    "omitted",
    [
        lambda item: item.projected_family in {"workflow", "job"} and SECOND in item.candidate_id,
        lambda item: item.candidate_id == f"workflow:{SECOND}",
        lambda item: item.candidate_id == f"workflow_blob:{SECOND}",
        lambda item: item.candidate_id == f"workflow_blob:{README}",
        lambda item: item.candidate_id == f"workflow_blob:{NESTED}",
        lambda item: item.candidate_id.startswith(f"job:{SECOND}#"),
        lambda item: item.kind == "job",
        lambda item: item.kind == "provider_repository",
    ],
    ids=[
        "workflow-file",
        "workflow",
        "workflow-blob",
        "other-blob",
        "nested-blob",
        "jobs-of-one-workflow",
        "all-jobs",
        "provider-repository",
    ],
)
def test_agreed_omission_from_the_retained_manifest_is_rejected(
    omitted: Callable[[ObservedCandidate], bool],
) -> None:
    _assert_rejected(lambda items: tuple(item for item in items if not omitted(item)))


@pytest.mark.parametrize(
    ("source_id", "added_id"),
    [
        (f"workflow_blob:{README}", f"workflow_blob:{ABSENT}"),
        (f"workflow:{SECOND}", f"workflow:{ABSENT}"),
        (f"workflow:{SECOND}", f"workflow:{README}"),
        (f"workflow:{SECOND}", f"workflow:{NESTED}"),
        (f"job:{SECOND}#request", f"job:{ABSENT}#request"),
        (f"job:{SECOND}#request", f"job:{NESTED}#request"),
        (f"job:{SECOND}#request", f"job:{SECOND}#"),
        (f"job:{SECOND}#request", f"workflow:{SECOND}#request"),
        (PROVIDER_REPOSITORY, "provider_repository:example-org/other"),
    ],
)
def test_observed_source_outside_the_retained_manifest_is_rejected(
    source_id: str, added_id: str
) -> None:
    def edit(items: tuple[ObservedCandidate, ...]) -> tuple[ObservedCandidate, ...]:
        source = next(item for item in items if item.candidate_id == source_id)
        return (*items, replace(source, candidate_id=added_id))

    _assert_rejected(edit)


@pytest.mark.parametrize(
    ("candidate_id", "field", "change"),
    [
        (f"workflow_blob:{SECOND}", "contentIdentity", {"objectId": "f" * 40}),
        (f"workflow_blob:{README}", "contentIdentity", {"objectId": "f" * 40}),
        (f"workflow:{SECOND}", "contentIdentity", {"objectId": "f" * 40}),
        (f"job:{WORKFLOW_PATH}#test", "workflowIdentity", {"objectId": "f" * 40}),
        (f"workflow:{SECOND}", "contentIdentity", {"gitObjectFormat": "sha256"}),
        (f"workflow:{SECOND}", "contentIdentity", {"sha256": "f" * 64}),
        (f"workflow:{SECOND}", "contentIdentity", {"size": 1}),
        (PROVIDER_REPOSITORY, "repositoryIdentity", {"installationId": 999}),
        (PROVIDER_REPOSITORY, "repositoryIdentity", {"repositoryId": 999}),
        (PROVIDER_REPOSITORY, "repositoryIdentity", {"owner": "another"}),
        (PROVIDER_REPOSITORY, "repositoryIdentity", {"name": "other"}),
        (PROVIDER_REPOSITORY, "repositoryIdentity", {"fullName": "another/other"}),
        (PROVIDER_REPOSITORY, "repositoryIdentity", {"defaultBranch": "another"}),
    ],
    ids=[
        "blob",
        "other-blob",
        "workflow",
        "job",
        "object-format",
        "sha256",
        "size",
        "repository-installation",
        "repository-id",
        "repository-owner",
        "repository-name",
        "repository-full-name",
        "repository-unknown-member",
    ],
)
def test_observed_identity_must_equal_the_retained_manifest(
    candidate_id: str, field: str, change: dict[str, Any]
) -> None:
    _assert_rejected(_field_edit(candidate_id, field, lambda item: _changed(item, change)))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("defaultBranch", "another"),
        ("repositoryIdentity", "example-org/consumer"),
        ("repositoryIdentity", {"ownerId": 101}),
    ],
)
def test_observed_repository_must_state_the_manifest_repository(field: str, value: object) -> None:
    replacement = AuthorityField.present(value)

    _assert_rejected(_field_edit(PROVIDER_REPOSITORY, field, lambda _: replacement))


def test_repository_owner_id_is_outside_the_retained_manifest() -> None:
    fixture = _evidence(
        _field_edit(
            PROVIDER_REPOSITORY,
            "repositoryIdentity",
            lambda item: _changed(item, {"ownerId": 999}),
        )
    )

    assert "ownerId" not in fixture.values.workflow_manifest.repository.to_mapping()


def _field_edit(
    candidate_id: str, field: str, change: Callable[[AuthorityField], AuthorityField]
) -> ObservationEdit:
    def edited(item: ObservedCandidate) -> ObservedCandidate:
        if item.candidate_id != candidate_id:
            return item
        return replace(
            item,
            fields=tuple(
                replace(entry, field=change(entry.field)) if entry.name == field else entry
                for entry in item.fields
            ),
        )

    return lambda items: tuple(edited(item) for item in items)


def _changed(field: AuthorityField, change: dict[str, Any]) -> AuthorityField:
    assert field.canonical_value is not None
    value = json.loads(field.canonical_value)
    assert value != {**value, **change}
    return AuthorityField.present({**value, **change})


def _assert_rejected(edit: ObservationEdit) -> None:
    with pytest.raises(TargetAuthorityEvidenceError) as raised:
        _evidence(edit)

    assert raised.value.code == "manifest_observation_mismatch"


def _evidence(edit: ObservationEdit) -> EvidenceFixture:
    return evidence_fixture(
        extra_workflows=((SECOND, REQUESTER_DOCUMENT),),
        other_files=((README, b"# Workflows\n"), (NESTED, b"jobs: {}\n")),
        edit_observation=edit,
    )

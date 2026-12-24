from __future__ import annotations

import json
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import fields, replace
from typing import Any

import pytest

from ci_coordinator.config_control import (
    PolicyAdmissionResult,
    RepositoryScope,
    ValidatedEpochDraft,
    admit_policy_document,
    epoch_integrity,
)
from ci_coordinator.config_control.epoch_integrity import (
    EpochDraftIntegrityError,
    assert_admitted_epoch_draft,
    record_admitted_epoch_draft,
)
from ci_coordinator.config_epochs import (
    ActiveConfigEpoch,
    ConfigEpochActivationCommand,
    ConfigEpochActivationRecord,
    ConfigEpochReplayCommand,
    prepare_config_epoch_activation,
)


def test_epoch_registration_rejects_a_shape_valid_forged_draft() -> None:
    draft = _admitted_draft()

    assert assert_admitted_epoch_draft(draft) is draft
    with pytest.raises(EpochDraftIntegrityError, match="does not match"):
        assert_admitted_epoch_draft(replace(draft, epoch_id="0" * 64))


def test_equal_drafts_repeat_admission_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    draft = _admitted_draft()
    admissions = _observe_admissions(monkeypatch)

    for _ in range(10):
        loaded = replace(draft)
        assert assert_admitted_epoch_draft(loaded) is loaded

    assert admissions == [draft.source_bytes]


def test_recorded_admission_is_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    draft = _admitted_draft()
    admissions = _observe_admissions(monkeypatch)

    record_admitted_epoch_draft(draft)

    assert assert_admitted_epoch_draft(replace(draft)) == draft
    assert admissions == []


@pytest.mark.parametrize("name", [field.name for field in fields(ValidatedEpochDraft)])
def test_proved_draft_does_not_admit_a_draft_with_any_changed_field(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    draft = _admitted_draft()
    _observe_admissions(monkeypatch)
    record_admitted_epoch_draft(draft)
    value = getattr(draft, name)
    changed: Any
    if name == "source_format":
        changed = "yaml-1.2"
    elif name == "scope":
        changed = RepositoryScope(value.installation_id, value.repository_id + 1)
    elif type(value) is bytes:
        changed = value + b" "
    elif name in {"source_hash", "document_hash", "epoch_hash", "epoch_id"}:
        changed = "0" * 64
    else:
        changed = value + "-changed"

    with pytest.raises(EpochDraftIntegrityError, match="does not match"):
        assert_admitted_epoch_draft(replace(draft, **{name: changed}))
    assert assert_admitted_epoch_draft(replace(draft)) == draft


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"document_profile_id": "superseded/v0"}, id="reproduced-differently"),
        pytest.param({"source_bytes": b"{}"}, id="source-rejected"),
    ],
)
def test_rejected_draft_stays_rejected_without_repeated_admission(
    monkeypatch: pytest.MonkeyPatch,
    changed: dict[str, Any],
) -> None:
    draft = _admitted_draft()
    rejected = replace(draft, **changed)
    admissions = _observe_admissions(monkeypatch)

    for _ in range(10):
        with pytest.raises(EpochDraftIntegrityError, match="does not match"):
            assert_admitted_epoch_draft(replace(rejected))

    assert admissions == [rejected.source_bytes]
    assert assert_admitted_epoch_draft(draft) is draft
    with pytest.raises(EpochDraftIntegrityError, match="does not match"):
        assert_admitted_epoch_draft(rejected)
    assert admissions == [rejected.source_bytes, draft.source_bytes]


def test_failed_admission_is_not_retained_as_a_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    draft = _admitted_draft()
    admissions = _observe_admissions(monkeypatch)

    def exhausted(source: bytes, source_format: str) -> PolicyAdmissionResult:
        raise MemoryError

    with monkeypatch.context() as interrupted:
        interrupted.setattr(epoch_integrity, "admit_policy_document", exhausted)
        with pytest.raises(MemoryError):
            assert_admitted_epoch_draft(draft)

    assert assert_admitted_epoch_draft(draft) is draft
    assert admissions == [draft.source_bytes]


@pytest.mark.parametrize("admitted", [True, False])
def test_decision_retention_is_bounded_and_evicts_the_least_recently_used(
    monkeypatch: pytest.MonkeyPatch,
    admitted: bool,
) -> None:
    first, second, third = (_admitted_draft(name) for name in ("first", "second", "third"))
    if not admitted:
        first, second, third = (
            replace(draft, epoch_id="0" * 64) for draft in (first, second, third)
        )
    admissions = _observe_admissions(monkeypatch)
    monkeypatch.setattr(epoch_integrity, "MAX_DECIDED_EPOCH_DRAFTS", 2)

    for draft in (first, second, first, third, first, second):
        with nullcontext() if admitted else pytest.raises(EpochDraftIntegrityError):
            assert_admitted_epoch_draft(draft)

    assert admissions == [
        first.source_bytes,
        second.source_bytes,
        third.source_bytes,
        second.source_bytes,
    ]


def _observe_admissions(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    admissions: list[bytes] = []

    def admit(source: bytes, source_format: str) -> PolicyAdmissionResult:
        admissions.append(source)
        return admit_policy_document(source, source_format)

    monkeypatch.setattr(epoch_integrity, "_admission_by_draft", OrderedDict())
    monkeypatch.setattr(epoch_integrity, "admit_policy_document", admit)
    return admissions


def test_prepared_activation_binds_exact_command_facts_and_is_single_use() -> None:
    scope = RepositoryScope(installation_id=1, repository_id=2)
    command = ConfigEpochActivationCommand(
        scope=scope,
        target_epoch_id="a" * 64,
        expected_revision=None,
        operation_id="operation-1",
        actor="operator:123",
        occurred_at="2026-07-14T12:00:00.000Z",
        proposal_manifest_id="proposal:" + "b" * 32,
        authority_evidence_hash="c" * 64,
        authority_observed_at="2026-07-14T11:59:59.000Z",
    )

    prepared = prepare_config_epoch_activation(command)
    event = prepared._take_audit_event()

    assert prepared.command == command
    assert event.idempotency_key == "config-epoch-activation:1:2:operation-1"
    assert event.event_type == "config-epoch-activation/v1"
    assert event.subject_id == "config-epoch:1:2"
    assert json.loads(event.payload_canonical_bytes) == {
        "authorityEvidenceHash": "c" * 64,
        "authorityObservedAt": "2026-07-14T11:59:59.000Z",
        "expectedRevision": None,
        "operationId": "operation-1",
        "proposalManifestId": "proposal:" + "b" * 32,
        "schemaVersion": "config-epoch-activation-audit/v1",
        "targetEpochId": "a" * 64,
    }
    assert ConfigEpochReplayCommand.from_activation(command) == ConfigEpochReplayCommand(
        scope=scope,
        target_epoch_id="a" * 64,
        expected_revision=None,
        operation_id="operation-1",
        actor="operator:123",
        proposal_manifest_id="proposal:" + "b" * 32,
    )
    with pytest.raises(RuntimeError, match="already been consumed"):
        prepared._take_audit_event()


def test_activation_record_rejects_a_non_successor_or_cross_scope_history() -> None:
    scope = RepositoryScope(installation_id=1, repository_id=2)
    first = ActiveConfigEpoch(scope=scope, epoch_id="a" * 64, revision=1)

    with pytest.raises(ValueError, match="successor activation revisions"):
        ConfigEpochActivationRecord(
            scope=scope,
            operation_id="operation-2",
            expected_revision=1,
            previous=first,
            active=ActiveConfigEpoch(scope=scope, epoch_id="b" * 64, revision=3),
            audit_event_id="audit_" + "c" * 32,
            audit_input_hash="d" * 64,
        )


def test_explicit_receipt_payload_keeps_pair_family_and_legacy_bytes() -> None:
    legacy = ConfigEpochActivationCommand(
        scope=RepositoryScope(1, 2),
        target_epoch_id="a" * 64,
        expected_revision=None,
        operation_id="activate-1",
        actor="operator:123",
        occurred_at="2026-07-14T12:00:00.000Z",
        proposal_manifest_id="proposal:" + "b" * 32,
        authority_evidence_hash="c" * 64,
        authority_observed_at="2026-07-14T11:59:59.000Z",
    )
    old = prepare_config_epoch_activation(legacy)._take_audit_event()
    expected = (
        b'{"authorityEvidenceHash":"'
        + b"c" * 64
        + b'","authorityObservedAt":"2026-07-14T11:59:59.000Z",'
        b'"expectedRevision":null,"operationId":"activate-1",'
        b'"proposalManifestId":"proposal:'
        + b"b"
        * 32
        + b'","schemaVersion":"config-epoch-activation-audit/v1",'
        b'"targetEpochId":"' + b"a" * 64 + b'"}'
    )
    assert old.payload_canonical_bytes == expected
    current = replace(legacy, activation_version=2, review_operation_id="review-2")
    new = prepare_config_epoch_activation(current)._take_audit_event()
    assert new.event_type == old.event_type == "config-epoch-activation/v1"
    assert new.idempotency_key == old.idempotency_key
    assert new.payload_canonical_bytes == expected.replace(
        b'"schemaVersion":"config-epoch-activation-audit/v1"',
        b'"reviewOperationId":"review-2","schemaVersion":"config-epoch-activation-audit/v2"',
    )
    assert new.input_hash != old.input_hash
    other = prepare_config_epoch_activation(
        replace(current, review_operation_id="review-3")
    )._take_audit_event()
    assert other.input_hash != new.input_hash
    replay = ConfigEpochReplayCommand.from_activation(current)
    assert replay.activation_version == 2
    assert replay.review_operation_id == "review-2"


@pytest.mark.parametrize(
    ("version", "selector"),
    [(1, "review-1"), (2, None), (2, ""), (2, "x\0y"), (2, "x" * 257), (3, None), (True, None)],
)
def test_activation_replay_rejects_hybrid_or_malformed_selector(
    version: object, selector: str | None
) -> None:
    from typing import Any, cast

    with pytest.raises((TypeError, ValueError)):
        ConfigEpochReplayCommand(
            scope=RepositoryScope(1, 2),
            target_epoch_id="a" * 64,
            expected_revision=None,
            operation_id="activate-1",
            actor="operator:123",
            proposal_manifest_id="proposal:" + "b" * 32,
            activation_version=cast(Any, version),
            review_operation_id=selector,
        )


def _admitted_draft(name: str = "repo") -> ValidatedEpochDraft:
    source = (
        b'{"schemaVersion":"ci-repository-policy/v1","repository":'
        b'{"installationId":1,"repositoryId":2,"owner":"acme","name":"repo",'
        b'"defaultBranch":"main","dynamicCi":null,"rules":[{"name":"main",'
        b'"on":{"event":"push","branches":["main"]},"mode":"observe",'
        b'"timing":{"expectedSignalTimeoutSeconds":3600,'
        b'"absenceVerificationWindowSeconds":300,"absencePollLookbackSeconds":3600,'
        b'"lateFindingWindowSeconds":86400,"mutableDecisionWindowSeconds":300},'
        b'"expectedSignals":[{"kind":"workflow","name":"CI",'
        b'"workflowFile":"ci.yml","source":"native",'
        b'"requiredConclusion":"success","required":true}],'
        b'"omittedSignals":[]}]}}'
    ).replace(b'"name":"repo"', f'"name":"{name}"'.encode())
    result = admit_policy_document(source, "json")
    assert type(result) is ValidatedEpochDraft
    return result

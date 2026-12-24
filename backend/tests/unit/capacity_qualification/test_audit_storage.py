from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from audit_replay.test_checkpoint import (
    ARTIFACT_DIGEST,
    DATABASE_DIGEST,
    make_authenticated_checkpoint,
)

from capacity_qualification._support import (
    CAPACITY_KEY_ID,
    CAPACITY_PUBLIC_KEY_PEM,
    NOW,
    capacity_expectation,
    make_capacity_identity,
    make_capacity_receipt,
    sign_capacity_receipt,
)
from ci_coordinator.audit_replay import (
    AuditEventRecord,
    AuthenticatedAuditCheckpoint,
    ValidAuditSuccessor,
    verify_audit_successor_chain,
)
from ci_coordinator.capacity_qualification import (
    AuditRestoreEvidence,
    AuditRetentionPrerequisiteRejected,
    AuditStorageCopy,
    AuditStorageCopyKind,
    AuditStorageInventory,
    CapacityQualified,
    VerifiedAuditRetentionPrerequisite,
    admit_capacity_receipt,
    assess_audit_retention_prerequisite,
)
from ci_coordinator.kernel import FixedClock


def _inventory(
    checkpoint_digest: str,
    successor_digest: str,
    *,
    live_bytes: int = 10,
) -> AuditStorageInventory:
    key_digest = "8" * 64
    copy_specs: tuple[tuple[AuditStorageCopyKind, str, str, int], ...] = (
        ("backup", "backup-primary", "9" * 64, 20),
        ("live", "live-primary", "a" * 64, live_bytes),
        ("quarantine", "quarantine-inventory", "b" * 64, 0),
        ("wal", "wal-primary", "c" * 64, 5),
    )
    copies = tuple(
        AuditStorageCopy(
            copy_id=copy_id,
            kind=kind,
            content_digest=content_digest,
            size_bytes=size,
            checkpoint_envelope_digest=checkpoint_digest,
            successor_chain_digest=successor_digest,
            key_binding_inventory_digest=key_digest,
        )
        for kind, copy_id, content_digest, size in copy_specs
    )
    return AuditStorageInventory(
        database_identity_digest=DATABASE_DIGEST,
        checkpoint_envelope_digest=checkpoint_digest,
        successor_chain_digest=successor_digest,
        copies=copies,
        key_binding_inventory_digest=key_digest,
        key_binding_count=2,
        live_row_count=3,
        backup_duration_microseconds=40,
        replay_duration_microseconds=50,
        replay_temporary_storage_bytes=60,
        restore_evidence=AuditRestoreEvidence(
            content_digest="9" * 64,
            source_copy_id="backup-primary",
            checkpoint_envelope_digest=checkpoint_digest,
            successor_chain_digest=successor_digest,
            duration_microseconds=70,
        ),
    )


def _qualified_capacity(
    inventory: AuditStorageInventory,
    *,
    artifact_digest: str = ARTIFACT_DIGEST,
    database_identity_digest: str = DATABASE_DIGEST,
) -> CapacityQualified:
    identity = make_capacity_identity(
        artifact_digest=artifact_digest,
        database_identity_digest=database_identity_digest,
        audit_storage_inventory_digest=inventory.inventory_digest,
    )
    receipt = make_capacity_receipt(identity=identity)
    result = admit_capacity_receipt(
        sign_capacity_receipt(receipt),
        public_key_pem=CAPACITY_PUBLIC_KEY_PEM,
        expected_key_id=CAPACITY_KEY_ID,
        expectation=capacity_expectation(receipt),
        clock=FixedClock(NOW),
    )
    assert isinstance(result, CapacityQualified)
    return result


def test_retention_prerequisite_closes_checkpoint_successor_inventory_and_capacity() -> None:
    checkpoint, successor_event = make_authenticated_checkpoint()
    successor = verify_audit_successor_chain(checkpoint.statement, (successor_event,))
    assert isinstance(successor, ValidAuditSuccessor)
    inventory = _inventory(checkpoint.envelope_digest, successor.successor_chain_digest)

    result = assess_audit_retention_prerequisite(
        checkpoint,
        (successor_event,),
        inventory,
        _qualified_capacity(inventory),
        clock=FixedClock(NOW),
    )

    assert isinstance(result, VerifiedAuditRetentionPrerequisite)
    assert result.verified is True
    assert result.inventory_digest == inventory.inventory_digest


def test_retention_rejects_inventory_not_bound_by_the_capacity_receipt() -> None:
    checkpoint, successor_event = make_authenticated_checkpoint()
    successor = verify_audit_successor_chain(checkpoint.statement, (successor_event,))
    assert isinstance(successor, ValidAuditSuccessor)
    inventory = _inventory(checkpoint.envelope_digest, successor.successor_chain_digest)
    capacity = _qualified_capacity(inventory)
    changed_copy = replace(inventory.copies[1], content_digest="e" * 64)
    changed_inventory = replace(
        inventory,
        copies=(inventory.copies[0], changed_copy, *inventory.copies[2:]),
    )

    result = assess_audit_retention_prerequisite(
        checkpoint,
        (successor_event,),
        changed_inventory,
        capacity,
        clock=FixedClock(NOW),
    )

    assert result == AuditRetentionPrerequisiteRejected("audit_retention_inventory_mismatch")


def test_inventory_rejects_restore_bytes_from_another_backup() -> None:
    checkpoint, successor_event = make_authenticated_checkpoint()
    successor = verify_audit_successor_chain(checkpoint.statement, (successor_event,))
    assert isinstance(successor, ValidAuditSuccessor)
    inventory = _inventory(checkpoint.envelope_digest, successor.successor_chain_digest)

    with pytest.raises(ValueError, match="does not bind a retained backup"):
        replace(
            inventory,
            restore_evidence=replace(inventory.restore_evidence, content_digest="d" * 64),
        )


def test_retention_rejects_storage_larger_than_the_qualified_observation() -> None:
    checkpoint, successor_event = make_authenticated_checkpoint()
    successor = verify_audit_successor_chain(checkpoint.statement, (successor_event,))
    assert isinstance(successor, ValidAuditSuccessor)
    inventory = _inventory(
        checkpoint.envelope_digest,
        successor.successor_chain_digest,
        live_bytes=101,
    )

    result = assess_audit_retention_prerequisite(
        checkpoint,
        (successor_event,),
        inventory,
        _qualified_capacity(inventory),
        clock=FixedClock(NOW),
    )

    assert result == AuditRetentionPrerequisiteRejected("audit_retention_capacity_insufficient")


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"artifact_digest": "sha256:" + "c" * 64}, id="artifact"),
        pytest.param({"database_identity_digest": "c" * 64}, id="database"),
    ],
)
def test_retention_rejects_capacity_measured_for_another_subject(changes: dict[str, str]) -> None:
    checkpoint, event, inventory = _retained_state()

    result = _rejection(checkpoint, event, inventory, _qualified_capacity(inventory, **changes))

    assert result == "audit_retention_identity_mismatch"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        pytest.param(
            {"database_identity_digest": "c" * 64},
            "audit_retention_identity_mismatch",
            id="database",
        ),
        pytest.param(
            {"checkpoint_envelope_digest": "c" * 64},
            "audit_retention_inventory_mismatch",
            id="checkpoint",
        ),
        pytest.param(
            {"successor_chain_digest": "c" * 64},
            "audit_retention_inventory_mismatch",
            id="successor",
        ),
    ],
)
def test_retention_rejects_a_self_consistent_inventory_of_another_subject(
    changes: dict[str, Any], code: str
) -> None:
    checkpoint, event, inventory = _retained_state()
    bindings = {key: value for key, value in changes.items() if key != "database_identity_digest"}
    other = replace(
        inventory,
        copies=tuple(replace(copy, **bindings) for copy in inventory.copies),
        restore_evidence=replace(inventory.restore_evidence, **bindings),
        **changes,
    )

    assert _rejection(checkpoint, event, other, _qualified_capacity(other)) == code


@pytest.mark.parametrize(
    ("checkpoint_lifetime", "now", "code"),
    [
        pytest.param(timedelta(minutes=2), NOW + timedelta(minutes=1), None, id="both-valid"),
        pytest.param(
            timedelta(minutes=2),
            NOW + timedelta(minutes=2),
            "audit_retention_checkpoint_expired",
            id="checkpoint-expired",
        ),
        pytest.param(
            timedelta(hours=2),
            NOW + timedelta(hours=1),
            "audit_retention_capacity_expired",
            id="capacity-expired",
        ),
        pytest.param(
            timedelta(hours=1),
            NOW.replace(tzinfo=None),
            "audit_retention_identity_mismatch",
            id="naive-clock",
        ),
    ],
)
def test_retention_rejects_evidence_outside_its_validity_interval(
    checkpoint_lifetime: timedelta, now: datetime, code: str | None
) -> None:
    checkpoint, event, inventory = _retained_state(checkpoint_lifetime)

    result = _rejection(checkpoint, event, inventory, _qualified_capacity(inventory), now=now)

    assert result == code


def test_retention_admits_only_exact_evidence_types_and_a_linked_successor() -> None:
    checkpoint, event, inventory = _retained_state()
    capacity = _qualified_capacity(inventory)
    other: Any = object()

    assert _rejection(other, event, inventory, capacity) == "audit_retention_checkpoint_expired"
    assert _rejection(checkpoint, event, other, capacity) == "audit_retention_inventory_mismatch"
    assert _rejection(checkpoint, event, inventory, other) == "audit_retention_capacity_expired"
    assert (
        _rejection(checkpoint, replace(event, previous_event_hash="0" * 64), inventory, capacity)
        == "audit_retention_successor_invalid"
    )


@pytest.mark.parametrize(
    "exceed",
    [
        pytest.param(lambda item: _with_copy(item, 0, size_bytes=101), id="backup-bytes"),
        pytest.param(lambda item: _with_copy(item, 1, size_bytes=101), id="live-bytes"),
        pytest.param(lambda item: _with_copy(item, 2, size_bytes=101), id="quarantine-bytes"),
        pytest.param(lambda item: _with_copy(item, 3, size_bytes=101), id="wal-bytes"),
        pytest.param(lambda item: replace(item, key_binding_count=101), id="key-bindings"),
        pytest.param(lambda item: replace(item, live_row_count=101), id="live-rows"),
        pytest.param(
            lambda item: replace(item, backup_duration_microseconds=101), id="backup-duration"
        ),
        pytest.param(
            lambda item: replace(item, replay_duration_microseconds=101), id="replay-duration"
        ),
        pytest.param(
            lambda item: replace(item, replay_temporary_storage_bytes=101), id="replay-storage"
        ),
        pytest.param(
            lambda item: _with_restore(item, duration_microseconds=101), id="restore-duration"
        ),
    ],
)
def test_retention_requires_qualified_capacity_for_every_inventory_quantity(
    exceed: Callable[[AuditStorageInventory], AuditStorageInventory],
) -> None:
    checkpoint, event, inventory = _retained_state()
    exceeding = exceed(inventory)

    result = _rejection(checkpoint, event, exceeding, _qualified_capacity(exceeding))

    assert result == "audit_retention_capacity_insufficient"


@pytest.mark.parametrize(
    "binding",
    [
        "checkpoint_envelope_digest",
        "successor_chain_digest",
        "key_binding_inventory_digest",
    ],
)
def test_inventory_rejects_a_copy_with_another_binding(binding: str) -> None:
    _checkpoint, _event, inventory = _retained_state()

    with pytest.raises(ValueError, match="copy binding does not match"):
        _with_copy(inventory, 3, **{binding: "f" * 64})


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"checkpoint_envelope_digest": "f" * 64}, id="other-checkpoint"),
        pytest.param({"successor_chain_digest": "f" * 64}, id="other-successor"),
        pytest.param({"source_copy_id": "backup-removed"}, id="unretained-backup"),
        pytest.param(
            {"source_copy_id": "live-primary", "content_digest": "a" * 64}, id="not-a-backup"
        ),
    ],
)
def test_inventory_rejects_restore_evidence_that_proves_no_retained_backup(
    changes: dict[str, Any],
) -> None:
    _checkpoint, _event, inventory = _retained_state()

    with pytest.raises(ValueError, match="does not bind a retained backup"):
        _with_restore(inventory, **changes)


@pytest.mark.parametrize("missing", ["backup", "live", "quarantine", "wal"])
def test_inventory_requires_every_copy_kind(missing: AuditStorageCopyKind) -> None:
    _checkpoint, _event, inventory = _retained_state()
    kept = tuple(copy for copy in inventory.copies if copy.kind != missing)
    second = replace(kept[0], copy_id=f"{kept[0].copy_id}-second")

    with pytest.raises(ValueError, match="must cover every copy kind"):
        replace(inventory, copies=(kept[0], second, *kept[1:]))


def test_inventory_rejects_unsorted_or_duplicate_copies() -> None:
    _checkpoint, _event, inventory = _retained_state()

    for copies in (inventory.copies[::-1], (inventory.copies[0], *inventory.copies)):
        with pytest.raises(ValueError, match="must be unique and sorted"):
            replace(inventory, copies=copies)


def _retained_state(
    checkpoint_lifetime: timedelta = timedelta(hours=1),
) -> tuple[AuthenticatedAuditCheckpoint, AuditEventRecord, AuditStorageInventory]:
    checkpoint, event = make_authenticated_checkpoint(checkpoint_lifetime)
    successor = verify_audit_successor_chain(checkpoint.statement, (event,))
    assert isinstance(successor, ValidAuditSuccessor)
    return (
        checkpoint,
        event,
        _inventory(checkpoint.envelope_digest, successor.successor_chain_digest),
    )


def _with_copy(
    inventory: AuditStorageInventory, index: int, **changes: Any
) -> AuditStorageInventory:
    copies = list(inventory.copies)
    copies[index] = replace(copies[index], **changes)
    return replace(inventory, copies=tuple(copies))


def _with_restore(inventory: AuditStorageInventory, **changes: Any) -> AuditStorageInventory:
    return replace(inventory, restore_evidence=replace(inventory.restore_evidence, **changes))


def _rejection(
    checkpoint: AuthenticatedAuditCheckpoint,
    event: AuditEventRecord,
    inventory: AuditStorageInventory,
    capacity: CapacityQualified,
    *,
    now: datetime = NOW,
) -> str | None:
    result = assess_audit_retention_prerequisite(
        checkpoint, (event,), inventory, capacity, clock=FixedClock(now)
    )
    if isinstance(result, AuditRetentionPrerequisiteRejected):
        return result.code
    assert isinstance(result, VerifiedAuditRetentionPrerequisite)
    return None

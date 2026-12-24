from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ci_coordinator.audit_replay import AuditAppendAppended, AuditEventInput, append_event
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.kernel.canonical_json import MAX_SAFE_JSON_INTEGER
from ci_coordinator.operator_controls import (
    ActiveOverride,
    InvalidOverrideCommand,
    OverrideCommand,
    admit_override_command,
)
from ci_coordinator.persistence.canonical_row import CanonicalRowCodecError
from ci_coordinator.persistence.operator_override_codec import _override_to_row

_NOW = datetime(2026, 7, 15, 10, 0, 0, 123456, tzinfo=UTC)


def test_largest_admitted_command_exactly_fills_the_durable_record() -> None:
    boundary = _largest_admitted_command()
    larger = replace(boundary, reason=boundary.reason + "r")

    assert len(_record(boundary)) == 8_192
    assert _admit(larger) == InvalidOverrideCommand()
    with pytest.raises(CanonicalRowCodecError, match="byte bound"):
        _record(larger)


def _largest_admitted_command() -> OverrideCommand:
    # Escaped control characters expand sixfold, so plain padding reaches the exact cap.
    escaped = "\x01" * 512
    for padding in range(1, 513):
        for control in range(512, -1, -1):
            text = "\x01" * control + "r" * padding
            if len(text) > 512:
                continue
            command = OverrideCommand(
                kind="force_full_ci",
                scope=RepositoryScope(MAX_SAFE_JSON_INTEGER, MAX_SAFE_JSON_INTEGER),
                subject_id=escaped,
                operation_id=escaped,
                actor="keycloak-human:v1:" + "a" * 64,
                reason=text,
                expires_at=_NOW + timedelta(hours=1),
            )
            if (
                _admit(command) == command
                and _admit(replace(command, reason=text + "r")) == InvalidOverrideCommand()
            ):
                return command
    raise AssertionError("no admitted command reaches the durable record cap")


def _admit(command: OverrideCommand) -> OverrideCommand | InvalidOverrideCommand:
    return admit_override_command(
        kind=command.kind,
        scope=command.scope,
        subject_id=command.subject_id,
        operation_id=command.operation_id,
        actor=command.actor,
        reason=command.reason,
        expires_at=command.expires_at,
    )


def _record(command: OverrideCommand) -> bytes:
    appended = append_event(
        (),
        AuditEventInput(
            idempotency_key="operator-override:test",
            installation_id=1,
            repository_id=2,
            subject_type="policy-decision",
            subject_id="repository:1:2",
            event_type="operator_override_applied",
            created_at="2026-07-15T10:00:00.123Z",
            actor=command.actor,
            payload={"schemaVersion": "operator-override-audit/v1"},
        ),
    )
    assert isinstance(appended, AuditAppendAppended)
    canonical = _override_to_row(ActiveOverride.create(command, _NOW), appended.record)[
        "record_canonical_json"
    ]
    assert type(canonical) is bytes
    return canonical

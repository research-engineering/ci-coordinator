from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ci_coordinator.control_plane_identity import (
    CONTROL_PLANE_ROLES,
    ControlPlaneRole,
    ControlPlaneSessionRecord,
    derive_human_actor_id,
)
from ci_coordinator.persistence.control_plane_session_codec import record_from_row, record_values

_ISSUER = "https://identity.example/realms/control-plane"
_NOW = datetime(2026, 9, 2, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("roles", "stored"),
    [
        (frozenset[ControlPlaneRole](), 0),
        (frozenset[ControlPlaneRole]({"activate"}), 1),
        (frozenset[ControlPlaneRole]({"audit"}), 2),
        (frozenset[ControlPlaneRole]({"configure"}), 4),
        (frozenset[ControlPlaneRole]({"override"}), 8),
        (frozenset[ControlPlaneRole]({"read"}), 16),
        (frozenset[ControlPlaneRole]({"audit", "configure", "read"}), 22),
        (CONTROL_PLANE_ROLES, 31),
    ],
    ids=("none", "activate", "audit", "configure", "override", "read", "partial", "all"),
)
def test_session_row_retains_exactly_the_granted_roles(
    roles: frozenset[ControlPlaneRole], stored: int
) -> None:
    record = ControlPlaneSessionRecord(
        handle_digest=b"h" * 32,
        issuer=_ISSUER,
        subject="subject-a",
        keycloak_session_id="sid-a",
        actor_id=derive_human_actor_id(_ISSUER, "subject-a"),
        roles=roles,
        authority_profile_digest="a" * 64,
        issued_at=_NOW,
        expires_at=_NOW + timedelta(minutes=5),
    )

    row = record_values(record)

    assert row["roles"] == stored
    assert record_from_row(row) == record

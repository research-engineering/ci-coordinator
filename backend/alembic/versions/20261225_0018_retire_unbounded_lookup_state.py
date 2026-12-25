from collections.abc import Sequence
from typing import Final

from alembic import op

from ci_coordinator.persistence.compatibility_contracts import (
    CapabilityDeclaration,
    RevisionDeclaration,
)
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.migration_protocol import apply_forward_declaration
from ci_coordinator.persistence.migration_result_attestation import attest_resulting_capabilities

revision: str = "20261225_0018"
down_revision: str | None = "20260926_0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
_CAPABILITIES: Final = (
    (
        "administrator-activity/v1",
        "2c51c328de2a4c88ebb5c43c25fbb6106acb63e197d54f1c4d0d6853c4bb7453",
    ),
    (
        "ci-analytics-purpose-settings/v1",
        "97f851bb49467b859bd48ee34b74ab90e54058214f5ae18ae00eefb37a784814",
    ),
    (
        "ci-economics-evidence/v4",
        "2fc10a941084d76b9a99832c152eaa05c2e0aeba7f1682a8a060351852509ed7",
    ),
    (
        "ci-repository-observation/v1",
        "9bc5774fc83c29990eb49c224e7587320fe75fd4b27665cd50415a0d8b1c8ed2",
    ),
    (
        "config-epoch-lifecycle/v2",
        "a05bec19f3d3b2db668b9e1fcf6d188417190e971c0fc8728a1ed887b7d69809",
    ),
    (
        "config-epoch-registration-operations/v1",
        "20ac999afe91574c95e910602f74ff8352b6d5adab31c3f0a7120e14225b178b",
    ),
    (
        "control-plane-identity-state/v1",
        "3e0eca4e06e8665a4f545fc36fc87f2f5debd205da0a7fac8942a0a2477b8194",
    ),
    (
        "database-compatibility-protocol/v1",
        "e23360125c88fb7fc1dd9e13ae51f283f7a40e496aee548c71efe51da1a0965f",
    ),
    (
        "governance-baseline-state/v1",
        "fcd08237e4849e63aae5c24a33ebca0a64812795572a0f708b969e76d225e024",
    ),
    (
        "operator-override-state/v1",
        "402d4fe7fc73e871d385c9e00cde93c34bf6d5a7fdef6d3f62c27554585148e0",
    ),
    (
        "production-generation-cutover/v1",
        "6f8c714276233ea0773c60fbe1f03ba7b8de79d5519d632761715e5d1ef13cb0",
    ),
    (
        "runtime-ingress-issuance-state/v2",
        "087559a4e11a31f18b9a3bbe45a93ced7e2af2d9a23205a4795a7eb2c07da533",
    ),
    (
        "webhook-body-identity/v1",
        "5f193c2af0d781808fd92df0c172301a741750455114be8faa6be67424d0eee5",
    ),
)
_DECLARATION: Final = RevisionDeclaration(
    generation=18,
    lineage_id="ci-coordinator-postgresql/v1",
    revision_id=revision,
    parent_revision_id=down_revision,
    transition_kind="contract",
    protocol_version=1,
    capabilities=tuple(
        CapabilityDeclaration(capability, digest) for capability, digest in _CAPABILITIES
    ),
    declaration_hash="acd13bc3af1a8a5b3afa3aa12c0117ce9b84513ebf0fa037e22ca6d51eb7cb07",
)


def upgrade() -> None:
    connection = op.get_bind()
    apply_forward_declaration(
        connection,
        load_bundled_profile(),
        previous_revision_id="20260926_0017",
        proposed=_DECLARATION,
        attest_resulting_capabilities=lambda admitted: attest_resulting_capabilities(
            connection, admitted
        ),
    )


def downgrade() -> None:
    raise RuntimeError("Lookup capability retirement requires forward repair or admitted restore")

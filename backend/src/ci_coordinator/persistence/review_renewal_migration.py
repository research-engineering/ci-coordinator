"""The two forward-only transitions for explicit immutable review renewal."""

from __future__ import annotations

from typing import Final

from sqlalchemy import delete, select, text
from sqlalchemy.engine import Connection

from ci_coordinator.persistence.compatibility_contracts import (
    CapabilityDeclaration,
    RevisionDeclaration,
    TransitionKind,
)
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.errors import DatabaseCompatibilityError
from ci_coordinator.persistence.migration_protocol import (
    _load_declaration,
    apply_forward_declaration,
)
from ci_coordinator.persistence.migration_result_attestation import attest_resulting_capabilities
from ci_coordinator.persistence.proposal_review_schema_attestation import (
    proposal_review_registration_schema_matches_contract_sync,
)
from ci_coordinator.persistence.repository_attestation_schema_attestation import (
    repository_attestation_schema_mismatches_sync,
)
from ci_coordinator.persistence.schema import repository_attestation_transactions

# Released revisions keep these literal digests; a changed descriptor needs a new revision.
_RETAINED: Final = (
    (
        "administrator-activity/v1",
        "2c51c328de2a4c88ebb5c43c25fbb6106acb63e197d54f1c4d0d6853c4bb7453",
    ),
    ("audit-ledger/v1", "fe3386e46ad68c320bdf906cc242ddb9d6ad7f3a211ae39550ef9d973dbe0d76"),
    (
        "ci-actions-history-archive/v1",
        "ca8c5fee9cb41a354d782619873ec107de4ae57e96835e35970c4ece9e531094",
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
        "runtime-shadow-reconciliation-state/v2",
        "3470a8d7ed2cb1d2d35e287ac532b1c40d9d8f25962becbc2db4bfe56f4c8af0",
    ),
    (
        "webhook-body-identity/v1",
        "5f193c2af0d781808fd92df0c172301a741750455114be8faa6be67424d0eee5",
    ),
)


def renewal_declarations() -> tuple[RevisionDeclaration, RevisionDeclaration, RevisionDeclaration]:
    previous = _declaration(
        generation=15,
        revision_id="20260915_0015",
        parent_revision_id="20260915_0014",
        transition_kind="expand",
        added=(
            (
                "config-epoch-lifecycle/v1",
                "32b47f8c1cd882db591841227bb567ce85dc7a3f9d2b35fa89b8c00f0c1af23c",
            ),
            (
                "proposal-review-registration/v1",
                "a02e8cb4121864bcc8e497409704c575ce8eb3ba28d8340fec7020048703e0dd",
            ),
        ),
        declaration_hash="6330fbb3558e3167fa285e6d7ee59f757bc65039a854dfe3f0234ee806be88f9",
    )
    contracted = _declaration(
        generation=16,
        revision_id="20260926_0016",
        parent_revision_id=previous.revision_id,
        transition_kind="contract",
        added=(),
        declaration_hash="e675ed38e12ff7bab4f60c404ccd76572bc368fcbfbe7ac5df97603de8067457",
    )
    expanded = _declaration(
        generation=17,
        revision_id="20260926_0017",
        parent_revision_id=contracted.revision_id,
        transition_kind="expand",
        added=(
            (
                "config-epoch-lifecycle/v2",
                "a05bec19f3d3b2db668b9e1fcf6d188417190e971c0fc8728a1ed887b7d69809",
            ),
            (
                "proposal-review-registration/v2",
                "d069d4fbaf0ba98ed05aeefeddc345d9be830769f25ae234f8e3e28afb092493",
            ),
        ),
        declaration_hash="6af627dd441ba36c12372e71085f34c7f3b40d8a44debcd8f7ff8a67355852c8",
    )
    return previous, contracted, expanded


def _declaration(
    *,
    generation: int,
    revision_id: str,
    parent_revision_id: str,
    transition_kind: TransitionKind,
    added: tuple[tuple[str, str], ...],
    declaration_hash: str,
) -> RevisionDeclaration:
    return RevisionDeclaration(
        generation=generation,
        lineage_id="ci-coordinator-postgresql/v1",
        revision_id=revision_id,
        parent_revision_id=parent_revision_id,
        transition_kind=transition_kind,
        protocol_version=1,
        capabilities=tuple(
            sorted(
                CapabilityDeclaration(capability, digest)
                for capability, digest in (*_RETAINED, *added)
            )
        ),
        declaration_hash=declaration_hash,
    )


def retire_pending_review_authority(connection: Connection) -> None:
    previous, contracted, _ = renewal_declarations()
    profile = load_bundled_profile()
    _require_predecessor(connection, previous)
    first_application = _load_declaration(connection, profile, contracted.revision_id) is None

    def attest(declaration: RevisionDeclaration) -> None:
        if repository_attestation_schema_mismatches_sync(
            connection
        ) or not proposal_review_registration_schema_matches_contract_sync(connection):
            raise DatabaseCompatibilityError("review cutoff predecessor schema does not match")
        if first_application:
            connection.execute(delete(repository_attestation_transactions))
            if (
                connection.scalar(select(repository_attestation_transactions).exists().select())
                is not False
            ):
                raise DatabaseCompatibilityError("review cutoff retained a pending challenge")
        attest_resulting_capabilities(connection, declaration)

    apply_forward_declaration(
        connection,
        profile,
        previous_revision_id=previous.revision_id,
        proposed=contracted,
        attest_resulting_capabilities=attest,
    )


def expand_explicit_review_authority(connection: Connection) -> None:
    _, contracted, expanded = renewal_declarations()
    profile = load_bundled_profile()
    _require_predecessor(connection, contracted)
    first_application = _load_declaration(connection, profile, expanded.revision_id) is None

    def attest(declaration: RevisionDeclaration) -> None:
        if first_application:
            if not proposal_review_registration_schema_matches_contract_sync(connection):
                raise DatabaseCompatibilityError("review renewal predecessor schema does not match")
            connection.execute(
                text(
                    "ALTER TABLE ci_coordinator.workflow_proposal_reviews "
                    "DROP CONSTRAINT uq_workflow_proposal_reviews_scope_manifest"
                )
            )
        attest_resulting_capabilities(connection, declaration)

    apply_forward_declaration(
        connection,
        profile,
        previous_revision_id=contracted.revision_id,
        proposed=expanded,
        attest_resulting_capabilities=attest,
    )


def _require_predecessor(connection: Connection, expected: RevisionDeclaration) -> None:
    actual = _load_declaration(connection, load_bundled_profile(), expected.revision_id)
    if actual != expected:
        raise DatabaseCompatibilityError(
            "review renewal requires its exact predecessor declaration"
        )

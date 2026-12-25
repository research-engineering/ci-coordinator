from collections.abc import Sequence
from typing import Final

from alembic import op

from ci_coordinator.persistence.audit_schema_attestation import schema_matches_contract_sync
from ci_coordinator.persistence.ci_history_schema_attestation import (
    ci_history_schema_matches_contract_sync,
)
from ci_coordinator.persistence.compatibility_contracts import (
    CapabilityDeclaration,
    RevisionDeclaration,
)
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.migration_protocol import apply_forward_declaration
from ci_coordinator.persistence.migration_result_attestation import attest_resulting_capabilities
from ci_coordinator.persistence.production_cutover_schema_attestation import (
    shadow_reconciliation_v2_schema_matches_contract_sync,
)
from ci_coordinator.persistence.proposal_review_schema_attestation import (
    proposal_review_renewal_schema_matches_contract_sync,
)

revision: str = "20261225_0019"
down_revision: str | None = "20261225_0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
_CAPABILITIES: Final = (
    (
        "administrator-activity/v1",
        "2c51c328de2a4c88ebb5c43c25fbb6106acb63e197d54f1c4d0d6853c4bb7453",
    ),
    ("audit-ledger/v2", "367ff5f66517d125127bd8a2f1446dc0e2346fe951c11f5d6ef91240739b497b"),
    (
        "ci-actions-history-archive/v2",
        "6766565390ae603a33ffc10c9fa9dc3a2280a65740c9a2379bb4c1fe3f19b0c3",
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
        "proposal-review-registration/v3",
        "b53d82abb1c76129cc9cacec4e4f87445d2b55ec509e7eb4d9fe291ab9525af1",
    ),
    (
        "runtime-ingress-issuance-state/v2",
        "087559a4e11a31f18b9a3bbe45a93ced7e2af2d9a23205a4795a7eb2c07da533",
    ),
    (
        "runtime-shadow-reconciliation-state/v3",
        "390991aed1afc04f40e4d933a20df2652868d6e4e24e110145d8f87b3794bb4e",
    ),
    (
        "webhook-body-identity/v1",
        "5f193c2af0d781808fd92df0c172301a741750455114be8faa6be67424d0eee5",
    ),
)
_DECLARATION: Final = RevisionDeclaration(
    generation=19,
    lineage_id="ci-coordinator-postgresql/v1",
    revision_id=revision,
    parent_revision_id=down_revision,
    transition_kind="expand",
    protocol_version=1,
    capabilities=tuple(
        CapabilityDeclaration(capability, digest) for capability, digest in _CAPABILITIES
    ),
    declaration_hash="bfd5915b1fe91566dfb9f928f7b9b4f6108e5f6785158ce1db11588dced63f1d",
)

# A lease left on a finished subject has no holder that could still use it, so it ends here.
_MARK_FINISHED_SUBJECTS: Final = """
    UPDATE ci_coordinator.reconciliation_subjects AS subject
    SET result_revision = result.revision,
        lease_token = NULL, lease_acquired_at = NULL, lease_expires_at = NULL
    FROM ci_coordinator.reconciliation_results AS result
    WHERE result.subject_id = subject.subject_id AND result.revision = subject.revision
"""
_CONSTRAIN_SUBJECTS: Final = """
    ALTER TABLE ci_coordinator.reconciliation_subjects
    ADD CONSTRAINT ck_reconciliation_subjects_result CHECK (
        result_revision IS NULL OR (result_revision = revision AND lease_token IS NULL)
    ),
    ADD CONSTRAINT fk_reconciliation_subjects_result
        FOREIGN KEY (subject_id, result_revision)
        REFERENCES ci_coordinator.reconciliation_results (subject_id, revision)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
"""
_CREATE_SUBJECT_INDEXES: Final = (
    """
    CREATE INDEX ix_reconciliation_subjects_due
    ON ci_coordinator.reconciliation_subjects (next_attempt_at, subject_id)
    WHERE result_revision IS NULL
    """,
    """
    CREATE INDEX ix_reconciliation_subjects_finished_created
    ON ci_coordinator.reconciliation_subjects (created_at, subject_id)
    WHERE result_revision IS NOT NULL
    """,
)
# The document is canonical JSON, where a quote inside a string is always escaped, so these bytes
# occur only as the member itself. `jsonb` would refuse a stored label that contains `\u0000`.
_MARK_CANCELLED_JOBS: Final = """
    UPDATE ci_coordinator.ci_history_jobs SET cancelled_before_runner = TRUE
    WHERE conclusion = 'cancelled'
        AND position('"runnerId":null'::bytea IN job_canonical) > 0
"""
_ADD_CANCELLED_JOB_MARK: Final = """
    ALTER TABLE ci_coordinator.ci_history_jobs
    ADD COLUMN cancelled_before_runner boolean NOT NULL DEFAULT FALSE,
    ADD CONSTRAINT ck_ci_history_jobs_cancelled_before_runner
        CHECK (conclusion = 'cancelled' OR NOT cancelled_before_runner)
"""
# The literal is the UTF-8 text `operator_override_applied`.
_CREATE_OVERRIDE_AUDIT_INDEX: Final = r"""
    CREATE INDEX ix_audit_events_operator_override
    ON ci_coordinator.audit_events (audit_event_id)
    WHERE event_type = '\x6f70657261746f725f6f766572726964655f6170706c696564'::bytea
"""
# The literal is the UTF-8 text `"classification":"safe"`, which a canonical record contains
# exactly when its comparison is safe. The index holds only the records that block a cutover.
_CREATE_BLOCKING_EVIDENCE_INDEX: Final = r"""
    CREATE INDEX ix_shadow_evidence_blocking
    ON ci_coordinator.shadow_evidence (profile_id)
    WHERE position(
        '\x22636c617373696669636174696f6e223a227361666522'::bytea
        IN record_canonical_json
    ) = 0
"""
_ADMIT_MANAGED_REVIEWER_LOGINS: Final = """
    ALTER TABLE ci_coordinator.workflow_proposal_reviews
    DROP CONSTRAINT ck_workflow_proposal_reviews_attestation_identity,
    ADD CONSTRAINT ck_workflow_proposal_reviews_attestation_identity CHECK (
        octet_length(attestation_transaction_digest) = 32
        AND octet_length(session_handle_digest) = 32
        AND initiating_actor ~ '^keycloak-human:v1:[0-9a-f]{64}$'
        AND reviewer_user_id BETWEEN 1 AND 9007199254740991
        AND reviewer_login ~
            '^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:_[A-Za-z0-9]{3,8})?$'
        AND reviewer_permission ~ '^(admin|maintain)$'
    )
"""


def upgrade() -> None:
    connection = op.get_bind()
    if not (
        schema_matches_contract_sync(connection)
        and shadow_reconciliation_v2_schema_matches_contract_sync(connection)
        and proposal_review_renewal_schema_matches_contract_sync(connection)
        and ci_history_schema_matches_contract_sync(connection)
    ):
        raise RuntimeError("Bounded lookup predecessor catalog does not match")
    for statement in (
        "ALTER TABLE ci_coordinator.reconciliation_subjects ADD COLUMN result_revision bigint",
        "DROP INDEX ci_coordinator.ix_reconciliation_subjects_due",
        _MARK_FINISHED_SUBJECTS,
        _CONSTRAIN_SUBJECTS,
        *_CREATE_SUBJECT_INDEXES,
        _CREATE_OVERRIDE_AUDIT_INDEX,
        _CREATE_BLOCKING_EVIDENCE_INDEX,
        _ADMIT_MANAGED_REVIEWER_LOGINS,
        _ADD_CANCELLED_JOB_MARK,
        _MARK_CANCELLED_JOBS,
    ):
        connection.exec_driver_sql(statement)
    apply_forward_declaration(
        connection,
        load_bundled_profile(),
        previous_revision_id="20261225_0018",
        proposed=_DECLARATION,
        attest_resulting_capabilities=lambda admitted: attest_resulting_capabilities(
            connection, admitted
        ),
    )


def downgrade() -> None:
    raise RuntimeError("Bounded lookup state requires forward repair or admitted restore")

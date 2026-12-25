from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from alembic import command as alembic_command
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

import ci_coordinator.persistence.proposal_review_repository as proposal_review_repository
from ci_coordinator.audit_replay import AuditAppendAppended
from ci_coordinator.config_control import (
    RepositoryScope,
    ValidatedEpochDraft,
    admit_policy_document,
)
from ci_coordinator.config_epochs import (
    ActiveConfigEpoch,
    ConfigEpochActivationApplied,
    ConfigEpochActivationCommand,
    ConfigEpochActivationDuplicate,
    ConfigEpochActivationOperationConflict,
    ConfigEpochInadmissible,
    InadmissibleActiveConfigEpoch,
    prepare_config_epoch_activation,
)
from ci_coordinator.control_plane_identity import (
    ControlPlaneSessionRecord,
    DisplayMetadata,
    GitHubReviewerEvidence,
    GitHubReviewerPrincipal,
    ReviewerStepUpBinding,
    derive_human_actor_id,
    is_github_login,
)
from ci_coordinator.kernel import canonical_json
from ci_coordinator.persistence import (
    PersistenceInvariantViolation,
    PostgresConfigEpochUnitOfWork,
    PostgresControlPlaneSessionStore,
    PostgresUnitOfWork,
)
from ci_coordinator.persistence.audit_repository import _PostgresAuditEventRepository
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.errors import DatabaseCapabilityUnavailable, StoreUnavailable
from ci_coordinator.persistence.proposal_review_schema_attestation import (
    proposal_review_v3_schema_matches_contract,
)
from ci_coordinator.persistence.proposal_review_unit_of_work import (
    PostgresProposalReviewUnitOfWork,
)
from ci_coordinator.persistence.repository_scope_lock import lock_repository_scope
from ci_coordinator.persistence.runtime_adapters import TransactionalConfigEpochStore
from ci_coordinator.persistence.schema import (
    audit_events,
    config_epochs,
    control_plane_sessions,
    repository_attestation_transactions,
    workflow_proposal_reviews,
)
from ci_coordinator.proposal_review import (
    PreparedProposalReview,
    ProposalReviewAttestationConflict,
    ProposalReviewBaselineConflict,
    ProposalReviewCommand,
    ProposalReviewCreated,
    ProposalReviewDraft,
    ProposalReviewDuplicate,
    ProposalReviewEpochConflict,
    ProposalReviewOperationConflict,
    ProposalReviewRecord,
    RepositoryActivationAuthority,
    RepositoryActivationAuthorityConflict,
    RepositoryAttestationCapacityExceeded,
    RepositoryAttestationEvidence,
    RepositoryAttestationRegistered,
    RepositoryAttestationRegistrationRejected,
    RepositoryAttestationTransaction,
    compare_policy_drafts,
    replace_inadmissible_policy,
)
from ci_coordinator.proposal_review import (
    prepare_proposal_review as _prepare_proposal_review,
)

from ._reconciliation_support import database_time
from ._temporal_lock_support import wait_for_blocked_operation, wait_for_database_deadline
from .conftest import RUNTIME_ROLE, alembic_config

pytestmark = pytest.mark.persistence

SCOPE = RepositoryScope(7, 11)
_ISSUER = "https://identity.example/realms/control-plane"
_SUBJECT = "proposal-reviewer"
_ACTOR = derive_human_actor_id(_ISSUER, _SUBJECT)
_OTHER_ACTOR = derive_human_actor_id(_ISSUER, "other-reviewer")
_PROFILE_DIGEST = "e" * 64
_SESSION_DIGEST = b"s" * 32


@pytest.mark.parametrize("renewal_actor", [_ACTOR, _OTHER_ACTOR])
def test_registration_replay_and_independent_review_renewal_are_atomic(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    renewal_actor: str,
) -> None:
    async def scenario() -> None:
        target = _draft("target")
        review = _review(target=target)
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            attestation = await _register_attestation(runtime_engine, review)
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                assert not hasattr(transaction, "config_epochs")
                result = await transaction.proposal_reviews.accept(
                    _prepare(
                        review,
                        attestation=attestation,
                        occurred_at="2026-07-19T10:00:00.000Z",
                    )
                )
                assert isinstance(result, ProposalReviewCreated)
                assert result.epoch_created
                assert await transaction.proposal_reviews.load_active(SCOPE) is None
                await transaction.commit()

            duplicate_review = replace(
                review,
                command=replace(
                    review.command,
                    operation_id="review-another-operation",
                    actor=renewal_actor,
                ),
            )
            duplicate_attestation = await _register_attestation(
                runtime_engine,
                duplicate_review,
            )
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                replay = await transaction.proposal_reviews.resolve_operation(review.command)
                conflict = await transaction.proposal_reviews.resolve_operation(
                    replace(review.command, actor=_OTHER_ACTOR)
                )
                duplicate_manifest = await transaction.proposal_reviews.accept(
                    _prepare(
                        duplicate_review,
                        attestation=duplicate_attestation,
                        occurred_at="2026-07-19T10:01:00.000Z",
                    )
                )
                await transaction.commit()
            assert isinstance(replay, ProposalReviewDuplicate)
            assert replay.record == result.record
            assert (
                replay.record.attestation.transaction.binding.issued_at
                < replay.record.attestation.reviewer.observed_at
            )
            assert isinstance(conflict, ProposalReviewOperationConflict)
            assert isinstance(duplicate_manifest, ProposalReviewCreated)
            assert not duplicate_manifest.epoch_created
            assert duplicate_manifest.record.command.operation_id == "review-another-operation"
            assert duplicate_manifest.record.command.actor == renewal_actor
            assert result.record.command.actor == _ACTOR
            assert duplicate_manifest.record.audit_event_id != result.record.audit_event_id
            assert await _counts(admin_engine) == (2, 2, 1)
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                for receipt in (result.record, duplicate_manifest.record):
                    assert (
                        await transaction.proposal_reviews.load_activation_candidate(
                            scope=SCOPE,
                            target_epoch_id=target.epoch_id,
                            proposal_manifest_id=review.command.expected_manifest_id,
                            review_operation_id=receipt.command.operation_id,
                        )
                        == receipt
                    )
                assert (
                    await transaction.proposal_reviews.load_activation_candidate(
                        scope=SCOPE,
                        target_epoch_id=target.epoch_id,
                        proposal_manifest_id=review.command.expected_manifest_id,
                        review_operation_id="missing-operation",
                    )
                    is None
                )
        finally:
            await admin_engine.dispose()
            await runtime_engine.dispose()

    asyncio.run(scenario())


def test_concurrent_manifest_acceptance_retains_both_independent_proofs(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        first = _review(target=_draft("concurrent"))
        second = replace(
            first,
            command=replace(
                first.command,
                operation_id="review-concurrent-second",
            ),
        )
        barrier = asyncio.Barrier(2)
        first_engine = create_postgres_engine(runtime_postgres_database_url)
        second_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)

        async def accept(
            review: ProposalReviewDraft,
            attestation: RepositoryAttestationEvidence,
            engine: AsyncEngine,
        ) -> ProposalReviewCreated | ProposalReviewDuplicate:
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                await barrier.wait()
                result = await transaction.proposal_reviews.accept(
                    _prepare(
                        review,
                        attestation=attestation,
                        occurred_at="2026-07-19T10:00:30.000Z",
                    )
                )
                assert isinstance(result, ProposalReviewCreated | ProposalReviewDuplicate)
                await transaction.commit()
                return result

        try:
            first_attestation = await _register_attestation(first_engine, first)
            second_attestation = await _register_attestation(second_engine, second)
            results = await asyncio.gather(
                accept(first, first_attestation, first_engine),
                accept(second, second_attestation, second_engine),
            )
            assert all(isinstance(result, ProposalReviewCreated) for result in results)
            assert len({result.record.audit_event_id for result in results}) == 2
            assert (
                sum(
                    result.epoch_created
                    for result in results
                    if isinstance(result, ProposalReviewCreated)
                )
                == 1
            )
            assert {result.record.command.actor for result in results} == {_ACTOR}
            assert await _counts(admin_engine) == (2, 2, 1)
        finally:
            await admin_engine.dispose()
            await second_engine.dispose()
            await first_engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("selected_index", [0, 1])
def test_explicit_selected_receipt_activates_and_replay_precedes_authority_recheck(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    selected_index: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        target = _draft("selected-receipt")
        base = _review(target=target)
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        receipts: list[ProposalReviewRecord] = []
        try:
            for operation in ("review-first", "review-second"):
                draft = replace(base, command=replace(base.command, operation_id=operation))
                evidence = await _register_attestation(runtime, draft)
                async with PostgresProposalReviewUnitOfWork(runtime) as transaction:
                    result = await transaction.proposal_reviews.accept(
                        _prepare(
                            draft, attestation=evidence, occurred_at="2026-09-26T10:00:00.000Z"
                        )
                    )
                    assert isinstance(result, ProposalReviewCreated)
                    receipts.append(result.record)
                    await transaction.commit()
            selected = receipts[selected_index]
            other = receipts[1 - selected_index]
            async with PostgresProposalReviewUnitOfWork(runtime) as transaction:
                now = await transaction.proposal_reviews.current_time()
                authority = RepositoryActivationAuthority(
                    selected, selected.attestation.reviewer.evidence, now
                )
                value = replace(
                    _activation(target.epoch_id, None, "activate-selected"),
                    activation_version=2,
                    review_operation_id=selected.command.operation_id,
                    proposal_manifest_id=selected.command.expected_manifest_id,
                    authority_evidence_hash=authority.evidence_hash,
                    authority_observed_at=now.isoformat(timespec="milliseconds").replace(
                        "+00:00", "Z"
                    ),
                )
                wrong = replace(value, review_operation_id=other.command.operation_id)
                rejected = await transaction.proposal_reviews.activate_config(
                    prepare_config_epoch_activation(wrong), authority
                )
                assert isinstance(rejected, RepositoryActivationAuthorityConflict)
                assert await transaction.proposal_reviews.load_active(SCOPE) is None
                applied = await transaction.proposal_reviews.activate_config(
                    prepare_config_epoch_activation(value), authority
                )
                assert isinstance(applied, ConfigEpochActivationApplied)
                await transaction.commit()

            async def no_fresh_authority(*_args: object) -> bool:
                raise AssertionError("retained operation reached fresh authority")

            with monkeypatch.context() as patch:
                patch.setattr(
                    proposal_review_repository._PostgresProposalReviewRepository,
                    "_activation_authority_is_current",
                    no_fresh_authority,
                )
                async with PostgresProposalReviewUnitOfWork(runtime) as transaction:
                    duplicate = await transaction.proposal_reviews.activate_config(
                        prepare_config_epoch_activation(value), authority
                    )
                    assert isinstance(duplicate, ConfigEpochActivationDuplicate)
                    assert duplicate.record == applied.record
                    for changed in (
                        wrong,
                        replace(value, activation_version=1, review_operation_id=None),
                    ):
                        conflict = await transaction.proposal_reviews.activate_config(
                            prepare_config_epoch_activation(changed), authority
                        )
                        assert isinstance(conflict, ConfigEpochActivationOperationConflict)
                    for retained in receipts:
                        replay = await transaction.proposal_reviews.resolve_operation(
                            retained.command
                        )
                        assert isinstance(replay, ProposalReviewDuplicate)
                        assert replay.record == retained
            assert await _counts(admin) == (2, 3, 1)
        finally:
            await admin.dispose()
            await runtime.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("login", ["mona-cat_octo", "octo_admin", "a" * 30 + "_" + "b" * 8])
def test_a_managed_reviewer_login_is_retained_and_activates(
    runtime_postgres_database_url: str, login: str
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        draft = _review(target=_draft("managed-login"))
        try:
            attestation = _attestation(
                draft, issued_at=await database_time(engine) - timedelta(seconds=1)
            )
            attestation = replace(
                attestation,
                reviewer=replace(
                    attestation.reviewer, evidence=GitHubReviewerEvidence(42, login, "maintain")
                ),
            )
            await _insert_pending(engine, attestation)
            created = await _accept(engine, draft, attestation)
            assert isinstance(created, ProposalReviewCreated)
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                replay = await transaction.proposal_reviews.resolve_operation(draft.command)
            assert isinstance(replay, ProposalReviewDuplicate)
            assert replay.record == created.record
            assert replay.record.attestation.reviewer.evidence.login == login
            activated = await _activate(engine, replay.record, await database_time(engine))
            assert isinstance(activated, ConfigEpochActivationApplied)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_the_database_and_the_domain_admit_the_same_reviewer_logins(
    postgres_database_url: str,
) -> None:
    logins = (
        *("m", "mona-cat", "mona-cat_octo", "octo_admin", "m_abc", "a" * 39),
        *("a" * 30 + "_" + "b" * 8, "", "not/canonical", "-mona", "mona-", "_octo", "mona_"),
        *("mona-_octo", "mona_oc", "mona_octocorps", "mona_cat_octo", "mona-cat_octo\n"),
    )

    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                pattern = await connection.scalar(
                    text(
                        "SELECT substring(pg_get_constraintdef(oid) "
                        "FROM 'reviewer_login[^~]*~ ''([^'']+)''') FROM pg_constraint "
                        "WHERE conname = 'ck_workflow_proposal_reviews_attestation_identity'"
                    )
                )
                assert type(pattern) is str
                for login in logins:
                    admitted = await connection.scalar(
                        text("SELECT CAST(:login AS text) ~ CAST(:pattern AS text)"),
                        {"login": login, "pattern": pattern},
                    )
                    assert admitted is is_github_login(login), login
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_concurrent_callbacks_consume_one_attestation_at_most_once(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        review = _review(target=_draft("one-use-callback"))
        first_engine = create_postgres_engine(runtime_postgres_database_url)
        second_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        barrier = asyncio.Barrier(2)

        async def accept(engine: AsyncEngine) -> object:
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                await barrier.wait()
                result = await transaction.proposal_reviews.accept(
                    _prepare(
                        review,
                        attestation=attestation,
                        occurred_at="2026-07-19T10:00:45.000Z",
                    )
                )
                await transaction.commit()
                return result

        try:
            attestation = await _register_attestation(first_engine, review)
            results = await asyncio.gather(accept(first_engine), accept(second_engine))
            assert sum(isinstance(item, ProposalReviewCreated) for item in results) == 1
            assert sum(isinstance(item, ProposalReviewAttestationConflict) for item in results) == 1
            assert await _counts(admin_engine) == (1, 1, 1)
        finally:
            await admin_engine.dispose()
            await second_engine.dispose()
            await first_engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("expired", [False, True], ids=("live", "expired"))
def test_expired_reviewer_transaction_is_neither_pending_nor_consumable(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    expired: bool,
) -> None:
    async def scenario() -> None:
        review = _review(target=_draft("transaction-expiry"))
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        try:
            now = await database_time(admin)
            attestation = _attestation(
                review, issued_at=now - timedelta(minutes=5 if expired else 4)
            )
            await _insert_pending(runtime, attestation)
            async with PostgresProposalReviewUnitOfWork(runtime) as transaction:
                pending = await transaction.proposal_reviews.attestation_is_pending(
                    attestation.transaction
                )
            result = await _accept(runtime, review, attestation)
            assert pending is not expired
            assert isinstance(
                result, ProposalReviewAttestationConflict if expired else ProposalReviewCreated
            )
            assert await _counts(admin) == ((0, 0, 0) if expired else (1, 1, 1))
        finally:
            await admin.dispose()
            await runtime.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("age", "session_shift", "registered"),
    [
        (timedelta(minutes=4), timedelta(), True),
        (timedelta(minutes=5), timedelta(), False),
        (timedelta(minutes=-1), timedelta(), False),
        (timedelta(minutes=4), timedelta(minutes=-20), False),
        (timedelta(minutes=4), timedelta(minutes=20), False),
    ],
    ids=("live", "expired", "not-yet-issued", "session-expired", "session-not-yet-issued"),
)
def test_reviewer_transaction_is_registered_only_within_its_interval_and_session(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    age: timedelta,
    session_shift: timedelta,
    registered: bool,
) -> None:
    async def scenario() -> None:
        review = _review(target=_draft("registration-interval"))
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        try:
            await _ensure_control_plane_session(runtime)
            await _shift_control_plane_session(admin, session_shift)
            attestation = _attestation(review, issued_at=await database_time(admin) - age)
            async with PostgresProposalReviewUnitOfWork(runtime) as transaction:
                registration = await transaction.proposal_reviews.register_attestation(
                    attestation.transaction
                )
                await transaction.commit()
            assert isinstance(
                registration,
                RepositoryAttestationRegistered
                if registered
                else RepositoryAttestationRegistrationRejected,
            )
        finally:
            await admin.dispose()
            await runtime.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("session_shift", "admitted"),
    [(timedelta(), True), (timedelta(minutes=-20), False), (timedelta(minutes=20), False)],
    ids=("current", "expired", "not-yet-issued"),
)
def test_reviewer_transaction_is_consumed_only_by_a_current_session(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    session_shift: timedelta,
    admitted: bool,
) -> None:
    async def scenario() -> None:
        review = _review(target=_draft("session-interval"))
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        try:
            issued_at = await database_time(admin) - timedelta(minutes=1)
            attestation = _attestation(review, issued_at=issued_at)
            await _insert_pending(runtime, attestation)
            await _shift_control_plane_session(admin, session_shift)
            result = await _accept(runtime, review, attestation)
            assert isinstance(
                result, ProposalReviewCreated if admitted else ProposalReviewAttestationConflict
            )
            assert await _counts(admin) == ((1, 1, 1) if admitted else (0, 0, 0))
        finally:
            await admin.dispose()
            await runtime.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("recheck_age", "admitted"),
    [(5, True), (30, False), (-30, False)],
    ids=("recent", "thirty-seconds-old", "not-yet-observed"),
)
def test_activation_admits_only_a_permission_recheck_younger_than_thirty_seconds(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    recheck_age: int,
    admitted: bool,
) -> None:
    async def scenario() -> None:
        review = _review(target=_draft("recheck-age"))
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        try:
            record = await _retain_review(runtime, review, age=timedelta(minutes=2))
            now = await database_time(admin)
            result = await _activate(runtime, record, now - timedelta(seconds=recheck_age))
            assert isinstance(
                result,
                ConfigEpochActivationApplied if admitted else RepositoryActivationAuthorityConflict,
            )
            async with PostgresProposalReviewUnitOfWork(runtime) as transaction:
                active = await transaction.proposal_reviews.load_active(SCOPE)
            assert (active is not None) is admitted
        finally:
            await admin.dispose()
            await runtime.dispose()

    asyncio.run(scenario())


def test_expired_receipt_is_retained_but_not_an_activation_candidate(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def consumed_in_time(*_args: object) -> bool:
        return True

    async def scenario() -> None:
        review = _review(target=_draft("receipt-expiry"))
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(
                    proposal_review_repository._PostgresProposalReviewRepository,
                    "_consume_attestation",
                    consumed_in_time,
                )
                record = await _retain_review(runtime, review, age=timedelta(minutes=5))
            async with PostgresProposalReviewUnitOfWork(runtime) as transaction:
                replay = await transaction.proposal_reviews.resolve_operation(review.command)
                candidate = await transaction.proposal_reviews.load_activation_candidate(
                    scope=SCOPE,
                    target_epoch_id=record.target_epoch_id,
                    proposal_manifest_id=record.command.expected_manifest_id,
                    review_operation_id=record.command.operation_id,
                )
            assert isinstance(replay, ProposalReviewDuplicate)
            assert replay.record == record
            assert candidate is None
        finally:
            await admin.dispose()
            await runtime.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("remaining", "admitted"),
    [(timedelta(microseconds=1), True), (timedelta(), False)],
    ids=("last-instant", "expired"),
)
def test_activation_rejects_a_receipt_that_expires_after_it_was_loaded(
    runtime_postgres_database_url: str,
    remaining: timedelta,
    admitted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        review = _review(target=_draft("receipt-expiry-race"))
        runtime = create_postgres_engine(runtime_postgres_database_url)
        try:
            record = await _retain_review(runtime, review, age=timedelta(minutes=4, seconds=40))
            decided_at = record.attestation.reviewer.expires_at - remaining

            async def decision_time(_repository: object) -> datetime:
                return decided_at

            monkeypatch.setattr(
                proposal_review_repository._PostgresProposalReviewRepository,
                "current_time",
                decision_time,
            )
            result = await _activate(runtime, record, decided_at - timedelta(seconds=5))
            assert isinstance(
                result,
                ConfigEpochActivationApplied if admitted else RepositoryActivationAuthorityConflict,
            )
        finally:
            await runtime.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["accept", "activate"])
def test_scope_lock_wait_does_not_extend_reviewer_authority(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    operation: str,
) -> None:
    async def scenario() -> None:
        review = _review(target=_draft("lock-wait-expiry"))
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        waiting: asyncio.Task[object] | None = None
        try:
            async with admin.connect() as blocker:
                if operation == "accept":
                    issued_at = await database_time(admin) - timedelta(minutes=4, seconds=56)
                    attestation = _attestation(review, issued_at=issued_at)
                    await _insert_pending(runtime, attestation)
                    deadline = attestation.transaction.binding.expires_at
                    pending = _accept(runtime, review, attestation)
                else:
                    record = await _retain_review(runtime, review, age=timedelta(minutes=2))
                    rechecked_at = await database_time(admin) - timedelta(seconds=26)
                    deadline = rechecked_at + timedelta(seconds=30)
                    pending = _activate(runtime, record, rechecked_at)
                await lock_repository_scope(blocker, SCOPE)
                holder = await blocker.scalar(select(func.pg_backend_pid()))
                assert type(holder) is int
                waiting = asyncio.create_task(pending)
                try:
                    await wait_for_blocked_operation(admin, holder, waiting)
                    await wait_for_database_deadline(admin, deadline)
                finally:
                    await blocker.rollback()
                async with asyncio.timeout(5):
                    result = await waiting
            assert isinstance(
                result,
                ProposalReviewAttestationConflict
                if operation == "accept"
                else RepositoryActivationAuthorityConflict,
            )
            assert await _counts(admin) == ((0, 0, 0) if operation == "accept" else (1, 1, 1))
        finally:
            if waiting is not None and not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
            await admin.dispose()
            await runtime.dispose()

    asyncio.run(scenario())


def test_generic_audit_port_rejects_proposal_review_events(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        prepared = _prepare(
            _review(target=_draft("pair-owned")),
            occurred_at="2026-07-19T10:00:00.000Z",
        )
        try:
            with pytest.raises(PersistenceInvariantViolation, match="pair-owned"):
                async with PostgresUnitOfWork(engine) as transaction:
                    await transaction.audit_events.append(prepared._take_audit_event())
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_schema_attestation_rejects_a_disabled_immutability_trigger(
    postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                assert await proposal_review_v3_schema_matches_contract(connection)
                await connection.execute(
                    text(
                        "ALTER TABLE ci_coordinator.workflow_proposal_reviews "
                        "DISABLE TRIGGER tr_workflow_proposal_reviews_immutable"
                    )
                )
                assert not await proposal_review_v3_schema_matches_contract(connection)
                await connection.execute(
                    text(
                        "ALTER TABLE ci_coordinator.workflow_proposal_reviews "
                        "ENABLE TRIGGER tr_workflow_proposal_reviews_immutable"
                    )
                )
                assert await proposal_review_v3_schema_matches_contract(connection)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_attestation_registration_requires_a_live_exact_session(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        review = _review(target=_draft("session-bound-attestation"))
        try:
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                now = await transaction.proposal_reviews.current_time()
                attestation = _attestation(
                    review,
                    issued_at=now - timedelta(seconds=1),
                    observed_at=now,
                )
                rejected = await transaction.proposal_reviews.register_attestation(
                    attestation.transaction
                )
                assert isinstance(rejected, RepositoryAttestationRegistrationRejected)
                await transaction.rollback()

            await _ensure_control_plane_session(engine)
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                registered = await transaction.proposal_reviews.register_attestation(
                    attestation.transaction
                )
                assert isinstance(registered, RepositoryAttestationRegistered)
                assert await transaction.proposal_reviews.attestation_is_pending(
                    attestation.transaction
                )
                assert not await transaction.proposal_reviews.attestation_is_pending(
                    replace(attestation.transaction, transaction_digest=b"x" * 32)
                )
                await transaction.proposal_reviews.retire_attestation(
                    replace(attestation.transaction, transaction_digest=b"x" * 32)
                )
                assert await transaction.proposal_reviews.attestation_is_pending(
                    attestation.transaction
                )
                await transaction.proposal_reviews.retire_attestation(attestation.transaction)
                await transaction.proposal_reviews.retire_attestation(attestation.transaction)
                assert not await transaction.proposal_reviews.attestation_is_pending(
                    attestation.transaction
                )
                await transaction.commit()
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_attestation_registration_bounds_pending_work_per_session(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            await _ensure_control_plane_session(engine)
            base = _review(target=_draft("bounded-attestations"))
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                now = await transaction.proposal_reviews.current_time()
                results: list[object] = []
                for index in range(9):
                    review = replace(
                        base,
                        command=replace(base.command, operation_id=f"bounded-{index}"),
                    )
                    results.append(
                        await transaction.proposal_reviews.register_attestation(
                            _attestation(
                                review,
                                issued_at=now - timedelta(seconds=1),
                                observed_at=now,
                            ).transaction
                        )
                    )
                assert all(
                    isinstance(item, RepositoryAttestationRegistered) for item in results[:8]
                )
                assert isinstance(results[8], RepositoryAttestationCapacityExceeded)
                await transaction.commit()
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_attestation_capacity_locks_the_exact_session_row(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        probe_engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            await _ensure_control_plane_session(engine)
            review = _review(target=_draft("session-capacity-lock"))
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                now = await transaction.proposal_reviews.current_time()
                registration = await transaction.proposal_reviews.register_attestation(
                    _attestation(
                        review,
                        issued_at=now - timedelta(seconds=1),
                        observed_at=now,
                    ).transaction
                )
                assert isinstance(registration, RepositoryAttestationRegistered)

                async with probe_engine.begin() as probe:
                    await probe.execute(text("SET LOCAL lock_timeout = '100ms'"))
                    with pytest.raises(DBAPIError) as blocked:
                        await probe.execute(
                            select(control_plane_sessions.c.handle_digest)
                            .where(control_plane_sessions.c.handle_digest == _SESSION_DIGEST)
                            .with_for_update(of=control_plane_sessions)
                        )
                    assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"
                await transaction.rollback()
        finally:
            await engine.dispose()
            await probe_engine.dispose()

    asyncio.run(scenario())


def test_lock_time_baseline_check_rejects_an_aba_pointer(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        first = _draft("first")
        second = _draft("second")
        target = _draft("target")
        stale = ActiveConfigEpoch(SCOPE, first.epoch_id, 1)
        review = _review(target=target, base=first, expected_active=stale)
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(runtime_engine) as transaction:
                await transaction.config_epochs.register(first)
                await transaction.config_epochs.register(second)
                for command in (
                    _activation(first.epoch_id, None, "activate-first"),
                    _activation(second.epoch_id, 1, "activate-second"),
                    _activation(first.epoch_id, 2, "reactivate-first"),
                ):
                    assert isinstance(
                        await transaction.config_epochs.activate(
                            prepare_config_epoch_activation(command)
                        ),
                        ConfigEpochActivationApplied,
                    )
                await transaction.commit()

            attestation = await _register_attestation(runtime_engine, review)
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                result = await transaction.proposal_reviews.accept(
                    _prepare(
                        review,
                        attestation=attestation,
                        occurred_at="2026-07-19T10:02:00.000Z",
                    )
                )
                await transaction.rollback()
            assert isinstance(result, ProposalReviewBaselineConflict)
            assert result.active == ActiveConfigEpoch(SCOPE, first.epoch_id, 3)
            reviews, events, epochs = await _counts(admin_engine)
            assert reviews == 0
            assert events == 3
            assert epochs == 2
        finally:
            await admin_engine.dispose()
            await runtime_engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("reenter_reviewed_base", [False, True], ids=("different", "aba"))
def test_activation_receipt_cannot_authorize_a_changed_baseline(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    reenter_reviewed_base: bool,
) -> None:
    async def scenario() -> None:
        reviewed_base = _draft("activation-reviewed-base")
        intervening = _draft("activation-intervening")
        target = _draft("activation-target")
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            async with PostgresConfigEpochUnitOfWork(runtime_engine) as transaction:
                for draft in (reviewed_base, intervening):
                    await transaction.config_epochs.register(draft)
                applied = await transaction.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _activation(reviewed_base.epoch_id, None, "activate-reviewed-base")
                    )
                )
                assert isinstance(applied, ConfigEpochActivationApplied)
                await transaction.commit()

            review = _review(
                target=target,
                base=reviewed_base,
                expected_active=ActiveConfigEpoch(SCOPE, reviewed_base.epoch_id, 1),
            )
            attestation = await _register_attestation(runtime_engine, review)
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                accepted = await transaction.proposal_reviews.accept(
                    _prepare(
                        review,
                        attestation=attestation,
                        occurred_at="2026-09-02T10:00:00.000Z",
                    )
                )
                assert isinstance(accepted, ProposalReviewCreated)
                await transaction.commit()

            async with PostgresConfigEpochUnitOfWork(runtime_engine) as transaction:
                changed = await transaction.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _activation(intervening.epoch_id, 1, "activate-intervening")
                    )
                )
                assert isinstance(changed, ConfigEpochActivationApplied)
                if reenter_reviewed_base:
                    changed = await transaction.config_epochs.activate(
                        prepare_config_epoch_activation(
                            _activation(reviewed_base.epoch_id, 2, "reactivate-reviewed-base")
                        )
                    )
                    assert isinstance(changed, ConfigEpochActivationApplied)
                await transaction.commit()

            expected_revision = 3 if reenter_reviewed_base else 2
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                observed_at = await transaction.proposal_reviews.current_time()
                authority = RepositoryActivationAuthority(
                    review=accepted.record,
                    rechecked=accepted.record.attestation.reviewer.evidence,
                    rechecked_at=observed_at,
                )
                command = ConfigEpochActivationCommand(
                    scope=SCOPE,
                    target_epoch_id=target.epoch_id,
                    expected_revision=expected_revision,
                    operation_id=f"activate-stale-review-{expected_revision}",
                    actor=_ACTOR,
                    occurred_at="2026-09-02T10:00:01.000Z",
                    proposal_manifest_id=review.command.expected_manifest_id,
                    activation_version=2,
                    review_operation_id=review.command.operation_id,
                    authority_evidence_hash=authority.evidence_hash,
                    authority_observed_at=(
                        observed_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                    ),
                )
                rejected = await transaction.proposal_reviews.activate_config(
                    prepare_config_epoch_activation(command),
                    authority,
                )
                assert isinstance(rejected, RepositoryActivationAuthorityConflict)
                active = await transaction.proposal_reviews.load_active(SCOPE)
                assert active is not None
                assert active.active.revision == expected_revision
                assert active.active.epoch_id == (
                    reviewed_base.epoch_id if reenter_reviewed_base else intervening.epoch_id
                )
                await transaction.commit()

            assert await _counts(admin_engine) == (
                1,
                4 if reenter_reviewed_base else 3,
                3,
            )
        finally:
            await admin_engine.dispose()
            await runtime_engine.dispose()

    asyncio.run(scenario())


def test_reviewed_policy_replaces_an_active_epoch_that_admission_now_rejects(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        retired = _draft("retired")
        target = _draft("replacement")
        retired_pointer = ActiveConfigEpoch(SCOPE, retired.epoch_id, 1)
        review = ProposalReviewDraft(
            command=replace(_review(target=target).command, expected_active=retired_pointer),
            provider_revision="b" * 40,
            inventory_digest="c" * 64,
            proposal_digest="d" * 64,
            target=target,
            semantic_diff=replace_inadmissible_policy(retired_pointer, target),
        )
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)

        async def accept(draft: ProposalReviewDraft) -> object:
            attestation = await _register_attestation(runtime_engine, draft)
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                result = await transaction.proposal_reviews.accept(
                    _prepare(
                        draft,
                        attestation=attestation,
                        occurred_at="2026-07-19T10:02:00.000Z",
                    )
                )
                await transaction.commit()
                return result

        try:
            async with PostgresConfigEpochUnitOfWork(runtime_engine) as epochs:
                await epochs.config_epochs.register(retired)
                applied = await epochs.config_epochs.activate(
                    prepare_config_epoch_activation(
                        _activation(retired.epoch_id, None, "activate-retired")
                    )
                )
                assert isinstance(applied, ConfigEpochActivationApplied)
                await epochs.commit()
            async with admin_engine.begin() as connection:
                await connection.execute(text("SET LOCAL session_replication_role = replica"))
                await connection.execute(
                    text(
                        "UPDATE ci_coordinator.config_epochs "
                        "SET document_profile_id = 'superseded-profile/v0'"
                    )
                )

            store = TransactionalConfigEpochStore(
                lambda: PostgresConfigEpochUnitOfWork(runtime_engine)
            )
            with pytest.raises(ConfigEpochInadmissible):
                await store.load_active(SCOPE)
            with pytest.raises(ConfigEpochInadmissible):
                await store.load_epoch(SCOPE, retired.epoch_id)
            status = await store.read_status(SCOPE, after_epoch_id=None, limit=1)
            assert status.active == retired_pointer

            same_content = await accept(
                replace(
                    review,
                    command=replace(review.command, operation_id="review-same-content"),
                    target=retired,
                    semantic_diff=replace_inadmissible_policy(retired_pointer, retired),
                )
            )
            assert same_content == ProposalReviewEpochConflict(retired.epoch_id)
            moved_pointer = replace(retired_pointer, revision=2)
            moved = await accept(
                replace(
                    review,
                    command=replace(
                        review.command,
                        operation_id="review-moved-pointer",
                        expected_active=moved_pointer,
                    ),
                )
            )
            assert moved == ProposalReviewBaselineConflict(retired_pointer)

            accepted = await accept(review)
            assert isinstance(accepted, ProposalReviewCreated)
            assert accepted.record.semantic_diff.changed_pointers == ("",)
            assert accepted.record.semantic_diff.base_epoch_id == retired.epoch_id

            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                assert await transaction.proposal_reviews.load_active(
                    SCOPE
                ) == InadmissibleActiveConfigEpoch(retired_pointer)
                observed_at = await transaction.proposal_reviews.current_time()
                authority = RepositoryActivationAuthority(
                    review=accepted.record,
                    rechecked=accepted.record.attestation.reviewer.evidence,
                    rechecked_at=observed_at,
                )
                replaced = await transaction.proposal_reviews.activate_config(
                    prepare_config_epoch_activation(
                        replace(
                            _activation(target.epoch_id, 1, "activate-replacement"),
                            proposal_manifest_id=review.command.expected_manifest_id,
                            activation_version=2,
                            review_operation_id=review.command.operation_id,
                            authority_evidence_hash=authority.evidence_hash,
                            authority_observed_at=(
                                observed_at.isoformat(timespec="milliseconds").replace(
                                    "+00:00", "Z"
                                )
                            ),
                        )
                    ),
                    authority,
                )
                assert isinstance(replaced, ConfigEpochActivationApplied)
                await transaction.commit()

            snapshot = await store.load_active(SCOPE)
            assert snapshot is not None
            assert snapshot.active == ActiveConfigEpoch(SCOPE, target.epoch_id, 2)
            assert snapshot.draft == target
        finally:
            await admin_engine.dispose()
            await runtime_engine.dispose()

    asyncio.run(scenario())


def test_audit_conflict_rolls_back_new_epoch_and_review(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        target = _draft("target")
        review = _review(target=target)
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            attestation = await _register_attestation(runtime_engine, review)
            orphan = _prepare(
                review,
                attestation=attestation,
                occurred_at="2026-07-19T10:03:00.000Z",
            )
            async with runtime_engine.begin() as connection:
                repository = _PostgresAuditEventRepository(
                    connection,
                    lambda: None,
                    lambda: None,
                )
                appended = await repository._append_pair_owned(
                    orphan._take_audit_event(),
                    SCOPE,
                )
                assert isinstance(appended, AuditAppendAppended)

            with pytest.raises(
                PersistenceInvariantViolation,
                match="audit idempotency is inconsistent",
            ):
                async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                    await transaction.proposal_reviews.accept(
                        _prepare(
                            review,
                            attestation=attestation,
                            occurred_at="2026-07-19T10:03:00.000Z",
                        )
                    )
            assert await _counts(admin_engine) == (0, 1, 0)
        finally:
            await admin_engine.dispose()
            await runtime_engine.dispose()

    asyncio.run(scenario())


def test_review_row_failure_rolls_back_epoch_and_audit(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = proposal_review_repository._record_to_row

    def invalid_review_row(record: ProposalReviewRecord) -> dict[str, object]:
        row = original(record)
        row["changed_pointer_count"] = -1
        return row

    monkeypatch.setattr(proposal_review_repository, "_record_to_row", invalid_review_row)

    async def scenario() -> None:
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            review = _review(target=_draft("invalid-review-row"))
            attestation = await _register_attestation(runtime_engine, review)
            with pytest.raises(StoreUnavailable, match="registration failed"):
                async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                    await transaction.proposal_reviews.accept(
                        _prepare(
                            review,
                            attestation=attestation,
                            occurred_at="2026-07-19T10:03:30.000Z",
                        )
                    )
            assert await _counts(admin_engine) == (0, 0, 0)
        finally:
            await admin_engine.dispose()
            await runtime_engine.dispose()

    asyncio.run(scenario())


def test_declared_capability_without_runtime_grants_fails_closed(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        admin_engine = create_postgres_engine(postgres_database_url)
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            async with admin_engine.begin() as connection:
                await connection.execute(
                    text(
                        "REVOKE SELECT, INSERT ON "
                        f"ci_coordinator.workflow_proposal_reviews FROM {RUNTIME_ROLE}"
                    )
                )
            with pytest.raises(DatabaseCapabilityUnavailable, match="runtime database principal"):
                async with PostgresProposalReviewUnitOfWork(runtime_engine):
                    pass
            async with admin_engine.begin() as connection:
                await connection.execute(
                    text(
                        "GRANT SELECT, INSERT ON "
                        f"ci_coordinator.workflow_proposal_reviews TO {RUNTIME_ROLE}"
                    )
                )
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                await transaction.rollback()
        finally:
            await runtime_engine.dispose()
            await admin_engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "statement",
    (
        (
            "UPDATE ci_coordinator.workflow_proposal_reviews "
            "SET provider_revision = '0000000000000000000000000000000000000000'"
        ),
        "DELETE FROM ci_coordinator.workflow_proposal_reviews",
    ),
    ids=["update", "delete"],
)
def test_runtime_principal_cannot_mutate_retained_review(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    statement: str,
) -> None:
    async def scenario() -> None:
        runtime_engine = create_postgres_engine(runtime_postgres_database_url)
        admin_engine = create_postgres_engine(postgres_database_url)
        try:
            review = _review(target=_draft("immutable-review"))
            attestation = await _register_attestation(runtime_engine, review)
            async with PostgresProposalReviewUnitOfWork(runtime_engine) as transaction:
                await transaction.proposal_reviews.accept(
                    _prepare(
                        review,
                        attestation=attestation,
                        occurred_at="2026-07-19T10:03:45.000Z",
                    )
                )
                await transaction.commit()
            async with runtime_engine.connect() as connection:
                direct_transaction = await connection.begin()
                try:
                    with pytest.raises(DBAPIError, match="permission denied"):
                        await connection.execute(text(statement))
                finally:
                    await direct_transaction.rollback()
            assert await _counts(admin_engine) == (1, 1, 1)
        finally:
            await admin_engine.dispose()
            await runtime_engine.dispose()

    asyncio.run(scenario())


def test_bootstrap_downgrade_preserves_retained_reviews(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
) -> None:
    async def retain_review() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            review = _review(target=_draft("retained"))
            attestation = await _register_attestation(engine, review)
            async with PostgresProposalReviewUnitOfWork(engine) as transaction:
                result = await transaction.proposal_reviews.accept(
                    _prepare(
                        review,
                        attestation=attestation,
                        occurred_at="2026-07-19T10:04:00.000Z",
                    )
                )
                assert isinstance(result, ProposalReviewCreated)
                await transaction.commit()
        finally:
            await engine.dispose()

    asyncio.run(retain_review())
    with pytest.raises(
        RuntimeError,
        match="requires forward repair or admitted restore",
    ):
        alembic_command.downgrade(
            alembic_config(postgres_database_url),
            "base",
        )

    async def assert_retained() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            assert await _counts(engine) == (1, 1, 1)
        finally:
            await engine.dispose()

    asyncio.run(assert_retained())


def _review(
    *,
    target: ValidatedEpochDraft,
    base: ValidatedEpochDraft | None = None,
    expected_active: ActiveConfigEpoch | None = None,
) -> ProposalReviewDraft:
    return ProposalReviewDraft(
        command=ProposalReviewCommand(
            scope=SCOPE,
            operation_id="review-operation",
            expected_manifest_id="proposal:" + "a" * 32,
            expected_active=expected_active,
            actor=_ACTOR,
        ),
        provider_revision="b" * 40,
        inventory_digest="c" * 64,
        proposal_digest="d" * 64,
        target=target,
        semantic_diff=compare_policy_drafts(base, target),
    )


def _draft(name: str) -> ValidatedEpochDraft:
    result = admit_policy_document(
        canonical_json(
            {
                "schemaVersion": "ci-repository-policy/v1",
                "repository": {
                    "installationId": SCOPE.installation_id,
                    "repositoryId": SCOPE.repository_id,
                    "owner": "example",
                    "name": "repo",
                    "defaultBranch": "master",
                    "rules": [
                        {
                            "name": name,
                            "on": {"event": "push", "branches": ["master"]},
                            "mode": "observe",
                            "expectedSignals": [
                                {
                                    "kind": "workflow",
                                    "name": name,
                                    "workflowFile": ".github/workflows/ci.yml",
                                    "source": "native",
                                    "requiredConclusion": "success",
                                    "required": True,
                                }
                            ],
                            "omittedSignals": [],
                        }
                    ],
                    "dynamicCi": None,
                },
            }
        ),
        "json",
    )
    assert isinstance(result, ValidatedEpochDraft)
    return result


def _prepare(
    draft: ProposalReviewDraft,
    *,
    occurred_at: str,
    attestation: RepositoryAttestationEvidence | None = None,
) -> PreparedProposalReview:
    return _prepare_proposal_review(
        draft,
        attestation=_attestation(draft) if attestation is None else attestation,
        occurred_at=occurred_at,
    )


def _attestation(
    draft: ProposalReviewDraft,
    *,
    issued_at: datetime | None = None,
    observed_at: datetime | None = None,
) -> RepositoryAttestationEvidence:
    issued = issued_at or datetime(2026, 7, 19, 10, tzinfo=UTC)
    observed = observed_at or issued
    expires_at = issued + timedelta(minutes=5)
    command = draft.command
    active = command.expected_active
    return RepositoryAttestationEvidence(
        RepositoryAttestationTransaction(
            transaction_digest=sha256(f"{command.actor}\0{command.operation_id}".encode()).digest(),
            binding=ReviewerStepUpBinding(
                session_handle_digest=_SESSION_DIGEST,
                initiating_actor=command.actor,
                scope=command.scope,
                operation_id=command.operation_id,
                proposal_manifest_id=command.expected_manifest_id,
                revision=draft.provider_revision,
                proposal_digest=draft.proposal_digest,
                expected_active_epoch_id=None if active is None else active.epoch_id,
                expected_active_revision=None if active is None else active.revision,
                authority_profile_digest=_PROFILE_DIGEST,
                issued_at=issued,
                expires_at=expires_at,
            ),
        ),
        GitHubReviewerPrincipal(
            evidence=GitHubReviewerEvidence(42, "reviewer", "maintain"),
            observed_at=observed,
            expires_at=expires_at,
        ),
    )


async def _register_attestation(
    engine: AsyncEngine,
    draft: ProposalReviewDraft,
    *,
    unit_of_work_type: type[PostgresProposalReviewUnitOfWork] = PostgresProposalReviewUnitOfWork,
) -> RepositoryAttestationEvidence:
    await _ensure_control_plane_session(engine, actor=draft.command.actor)
    async with unit_of_work_type(engine) as transaction:
        observed_at = await transaction.proposal_reviews.current_time()
        attestation = _attestation(
            draft,
            issued_at=observed_at - timedelta(seconds=1),
            observed_at=observed_at,
        )
        if draft.command.actor == _OTHER_ACTOR:
            attestation = replace(
                attestation,
                transaction=replace(
                    attestation.transaction,
                    binding=replace(
                        attestation.transaction.binding,
                        session_handle_digest=b"t" * 32,
                    ),
                ),
                reviewer=GitHubReviewerPrincipal(
                    evidence=GitHubReviewerEvidence(43, "other-reviewer", "admin"),
                    observed_at=attestation.reviewer.observed_at,
                    expires_at=attestation.reviewer.expires_at,
                ),
            )
        registration = await transaction.proposal_reviews.register_attestation(
            attestation.transaction
        )
        assert isinstance(registration, RepositoryAttestationRegistered)
        await transaction.commit()
    return attestation


async def _insert_pending(engine: AsyncEngine, attestation: RepositoryAttestationEvidence) -> None:
    """Store a transaction of any age; registration itself admits only a current one."""

    await _ensure_control_plane_session(engine)
    async with engine.begin() as connection:
        await connection.execute(
            insert(repository_attestation_transactions).values(
                proposal_review_repository._attestation_transaction_to_row(attestation.transaction)
            )
        )


async def _accept(
    engine: AsyncEngine,
    draft: ProposalReviewDraft,
    attestation: RepositoryAttestationEvidence,
) -> object:
    async with PostgresProposalReviewUnitOfWork(engine) as transaction:
        result = await transaction.proposal_reviews.accept(
            _prepare(draft, attestation=attestation, occurred_at="2026-07-19T10:05:00.000Z")
        )
        await transaction.commit()
    return result


async def _retain_review(
    engine: AsyncEngine,
    draft: ProposalReviewDraft,
    *,
    age: timedelta,
) -> ProposalReviewRecord:
    attestation = _attestation(draft, issued_at=await database_time(engine) - age)
    await _insert_pending(engine, attestation)
    result = await _accept(engine, draft, attestation)
    assert isinstance(result, ProposalReviewCreated)
    return result.record


async def _activate(
    engine: AsyncEngine,
    record: ProposalReviewRecord,
    rechecked_at: datetime,
) -> object:
    authority = RepositoryActivationAuthority(
        record, record.attestation.reviewer.evidence, rechecked_at
    )
    command = replace(
        _activation(record.target_epoch_id, None, "activate-reviewed"),
        activation_version=2,
        review_operation_id=record.command.operation_id,
        proposal_manifest_id=record.command.expected_manifest_id,
        authority_evidence_hash=authority.evidence_hash,
        authority_observed_at=authority.rechecked_at.isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        ),
    )
    async with PostgresProposalReviewUnitOfWork(engine) as transaction:
        result = await transaction.proposal_reviews.activate_config(
            prepare_config_epoch_activation(command), authority
        )
        await transaction.commit()
    return result


async def _ensure_control_plane_session(engine: AsyncEngine, *, actor: str = _ACTOR) -> None:
    if actor not in {_ACTOR, _OTHER_ACTOR}:
        raise ValueError("test session actor is not admitted")
    digest = _SESSION_DIGEST if actor == _ACTOR else b"t" * 32
    store = PostgresControlPlaneSessionStore(engine)
    if await store.load(digest) is not None:
        return
    now = await store.current_time()
    await store.replace(
        previous_handle_digest=None,
        record=ControlPlaneSessionRecord(
            handle_digest=digest,
            issuer=_ISSUER,
            subject=_SUBJECT if actor == _ACTOR else "other-reviewer",
            keycloak_session_id="proposal-review-session",
            actor_id=actor,
            roles=frozenset(("configure",)),
            authority_profile_digest=_PROFILE_DIGEST,
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=10),
            display=DisplayMetadata("proposal-reviewer", "Proposal Reviewer"),
        ),
    )


async def _shift_control_plane_session(engine: AsyncEngine, shift: timedelta) -> None:
    async with engine.begin() as connection:
        await connection.execute(text("SET LOCAL session_replication_role = replica"))
        moved = await connection.execute(
            update(control_plane_sessions)
            .where(control_plane_sessions.c.handle_digest == _SESSION_DIGEST)
            .values(
                issued_at=control_plane_sessions.c.issued_at + shift,
                expires_at=control_plane_sessions.c.expires_at + shift,
            )
        )
        assert moved.rowcount == 1


def _activation(
    target_epoch_id: str,
    expected_revision: int | None,
    operation_id: str,
) -> ConfigEpochActivationCommand:
    return ConfigEpochActivationCommand(
        scope=SCOPE,
        target_epoch_id=target_epoch_id,
        expected_revision=expected_revision,
        operation_id=operation_id,
        actor=_ACTOR,
        occurred_at="2026-07-19T09:00:00.000Z",
        proposal_manifest_id="proposal:" + "f" * 32,
        authority_evidence_hash="a" * 64,
        authority_observed_at="2026-07-19T09:00:00.000Z",
    )


async def _counts(engine: AsyncEngine) -> tuple[int, int, int]:
    async with engine.connect() as connection:
        first, second, third = [
            await connection.scalar(select(func.count()).select_from(table))
            for table in (workflow_proposal_reviews, audit_events, config_epochs)
        ]
    if first is None or second is None or third is None:
        raise AssertionError("count aggregate unexpectedly returned null")
    return first, second, third

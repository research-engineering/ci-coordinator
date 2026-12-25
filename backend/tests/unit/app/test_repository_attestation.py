from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import cast

import pytest
from control_plane_http_support import NOW, human_principal
from repository_activation_support import REVIEWER, SCOPE, completed_discovery, review_record

from ci_coordinator.app.repository_attestation import (
    RepositoryAttestationService,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.config_epochs import ActiveConfigEpoch, ActiveConfigEpochSnapshot
from ci_coordinator.control_plane_identity import (
    ControlPlaneIdentityCrypto,
    GitHubReviewerEvidence,
    GitHubReviewerPrincipal,
    KeycloakHumanPrincipal,
)
from ci_coordinator.kernel import FixedClock
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable
from ci_coordinator.proposal_review import (
    GitHubReviewerForbidden,
    GitHubReviewerRejected,
    GitHubReviewerUnavailable,
    PreparedProposalReview,
    ProposalReviewAttestationConflict,
    ProposalReviewCommand,
    ProposalReviewCreated,
    ProposalReviewDuplicate,
    ProposalReviewOperationConflict,
    ProposalReviewRecord,
    ProposalReviewResolution,
    ProposalReviewStore,
    ProposalReviewWriteResult,
    RepositoryAttestationCapacityExceeded,
    RepositoryAttestationRegistered,
    RepositoryAttestationRegistration,
    RepositoryAttestationTransaction,
)
from ci_coordinator.workflow_discovery import (
    ProposalManifest,
    WorkflowDiscoveryCompleted,
    WorkflowDiscoveryForbidden,
    WorkflowDiscoveryOutcome,
    WorkflowDiscoveryUnavailable,
)

_PRINCIPAL = human_principal()
_PROFILE = _PRINCIPAL.authority_profile_digest


class _Entropy:
    def __init__(self) -> None:
        self._value = 0

    def __call__(self, size: int) -> bytes:
        self._value += 1
        return bytes([self._value]) * size


@dataclass
class _Authorizer:
    allowed: bool = True
    failure: Exception | None = None
    calls: list[tuple[str, RepositoryScope]] = field(default_factory=list)

    async def allows_scope(self, *, actor: str, scope: RepositoryScope) -> bool:
        self.calls.append((actor, scope))
        if self.failure is not None:
            raise self.failure
        return self.allowed


@dataclass
class _Provider:
    exchange_result: GitHubReviewerEvidence | Exception = REVIEWER
    on_exchange: Callable[[], None] | None = None
    state: str | None = None
    authorization_calls: list[tuple[str, str]] = field(default_factory=list)
    exchange_calls: list[tuple[str, str, RepositoryScope]] = field(default_factory=list)

    def authorization_url(self, *, state: str, code_challenge: str) -> str:
        self.state = state
        self.authorization_calls.append((state, code_challenge))
        return f"https://github.com/login/oauth/authorize?state={state}"

    async def exchange_and_resolve(
        self,
        *,
        code: str,
        code_verifier: str,
        scope: RepositoryScope,
    ) -> GitHubReviewerEvidence:
        self.exchange_calls.append((code, code_verifier, scope))
        if self.on_exchange is not None:
            self.on_exchange()
        if isinstance(self.exchange_result, Exception):
            raise self.exchange_result
        return self.exchange_result


@dataclass
class _Discovery:
    outcome: WorkflowDiscoveryOutcome
    calls: list[tuple[str, RepositoryScope, str | None]] = field(default_factory=list)

    async def __call__(
        self,
        *,
        actor: str,
        scope: RepositoryScope,
        revision: str | None,
    ) -> WorkflowDiscoveryOutcome:
        self.calls.append((actor, scope, revision))
        return self.outcome


@dataclass
class _Store:
    now: datetime = NOW
    registration: RepositoryAttestationRegistration = field(
        default_factory=RepositoryAttestationRegistered
    )
    resolution: ProposalReviewResolution = None
    active: ActiveConfigEpochSnapshot | None = None
    pending: RepositoryAttestationTransaction | None = None
    calls: list[object] = field(default_factory=list)

    async def current_time(self) -> datetime:
        self.calls.append("current_time")
        return self.now

    async def register_attestation(
        self,
        transaction: RepositoryAttestationTransaction,
    ) -> RepositoryAttestationRegistration:
        self.calls.append(("register", transaction))
        if isinstance(self.registration, RepositoryAttestationRegistered):
            self.pending = transaction
        return self.registration

    async def attestation_is_pending(
        self,
        transaction: RepositoryAttestationTransaction,
    ) -> bool:
        self.calls.append(("pending", transaction))
        return self.pending == transaction

    async def retire_attestation(self, transaction: RepositoryAttestationTransaction) -> None:
        self.calls.append(("retire", transaction))
        if self.pending == transaction:
            self.pending = None

    async def resolve_operation(
        self,
        command: ProposalReviewCommand,
    ) -> ProposalReviewResolution:
        self.calls.append(("resolve", command))
        return self.resolution

    async def load_active(self, scope: RepositoryScope) -> ActiveConfigEpochSnapshot | None:
        self.calls.append(("active", scope))
        return self.active

    async def accept(self, prepared: PreparedProposalReview) -> ProposalReviewWriteResult:
        self.calls.append(("accept", prepared))
        if self.pending != prepared.attestation.transaction:
            return ProposalReviewAttestationConflict()
        self.pending = None
        record = ProposalReviewRecord.from_draft(
            prepared.draft,
            attestation=prepared.attestation,
            audit_event_id="audit_" + "5" * 32,
            audit_input_hash=prepared.audit_input_hash,
        )
        return ProposalReviewCreated(record, epoch_created=True)


def test_unknown_legacy_start_stops_before_baseline_provider_clock_or_pending() -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    discovery = _Discovery(completed)
    command = _command(completed)
    outcome = asyncio.run(
        _service(store, provider, discovery).start(
            principal=_PRINCIPAL, command=command, legacy_replay_only=True
        )
    )
    assert outcome.state == "legacy_new_operation_unsupported"
    assert store.calls == [("resolve", command)]
    assert discovery.calls == []
    assert store.pending is None


@pytest.mark.parametrize("legacy", [False, True])
def test_retained_start_replays_before_clock_provider_and_pending(legacy: bool) -> None:
    completed = completed_discovery()
    record = review_record(completed, actor=_PRINCIPAL.actor_id)
    assert record.command.actor == _PRINCIPAL.actor_id
    assert record.attestation.transaction.binding.initiating_actor == record.command.actor
    store = _Store(
        resolution=ProposalReviewDuplicate(record), now=record.attestation.reviewer.expires_at
    )
    provider = _Provider()
    discovery = _Discovery(completed)
    outcome = asyncio.run(
        _service(store, provider, discovery).start(
            principal=_PRINCIPAL,
            command=record.command,
            legacy_replay_only=legacy,
        )
    )
    assert outcome.state == "already_reviewed"
    assert store.calls == [("resolve", record.command)]
    assert discovery.calls == []
    assert store.pending is None
    assert provider.authorization_calls == []
    assert provider.exchange_calls == []


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "retained", ["none", "baseline-conflict", "duplicate", "operation-conflict"]
)
def test_forbidden_scope_start_reads_nothing_about_the_repository(
    legacy: bool, retained: str
) -> None:
    completed = completed_discovery()
    record = review_record(completed, actor=_PRINCIPAL.actor_id)
    resolutions: dict[str, ProposalReviewResolution] = {
        "duplicate": ProposalReviewDuplicate(record),
        "operation-conflict": ProposalReviewOperationConflict(record),
    }
    command = (
        replace(
            _command(completed),
            expected_active=ActiveConfigEpoch(SCOPE, record.target_epoch_id, 1),
        )
        if retained == "baseline-conflict"
        else record.command
    )
    store = _Store(resolution=resolutions.get(retained))
    provider = _Provider()
    discovery = _Discovery(completed)
    authorizer = _Authorizer(allowed=False)

    outcome = asyncio.run(
        _service(store, provider, discovery, authorizer).start(
            principal=_PRINCIPAL, command=command, legacy_replay_only=legacy
        )
    )

    assert outcome.state == "forbidden"
    assert authorizer.calls == [(_PRINCIPAL.actor_id, SCOPE)]
    assert store.calls == []
    assert discovery.calls == []
    assert provider.authorization_calls == []


def test_start_admits_the_scope_before_the_first_store_read() -> None:
    completed = completed_discovery()
    store = _Store()
    authorizer = _Authorizer()

    outcome = asyncio.run(
        _service(store, _Provider(), _Discovery(completed), authorizer).start(
            principal=_PRINCIPAL, command=_command(completed)
        )
    )

    assert outcome.state == "ready"
    assert authorizer.calls == [(_PRINCIPAL.actor_id, SCOPE)]
    assert store.calls[0] == ("resolve", _command(completed))


@pytest.mark.parametrize("failure", [None, RepositoryAccessUnavailable()])
def test_callback_rechecks_the_scope_before_reads_or_code_exchange(
    failure: Exception | None,
) -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    authorizer = _Authorizer()
    service = _service(store, provider, _Discovery(completed), authorizer)
    started = asyncio.run(service.start(principal=_PRINCIPAL, command=_command(completed)))
    assert started.transaction_cookie is not None and store.pending is not None
    pending = store.pending
    store.calls.clear()
    authorizer.calls.clear()
    authorizer.allowed = False
    authorizer.failure = failure
    callback = service.complete(
        principal=_PRINCIPAL,
        transaction_cookie=started.transaction_cookie,
        state=provider.state,
        code="provider-code",
    )

    if failure is None:
        outcome = asyncio.run(callback)
        assert outcome.state == "completed"
        assert outcome.review is not None and outcome.review.state == "forbidden"
    else:
        with pytest.raises(RepositoryAccessUnavailable):
            asyncio.run(callback)

    assert authorizer.calls == [(_PRINCIPAL.actor_id, SCOPE)]
    assert store.calls == [("retire", pending)]
    assert store.pending is None
    assert provider.exchange_calls == []


def test_start_binds_every_authority_coordinate_before_registration() -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    discovery = _Discovery(completed)
    service = _service(store, provider, discovery)
    command = _command(completed)

    outcome = asyncio.run(service.start(principal=_PRINCIPAL, command=command))

    assert outcome.state == "ready"
    assert outcome.transaction_cookie is not None
    assert outcome.authorization_url is not None
    assert provider.authorization_calls and len(provider.authorization_calls[0][1]) == 43
    assert discovery.calls == [(_PRINCIPAL.actor_id, SCOPE, None)]
    transaction = store.pending
    assert transaction is not None
    binding = transaction.binding
    assert binding.initiating_actor == _PRINCIPAL.actor_id
    assert binding.scope == SCOPE
    assert binding.operation_id == command.operation_id
    assert binding.proposal_manifest_id == completed.proposal.manifest_id
    assert binding.revision == completed.report.revision
    assert binding.proposal_digest == completed.proposal.proposal_digest
    assert binding.authority_profile_digest == _PROFILE
    assert (binding.issued_at, binding.expires_at) == (NOW, NOW + timedelta(minutes=5))


@pytest.mark.parametrize(
    "principal",
    [
        human_principal(roles=frozenset({"read"})),
        replace(_PRINCIPAL, authority_profile_digest="3" * 64),
        replace(_PRINCIPAL, subject="another-operator"),
    ],
    ids=("role", "profile", "actor"),
)
def test_start_rejects_unauthorized_principal_before_any_read(
    principal: KeycloakHumanPrincipal,
) -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    discovery = _Discovery(completed)

    outcome = asyncio.run(
        _service(store, provider, discovery).start(principal=principal, command=_command(completed))
    )

    assert outcome.state == "forbidden"
    assert store.calls == []
    assert discovery.calls == []
    assert provider.authorization_calls == []


@pytest.mark.parametrize(
    ("refusal", "expected_state"),
    [
        ("baseline_appeared", "baseline_conflict"),
        ("baseline_missing", "baseline_conflict"),
        ("discovery_forbidden", "forbidden"),
        ("discovery_overloaded", "overloaded"),
        ("discovery_unavailable", "unavailable"),
        ("proposal_blocked", "blocked"),
        ("manifest_changed", "stale"),
    ],
)
def test_start_refuses_a_changed_or_unreviewable_basis_without_a_pending_transaction(
    refusal: str, expected_state: str
) -> None:
    completed = completed_discovery()
    command = _command(completed)
    draft = completed.proposal.admission
    assert draft is not None
    active = ActiveConfigEpoch(SCOPE, draft.epoch_id, 1)
    store = _Store()
    provider = _Provider()
    outcome: WorkflowDiscoveryOutcome = completed
    if refusal == "baseline_appeared":
        store.active = ActiveConfigEpochSnapshot(active, draft)
    elif refusal == "baseline_missing":
        command = replace(command, expected_active=active)
    elif refusal == "discovery_forbidden":
        outcome = WorkflowDiscoveryForbidden()
    elif refusal == "discovery_overloaded":
        outcome = WorkflowDiscoveryUnavailable("overloaded")
    elif refusal == "discovery_unavailable":
        outcome = WorkflowDiscoveryUnavailable("provider_unavailable")
    elif refusal == "proposal_blocked":
        blocked = ProposalManifest.blocked(report=completed.report, blockers=("review_blocked",))
        outcome = replace(completed, proposal=blocked)
        command = replace(command, expected_manifest_id=blocked.manifest_id)
    else:
        command = replace(
            command,
            expected_manifest_id=completed_discovery(revision="c" * 40).proposal.manifest_id,
        )

    result = asyncio.run(
        _service(store, provider, _Discovery(outcome)).start(principal=_PRINCIPAL, command=command)
    )

    assert result.state == expected_state
    assert result.authorization_url is None and result.transaction_cookie is None
    assert store.pending is None
    assert provider.authorization_calls == []


def test_callback_consumes_one_exact_transaction_and_replay_stops_before_provider() -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    service = _service(store, provider, _Discovery(completed))
    started = asyncio.run(service.start(principal=_PRINCIPAL, command=_command(completed)))
    assert started.transaction_cookie is not None and provider.state is not None

    first = asyncio.run(
        service.complete(
            principal=_PRINCIPAL,
            transaction_cookie=started.transaction_cookie,
            state=provider.state,
            code="provider-code",
        )
    )
    second = asyncio.run(
        service.complete(
            principal=_PRINCIPAL,
            transaction_cookie=started.transaction_cookie,
            state=provider.state,
            code="provider-code",
        )
    )

    assert first.state == "completed"
    assert first.review is not None and first.review.state == "accepted"
    assert first.review.record is not None
    attestation = first.review.record.attestation
    assert attestation.transaction.binding.initiating_actor == _PRINCIPAL.actor_id
    assert attestation.reviewer == GitHubReviewerPrincipal(
        evidence=REVIEWER,
        observed_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
    )
    assert provider.exchange_calls[0][0] == "provider-code"
    assert len(provider.exchange_calls[0][1]) == 43
    assert provider.exchange_calls[0][2] == SCOPE
    assert second.state == "replayed"
    assert len(provider.exchange_calls) == 1
    assert store.pending is None


@pytest.mark.parametrize("during_exchange", [False, True], ids=("before", "during"))
@pytest.mark.parametrize(
    ("completed_at", "current"),
    [
        (NOW - timedelta(microseconds=1), False),
        (NOW + timedelta(minutes=5) - timedelta(microseconds=1), True),
        (NOW + timedelta(minutes=5), False),
    ],
    ids=("not-yet-issued", "last-instant", "expired"),
)
def test_callback_outside_the_transaction_interval_creates_no_review(
    completed_at: datetime, current: bool, during_exchange: bool
) -> None:
    # The pending row outlives its interval here, so only the service clock checks can refuse it.
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    service = _service(store, provider, _Discovery(completed))
    started = asyncio.run(service.start(principal=_PRINCIPAL, command=_command(completed)))
    assert started.transaction_cookie is not None and provider.state is not None

    def move_clock() -> None:
        store.now = completed_at

    if during_exchange:
        provider.on_exchange = move_clock
    else:
        move_clock()
    outcome = asyncio.run(
        service.complete(
            principal=_PRINCIPAL,
            transaction_cookie=started.transaction_cookie,
            state=provider.state,
            code="provider-code",
        )
    )

    assert outcome.state == ("completed" if current else "replayed")
    assert len(provider.exchange_calls) == int(current or during_exchange)
    accepted = [call for call in store.calls if isinstance(call, tuple) and call[0] == "accept"]
    assert len(accepted) == int(current)
    assert store.pending is None


@pytest.mark.parametrize(
    "mutation",
    [
        {"state": "wrong-state"},
        {"principal": human_principal(roles=frozenset({"read"}))},
        {"principal": replace(_PRINCIPAL, authority_profile_digest="3" * 64)},
        {"principal": replace(_PRINCIPAL, session_handle="A" * 43)},
        {"principal": replace(_PRINCIPAL, subject="another-operator")},
    ],
    ids=("state", "role", "profile", "session", "actor"),
)
def test_callback_rejects_changed_authority_before_provider(
    mutation: dict[str, object],
) -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    service = _service(store, provider, _Discovery(completed))
    started = asyncio.run(service.start(principal=_PRINCIPAL, command=_command(completed)))
    assert started.transaction_cookie is not None and provider.state is not None
    principal = cast(KeycloakHumanPrincipal, mutation.get("principal", _PRINCIPAL))
    state = cast(str, mutation.get("state", provider.state))

    outcome = asyncio.run(
        service.complete(
            principal=principal,
            transaction_cookie=started.transaction_cookie,
            state=state,
            code="provider-code",
        )
    )

    assert outcome.state == "invalid"
    assert provider.exchange_calls == []
    assert store.pending is None


@pytest.mark.parametrize(
    ("failure", "expected_state"),
    [
        (GitHubReviewerRejected("provider rejected"), "invalid"),
        (GitHubReviewerForbidden("not a manager"), "reviewer_forbidden"),
        (GitHubReviewerUnavailable("provider unavailable"), "unavailable"),
    ],
    ids=("rejected", "not-a-manager", "unavailable"),
)
def test_terminal_provider_failure_retires_the_exact_pending_transaction(
    failure: Exception,
    expected_state: str,
) -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider(exchange_result=failure)
    service = _service(store, provider, _Discovery(completed))
    started = asyncio.run(service.start(principal=_PRINCIPAL, command=_command(completed)))
    assert started.transaction_cookie is not None and provider.state is not None

    outcome = asyncio.run(
        service.complete(
            principal=_PRINCIPAL,
            transaction_cookie=started.transaction_cookie,
            state=provider.state,
            code="provider-code",
        )
    )

    assert outcome.state == expected_state
    assert store.pending is None
    assert any(call[0] == "retire" for call in store.calls if isinstance(call, tuple))


@pytest.mark.parametrize(
    ("session_handle", "cookie", "state", "retired"),
    [
        (None, None, None, True),
        ("A" * 43, None, None, False),
        (None, "not-sealed", None, False),
        (None, None, "A" * 43, False),
        (None, None, "", False),
    ],
    ids=("same-attempt", "other-session", "invalid-cookie", "other-attempt", "empty-state"),
)
def test_abandoned_callback_retires_only_its_own_attempt(
    session_handle: str | None, cookie: str | None, state: str | None, retired: bool
) -> None:
    completed = completed_discovery()
    store = _Store()
    provider = _Provider()
    service = _service(store, provider, _Discovery(completed))
    started = asyncio.run(service.start(principal=_PRINCIPAL, command=_command(completed)))
    assert started.transaction_cookie is not None and store.pending is not None
    assert provider.state is not None

    asyncio.run(
        service.abandon(
            principal=replace(
                _PRINCIPAL, session_handle=session_handle or _PRINCIPAL.session_handle
            ),
            transaction_cookie=cookie or started.transaction_cookie,
            state=provider.state if state is None else state,
        )
    )

    assert (store.pending is None) is retired
    assert provider.exchange_calls == []


def test_start_capacity_and_expired_session_are_distinct_fail_closed_states() -> None:
    completed = completed_discovery()
    command = _command(completed)
    capacity = asyncio.run(
        _service(
            _Store(registration=RepositoryAttestationCapacityExceeded()),
            _Provider(),
            _Discovery(completed),
        ).start(principal=_PRINCIPAL, command=command)
    )
    expired = asyncio.run(
        _service(
            _Store(now=_PRINCIPAL.expires_at),
            _Provider(),
            _Discovery(completed),
        ).start(principal=_PRINCIPAL, command=command)
    )

    assert capacity.state == "overloaded"
    assert expired.state == "forbidden"


def _service(
    store: _Store,
    provider: _Provider,
    discovery: _Discovery,
    authorizer: _Authorizer | None = None,
) -> RepositoryAttestationService:
    return RepositoryAttestationService(
        authorizer=authorizer or _Authorizer(),
        crypto=ControlPlaneIdentityCrypto(bytes(range(32)), entropy=_Entropy()),
        provider=provider,
        discovery=discovery,
        store=cast(ProposalReviewStore, store),
        clock=FixedClock(NOW),
        authority_profile_digest=_PROFILE,
    )


def _command(completed: WorkflowDiscoveryCompleted) -> ProposalReviewCommand:
    return ProposalReviewCommand(
        scope=SCOPE,
        operation_id="review-1",
        expected_manifest_id=completed.proposal.manifest_id,
        expected_active=None,
        actor=_PRINCIPAL.actor_id,
    )

"""Application orchestration for one bounded reconciliation claim round."""

from __future__ import annotations

import asyncio
from datetime import datetime
from math import inf
from typing import Final, Protocol

from ci_coordinator.kernel import Clock, MonotonicClock
from ci_coordinator.reconciliation import (
    ConvergenceTerminalReason,
    ObservationAppended,
    ObservationDuplicate,
    ProviderAttemptObservation,
    ProviderJobOutcome,
    ProviderSignalAmbiguity,
    ReconciliationAttemptClaim,
    ReconciliationClaimLost,
    ReconciliationConvergencePolicy,
    ReconciliationInput,
    ReconciliationPersistence,
    ReconciliationPoller,
    ReconciliationPollUnavailable,
    ReconciliationResult,
    ReconciliationTerminalRequired,
    ResultRecord,
    convergence_failure,
    provider_signal_ambiguity_failure,
    reconcile,
)
from ci_coordinator.shadow_mode import ShadowEvidenceRecord

# Shares of the startup bound. The first round takes no new claim after the first share and
# ends a running poll at the second one; the rest is left for the writes of its last claim.
STARTUP_CLAIM_SHARE: Final = 0.5
STARTUP_POLL_SHARE: Final = 0.75


class ReconciliationClaimSource(Protocol):
    async def claim_next(
        self, *, due_by: datetime | None = None
    ) -> ReconciliationAttemptClaim | None:
        """Claim one due subject; with `due_by`, only one already claimable at that time."""
        ...


class TerminalReconciliationPersistence(Protocol):
    async def record_result_with_evidence(
        self,
        claim: ReconciliationAttemptClaim,
        expected_revision: int,
        result: ReconciliationResult,
        evidence: tuple[ShadowEvidenceRecord, ...],
    ) -> ResultRecord | ReconciliationClaimLost: ...


class ShadowEvidenceProjector(Protocol):
    def project(
        self,
        claim: ReconciliationAttemptClaim,
        result: ReconciliationResult,
        job_outcomes: tuple[ProviderJobOutcome, ...],
    ) -> tuple[ShadowEvidenceRecord, ...]: ...


class ReconciliationRoundService:
    """Claim and reconcile at most one configured batch without overlapping replicas.

    A round takes only subjects that were due when it began, each at most once. The first
    round also has to end within the startup bound: it leaves what it cannot reach to the
    next rounds, and that early end is a success.
    """

    def __init__(
        self,
        *,
        source: ReconciliationClaimSource,
        persistence: ReconciliationPersistence,
        poller: ReconciliationPoller,
        clock: Clock,
        convergence_policy: ReconciliationConvergencePolicy,
        max_claims: int,
        startup_bound_seconds: float,
        monotonic_clock: MonotonicClock,
        terminal_persistence: TerminalReconciliationPersistence | None = None,
        shadow_projector: ShadowEvidenceProjector | None = None,
    ) -> None:
        if (terminal_persistence is None) != (shadow_projector is None):
            raise ValueError(
                "terminal persistence and shadow projector must be configured together"
            )
        if type(convergence_policy) is not ReconciliationConvergencePolicy:
            raise TypeError("reconciliation convergence policy must be exact")
        if type(max_claims) is not int or not 1 <= max_claims <= 1_000:
            raise ValueError("reconciliation claim bound must be between 1 and 1000")
        if type(startup_bound_seconds) not in {int, float} or startup_bound_seconds <= 0:
            raise ValueError("reconciliation startup bound must be positive")
        self._source = source
        self._persistence = persistence
        self._poller = poller
        self._clock = clock
        self._convergence_policy = convergence_policy
        self._max_claims = max_claims
        self._startup_bound_seconds = float(startup_bound_seconds)
        self._monotonic_clock = monotonic_clock
        self._first_round = True
        self._terminal_persistence = terminal_persistence
        self._shadow_projector = shadow_projector

    async def __call__(self, abort_signal: asyncio.Event, /) -> None:
        started = self._monotonic_clock.now() if self._first_round else None
        due_by: datetime | None = None
        for _ in range(self._max_claims):
            if (
                abort_signal.is_set()
                or self._startup_seconds_left(started, STARTUP_CLAIM_SHARE) <= 0
            ):
                break
            claim = await self._source.claim_next(due_by=due_by)
            if claim is None or abort_signal.is_set():
                break
            # The store's own clock marks the start of the round, so clock skew cannot matter.
            due_by = due_by or claim.claimed_at
            await self._reconcile(
                claim,
                min(
                    self._convergence_policy.poll_timeout_seconds,
                    self._startup_seconds_left(started, STARTUP_POLL_SHARE),
                ),
            )
        self._first_round = False

    def _startup_seconds_left(self, started: float | None, share: float) -> float:
        if started is None:
            return inf
        return started + self._startup_bound_seconds * share - self._monotonic_clock.now()

    async def _reconcile(
        self, claim: ReconciliationAttemptClaim, poll_timeout_seconds: float
    ) -> None:
        if claim.terminal_reason is not None:
            await self._record_terminal(
                claim,
                claim.revision,
                convergence_failure(claim, claim.terminal_reason),
            )
            return
        deadline = asyncio.timeout(poll_timeout_seconds)
        try:
            async with deadline:
                poll_outcome = await self._poller.poll(
                    claim.subject,
                    claim.contract.provider_signals,
                )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            if not deadline.expired():
                raise
            await self._defer_or_fail(claim)
            return
        except ReconciliationPollUnavailable:
            await self._defer_or_fail(claim)
            return
        if isinstance(poll_outcome, ProviderSignalAmbiguity):
            if poll_outcome.subject_id != claim.subject.subject_id:
                raise ValueError("provider ambiguity belongs to another subject")
            result = (
                convergence_failure(claim, "deadline_exceeded")
                if self._clock.now() >= claim.deadline_at
                else provider_signal_ambiguity_failure(poll_outcome)
            )
            await self._record_terminal(claim, claim.revision, result)
            return
        if type(poll_outcome) is not ProviderAttemptObservation:
            raise TypeError("reconciliation poller must return an exact attempt observation")

        snapshot = await self._persistence.load_snapshot(claim)
        if isinstance(snapshot, ReconciliationClaimLost):
            return
        if poll_outcome.observations:
            outcome = await self._persistence.append_observations(
                claim,
                snapshot.revision,
                poll_outcome.observations,
            )
            if not isinstance(outcome, ObservationAppended | ObservationDuplicate):
                return
            snapshot = outcome.snapshot

        result = reconcile(ReconciliationInput(snapshot))
        now = self._clock.now()
        if now >= claim.deadline_at:
            await self._record_terminal(
                claim,
                snapshot.revision,
                convergence_failure(claim, "deadline_exceeded"),
            )
        elif result.state == "pending":
            if claim.attempt_count >= claim.max_attempts:
                await self._record_terminal(
                    claim,
                    snapshot.revision,
                    convergence_failure(claim, "attempts_exhausted"),
                )
            else:
                await self._defer_or_record_deadline(claim)
        else:
            await self._record_terminal(claim, snapshot.revision, result, poll_outcome.job_outcomes)

    async def _defer_or_fail(self, claim: ReconciliationAttemptClaim) -> None:
        reason = _terminal_reason(claim, self._clock.now())
        if reason is None:
            await self._defer_or_record_deadline(claim)
            return
        await self._record_terminal(
            claim,
            claim.revision,
            convergence_failure(claim, reason),
        )

    async def _defer_or_record_deadline(self, claim: ReconciliationAttemptClaim) -> None:
        outcome = await self._persistence.defer_claim(claim)
        if isinstance(outcome, ReconciliationTerminalRequired):
            if outcome.claim != claim:
                raise ValueError("terminal requirement belongs to another reconciliation claim")
            await self._record_terminal(
                claim,
                outcome.snapshot_revision,
                convergence_failure(claim, outcome.reason),
            )

    async def _record_terminal(
        self,
        claim: ReconciliationAttemptClaim,
        revision: int,
        result: ReconciliationResult,
        job_outcomes: tuple[ProviderJobOutcome, ...] = (),
    ) -> None:
        if self._terminal_persistence is None or self._shadow_projector is None:
            await self._persistence.record_result(claim, revision, result)
        else:
            await self._terminal_persistence.record_result_with_evidence(
                claim,
                revision,
                result,
                self._shadow_projector.project(claim, result, job_outcomes),
            )


def _terminal_reason(
    claim: ReconciliationAttemptClaim,
    now: datetime,
) -> ConvergenceTerminalReason | None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("reconciliation decision time must be timezone-aware")
    return (
        "deadline_exceeded"
        if now >= claim.deadline_at
        else "attempts_exhausted"
        if claim.attempt_count >= claim.max_attempts
        else None
    )

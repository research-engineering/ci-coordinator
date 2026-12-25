"""Follow registered runs to their retained result through the real round and evidence path."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from selectors import SelectorKey, SelectSelector
from typing import Final

import pytest

from ci_coordinator.app.reconciliation_round import ReconciliationRoundService
from ci_coordinator.app.shadow_reconciliation import ShadowReconciliationProjector
from ci_coordinator.execution_orchestration.provider_signal import FullCiJobLimits, ProviderSignal
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.contracts import (
    GitHubPaginationEvidence,
    GitHubRequest,
    GitHubResponse,
    GitHubTransportResult,
)
from ci_coordinator.integrations.github.reconciliation_observer import (
    GitHubActionsReconciliationObserver,
)
from ci_coordinator.persistence.errors import StoreUnavailable
from ci_coordinator.reconciliation import (
    DEFAULT_RECONCILIATION_CONVERGENCE_POLICY,
    CandidateEvidenceContext,
    ObservationAppend,
    ObservationAppended,
    OmittedSignal,
    OmittedSignalJobs,
    ProviderAttemptObservation,
    ReconciliationAttemptClaim,
    ReconciliationClaimLost,
    ReconciliationContract,
    ReconciliationConvergenceState,
    ReconciliationPoller,
    ReconciliationPollOutcome,
    ReconciliationPollUnavailable,
    ReconciliationResult,
    ReconciliationScheduler,
    ReconciliationSnapshot,
    ReconciliationSubject,
    ReconciliationTerminalRequired,
    ResultRecord,
    ResultRecorded,
    SignalObservation,
    SubjectRegistration,
    acquire_reconciliation_claim,
    append_observations,
    defer_reconciliation_claim,
    initial_convergence_state,
    record_result,
    register_subject,
    release_terminal_claim,
)
from ci_coordinator.runtime.reconciliation_service import (
    InitialReconciliationError,
    PeriodicReconciliationService,
)
from ci_coordinator.shadow_mode import ShadowComparisonClassification, ShadowEvidenceRecord

NOW = datetime(2026, 7, 17, 10, tzinfo=UTC)
WORKER_ID = "a" * 64
# The published settings.
INTERVAL_SECONDS = 30
STARTUP_TIMEOUT_SECONDS = 30
HEAD_SHA = "b" * 40
GATE = ProviderSignal.declared_native(
    workflow_path=".github/workflows/full-check.yml",
    job_id="full-check-gate",
    job_name="Full Check",
)
CONTRACT: Final = ReconciliationContract(
    (GATE,),
    (),
    CandidateEvidenceContext(
        profile_id="c" * 64,
        repository="example-org/ci-coordinator",
        config_epoch="epoch-1",
        policy_hash="policy-1",
        diff_hash="diff-1",
        graph_hash="graph-1",
        baseline_plan_id="full-ci-1",
        candidate_plan_id="candidate-1",
        omitted_signals=(OmittedSignal("backend-tests", "backend-tests"),),
        omitted_signal_jobs=(OmittedSignalJobs("backend-tests", ("Backend tests",), True),),
        job_limits=FullCiJobLimits((("Backend tests", 30),), None),
    ),
)
# GitHub's own limit for a job that declares none.
DEFAULT_JOB_LIMIT_MINUTES = 360


class _Timeline(SelectSelector):
    """Drive the event loop on simulated time: an idle wait ends at once and moves the clock."""

    def __init__(self) -> None:
        super().__init__()
        self.elapsed = 0.0

    def select(self, timeout: float | None = None) -> list[tuple[SelectorKey, int]]:
        assert timeout is not None, "the scenario waits for something that nothing schedules"
        self.elapsed += max(timeout, 0.0)
        return super().select(0)

    def now(self) -> datetime:
        return NOW + timedelta(seconds=self.elapsed)

    def run(self, scenario: Coroutine[object, object, None]) -> None:
        def loop_factory() -> asyncio.AbstractEventLoop:
            loop = asyncio.SelectorEventLoop(self)
            loop.time = lambda: self.elapsed  # type: ignore[method-assign]
            return loop

        asyncio.run(scenario, loop_factory=loop_factory)


class _LoopClock:
    def now(self) -> float:
        return asyncio.get_running_loop().time()


class _Queue:
    """Keep registered runs in memory with the production lifecycle transitions."""

    def __init__(self, time: _Timeline, *, transaction_seconds: float = 0.0) -> None:
        self._time = time
        self._policy = DEFAULT_RECONCILIATION_CONVERGENCE_POLICY
        self._transaction_seconds = transaction_seconds
        self._states: dict[str, ReconciliationConvergenceState] = {}
        self._snapshots: dict[str, ReconciliationSnapshot] = {}
        self.results: dict[str, ReconciliationResult] = {}
        self.evidence: list[ShadowEvidenceRecord] = []
        self.resolved = asyncio.Event()

    def attempts(self) -> list[int]:
        return [state.attempt_count for state in self._states.values()]

    async def register_subject(
        self, subject: ReconciliationSubject, contract: ReconciliationContract
    ) -> SubjectRegistration:
        self._states[subject.subject_id] = initial_convergence_state(self._time.now(), self._policy)
        self._snapshots[subject.subject_id] = ReconciliationSnapshot(subject, contract, 0, ())
        return register_subject(None, subject, contract)

    async def claim_next(
        self, *, due_by: datetime | None = None
    ) -> ReconciliationAttemptClaim | None:
        await asyncio.sleep(self._transaction_seconds)
        now = self._time.now()
        horizon = now if due_by is None else min(now, due_by)
        for subject_id, state in sorted(
            self._states.items(), key=lambda item: (item[1].next_attempt_at, item[0])
        ):
            if (
                subject_id in self.results
                or state.next_attempt_at > horizon
                or (state.lease_expires_at is not None and state.lease_expires_at > horizon)
            ):
                continue
            snapshot = self._snapshots[subject_id]
            acquired = acquire_reconciliation_claim(
                state,
                snapshot.subject,
                snapshot.contract,
                snapshot.revision,
                worker_id=WORKER_ID,
                now=now,
                policy=self._policy,
            )
            if acquired is not None:
                self._states[subject_id] = acquired.state
                return acquired.claim
        return None

    async def load_snapshot(
        self, claim: ReconciliationAttemptClaim
    ) -> ReconciliationSnapshot | ReconciliationClaimLost:
        await asyncio.sleep(self._transaction_seconds)
        return self._snapshots[claim.subject.subject_id]

    async def append_observations(
        self,
        claim: ReconciliationAttemptClaim,
        expected_revision: int,
        observations: tuple[SignalObservation, ...],
    ) -> ObservationAppend | ReconciliationClaimLost:
        await asyncio.sleep(self._transaction_seconds)
        subject_id = claim.subject.subject_id
        outcome = append_observations(self._snapshots[subject_id], expected_revision, observations)
        if isinstance(outcome, ObservationAppended):
            self._snapshots[subject_id] = outcome.snapshot
        return outcome

    async def record_result(
        self,
        claim: ReconciliationAttemptClaim,
        expected_revision: int,
        result: ReconciliationResult,
    ) -> ResultRecord | ReconciliationClaimLost:
        await asyncio.sleep(self._transaction_seconds)
        subject_id = claim.subject.subject_id
        released = release_terminal_claim(self._states[subject_id], claim, self._time.now())
        if isinstance(released, ReconciliationClaimLost):
            return released
        outcome = record_result(self._snapshots[subject_id], expected_revision, result, None)
        assert isinstance(outcome, ResultRecorded)
        self._states[subject_id] = released
        self.results[subject_id] = result
        self.resolved.set()
        return outcome

    async def record_result_with_evidence(
        self,
        claim: ReconciliationAttemptClaim,
        expected_revision: int,
        result: ReconciliationResult,
        evidence: tuple[ShadowEvidenceRecord, ...],
    ) -> ResultRecord | ReconciliationClaimLost:
        self.evidence.extend(evidence)
        return await self.record_result(claim, expected_revision, result)

    async def defer_claim(
        self, claim: ReconciliationAttemptClaim
    ) -> ReconciliationConvergenceState | ReconciliationClaimLost | ReconciliationTerminalRequired:
        await asyncio.sleep(self._transaction_seconds)
        subject_id = claim.subject.subject_id
        outcome = defer_reconciliation_claim(
            self._states[subject_id],
            claim,
            self._time.now(),
            snapshot_revision=self._snapshots[subject_id].revision,
        )
        if isinstance(outcome, ReconciliationConvergenceState):
            self._states[subject_id] = outcome
        return outcome


class _GitHub:
    """Serve one repository identity and the jobs page of whichever run is read."""

    def __init__(self, jobs: Callable[[], list[dict[str, object]]]) -> None:
        self._jobs = jobs

    def for_installation(self, installation_id: int, *, repository_id: int | None) -> _GitHub:
        del installation_id, repository_id
        return self

    async def send(self, request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            body: dict[str, object] = {
                "id": 200,
                "name": "service",
                "full_name": "acme/service",
                "owner": {"login": "acme"},
            }
        else:
            jobs = self._jobs()
            body = {"total_count": len(jobs), "jobs": jobs}
        return GitHubResponse(
            status=200,
            api_version=GITHUB_API_VERSION,
            headers=(),
            body=json.dumps(body).encode(),
            pagination=GitHubPaginationEvidence.not_paginated(),
        )


@pytest.mark.parametrize("conclusion", ["skipped", "cancelled"])
@pytest.mark.parametrize("completed_at", ["2026-07-17T10:00:00Z", "2026-07-17T09:59:59Z"])
def test_job_that_never_started_does_not_hide_the_failed_omission_beside_it(
    conclusion: str, completed_at: str
) -> None:
    jobs = [
        _job(1, "Full Check", "failure"),
        _job(2, "Backend tests", "failure"),
        {**_job(3, "Unrelated", conclusion), "completed_at": completed_at},
    ]
    time = _Timeline()
    queue = _Queue(time)
    subject = _subject(7001)
    poller = GitHubActionsReconciliationObserver(_GitHub(lambda: jobs))

    async def scenario() -> None:
        await queue.register_subject(subject, CONTRACT)
        await _round(time, queue, poller)(asyncio.Event())

    time.run(scenario())

    result = queue.results[subject.subject_id]
    assert (result.state, result.findings[0].kind) == ("failure", "failed_expected_signal")
    assert [record.comparison.classification for record in queue.evidence] == [
        ShadowComparisonClassification.UNSAFE
    ]


@pytest.mark.parametrize("answer_after_seconds", [10, 3_600], ids=["slow-refusal", "no-answer"])
def test_startup_does_not_wait_for_the_whole_queue_of_an_unavailable_provider(
    answer_after_seconds: int,
) -> None:
    time = _Timeline()
    queue = _Queue(time)
    poller = _Provider(answer_after_seconds, ReconciliationPollUnavailable("provider"))

    async def scenario() -> None:
        async with _started(time, queue, poller, runs=8):
            assert time.elapsed < STARTUP_TIMEOUT_SECONDS
            assert queue.results == {}
            assert 1 <= sum(queue.attempts()) < 8
            polled_at_startup = list(poller.polled)
            await asyncio.sleep(3_000)
        assert len(set(polled_at_startup)) == len(polled_at_startup)
        assert len(set(poller.polled)) == 8

    time.run(scenario())


def test_startup_leaves_a_long_queue_to_later_rounds_and_polls_each_run_once() -> None:
    time = _Timeline()
    queue = _Queue(time, transaction_seconds=0.1)
    poller = _Provider(0.8, ProviderAttemptObservation((), ()))

    async def scenario() -> None:
        async with _started(time, queue, poller, runs=60):
            first_round = len(poller.polled)
            assert time.elapsed < STARTUP_TIMEOUT_SECONDS
            assert 0 < first_round < 60
            assert len(set(poller.polled)) == first_round
            # The first periodic round begins with the runs that startup did not reach.
            await asyncio.sleep(INTERVAL_SECONDS + (60 - first_round) * 1.2)
            assert len(set(poller.polled)) == 60

    time.run(scenario())


def test_each_periodic_round_polls_a_run_at_most_once() -> None:
    time = _Timeline()
    queue = _Queue(time)
    poller = _Provider(4, ProviderAttemptObservation((), ()))
    round_service = _round(time, queue, poller)

    async def scenario() -> None:
        await round_service(asyncio.Event())
        await _register(queue, 5)
        await round_service(asyncio.Event())

    time.run(scenario())

    # Every retry was due before the round ended, but none of them was due when it began.
    assert len(poller.polled) == len(set(poller.polled)) == 5


def test_startup_with_nothing_due_is_immediate() -> None:
    time = _Timeline()

    async def scenario() -> None:
        async with _started(time, _Queue(time), _Provider(1, AssertionError("unused")), runs=0):
            assert time.elapsed == 0

    time.run(scenario())


@pytest.mark.parametrize("fault", ["poller", "store"])
def test_startup_still_rejects_an_unexpected_first_round_failure(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    time = _Timeline()
    queue = _Queue(time)
    outcome: ReconciliationPollOutcome | Exception = ProviderAttemptObservation((), ())
    if fault == "poller":
        outcome = RuntimeError("programming defect")
    else:

        async def unavailable(claim: ReconciliationAttemptClaim) -> ReconciliationSnapshot:
            raise StoreUnavailable("reconciliation snapshot load is unavailable")

        monkeypatch.setattr(queue, "load_snapshot", unavailable)

    async def scenario() -> None:
        with pytest.raises(InitialReconciliationError, match="initial reconciliation failed"):
            async with _started(time, queue, _Provider(1, outcome), runs=1):
                raise AssertionError("startup was admitted")

    time.run(scenario())


@pytest.mark.parametrize("finish_minutes", [10, 22, 330, 405])
@pytest.mark.parametrize(
    ("conclusion", "state", "classification"),
    [
        ("success", "success", ShadowComparisonClassification.SAFE),
        ("failure", "failure", ShadowComparisonClassification.UNSAFE),
    ],
)
def test_run_is_followed_until_its_gate_reports_a_verdict(
    finish_minutes: int,
    conclusion: str,
    state: str,
    classification: ShadowComparisonClassification,
) -> None:
    time = _Timeline()
    queue = _Queue(time)

    def jobs() -> list[dict[str, object]]:
        now = conclusion if time.elapsed >= finish_minutes * 60 else None
        return [_job(1, "Full Check", now), _job(2, "Backend tests", now)]

    async def scenario() -> None:
        async with _started(
            time, queue, GitHubActionsReconciliationObserver(_GitHub(jobs)), runs=1
        ):
            await queue.resolved.wait()

    time.run(scenario())

    (result,) = queue.results.values()
    assert result.state == state
    assert [finding.kind for finding in result.findings] == (
        ["failed_expected_signal"] if state == "failure" else []
    )
    assert [record.comparison.classification for record in queue.evidence] == [classification]
    noticed_after = time.elapsed - finish_minutes * 60
    assert (
        0
        <= noticed_after
        <= DEFAULT_RECONCILIATION_CONVERGENCE_POLICY.max_backoff_seconds + (2 * INTERVAL_SECONDS)
    )


@pytest.mark.parametrize(
    ("limit_minutes", "start_minutes"),
    [(30, 1), (DEFAULT_JOB_LIMIT_MINUTES, 1), (DEFAULT_JOB_LIMIT_MINUTES, 45)],
    ids=["literal-limit", "default-limit", "default-limit-after-a-wait"],
)
def test_hung_omitted_job_is_followed_until_its_limit_and_recorded_as_unsafe(
    limit_minutes: int, start_minutes: int
) -> None:
    time = _Timeline()
    queue = _Queue(time)
    evidence = CONTRACT.candidate_evidence
    assert evidence is not None
    limits = FullCiJobLimits((("Backend tests", limit_minutes),), None)
    contract = replace(CONTRACT, candidate_evidence=replace(evidence, job_limits=limits))
    started_at = start_minutes * 60
    stopped_at = started_at + limit_minutes * 60 + 15

    def jobs() -> list[dict[str, object]]:
        stopped = time.elapsed >= stopped_at
        return [
            _job(1, "Full Check", "failure" if time.elapsed >= stopped_at + 20 else None),
            {
                **_job(2, "Backend tests", "cancelled" if stopped else None),
                "started_at": _timestamp(started_at),
                "completed_at": _timestamp(stopped_at) if stopped else None,
                "runner_id": 1,
                "runner_name": "runner-1",
            },
        ]

    async def scenario() -> None:
        async with _started(
            time,
            queue,
            GitHubActionsReconciliationObserver(_GitHub(jobs)),
            runs=1,
            contract=contract,
        ):
            await queue.resolved.wait()

    time.run(scenario())

    (result,) = queue.results.values()
    assert [finding.kind for finding in result.findings] == ["failed_expected_signal"]
    assert [record.comparison.classification for record in queue.evidence] == [
        ShadowComparisonClassification.UNSAFE
    ]


def test_gate_that_never_appears_ends_at_the_deadline_without_evidence() -> None:
    time = _Timeline()
    queue = _Queue(time)

    async def scenario() -> None:
        async with _started(
            time, queue, GitHubActionsReconciliationObserver(_GitHub(list)), runs=1
        ):
            await queue.resolved.wait()

    time.run(scenario())

    (result,) = queue.results.values()
    assert [finding.kind for finding in result.findings] == ["reconciliation_timed_out"]
    assert queue.evidence == []
    assert time.elapsed >= DEFAULT_RECONCILIATION_CONVERGENCE_POLICY.deadline_seconds


class _Provider:
    """Answer every poll with one outcome after a fixed delay."""

    def __init__(
        self, answer_after_seconds: float, outcome: ReconciliationPollOutcome | Exception
    ) -> None:
        self._answer_after_seconds = answer_after_seconds
        self._outcome = outcome
        self.polled: list[str] = []

    async def poll(
        self, subject: ReconciliationSubject, provider_signals: tuple[ProviderSignal, ...]
    ) -> ReconciliationPollOutcome:
        self.polled.append(subject.subject_id)
        await asyncio.sleep(self._answer_after_seconds)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


async def _register(queue: _Queue, runs: int, contract: ReconciliationContract = CONTRACT) -> None:
    for index in range(runs):
        await queue.register_subject(_subject(7001 + index), contract)


@asynccontextmanager
async def _started(
    time: _Timeline,
    queue: _Queue,
    poller: ReconciliationPoller,
    *,
    runs: int,
    contract: ReconciliationContract = CONTRACT,
) -> AsyncIterator[None]:
    """Hold the periodic service started over already registered runs."""
    await _register(queue, runs, contract)
    service = PeriodicReconciliationService(
        ReconciliationScheduler(_round(time, queue, poller)),
        interval_seconds=INTERVAL_SECONDS,
        startup_timeout_seconds=STARTUP_TIMEOUT_SECONDS,
        drain_timeout_seconds=STARTUP_TIMEOUT_SECONDS,
    )
    try:
        await service.start()
        yield
    finally:
        await service.stop()


def _round(
    time: _Timeline, queue: _Queue, poller: ReconciliationPoller
) -> ReconciliationRoundService:
    return ReconciliationRoundService(
        source=queue,
        persistence=queue,
        poller=poller,
        clock=time,
        convergence_policy=DEFAULT_RECONCILIATION_CONVERGENCE_POLICY,
        max_claims=100,
        startup_bound_seconds=STARTUP_TIMEOUT_SECONDS,
        monotonic_clock=_LoopClock(),
        terminal_persistence=queue,
        shadow_projector=ShadowReconciliationProjector(time),
    )


def _subject(workflow_run_id: int) -> ReconciliationSubject:
    return ReconciliationSubject.create(
        installation_id=100,
        repository_id=200,
        event_name="push",
        ref="refs/heads/main",
        base_sha="a" * 40,
        head_sha=HEAD_SHA,
        workflow_run_id=workflow_run_id,
        run_attempt=1,
    )


def _timestamp(elapsed_seconds: int) -> str:
    return (NOW + timedelta(seconds=elapsed_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _job(job_id: int, name: str, conclusion: str | None) -> dict[str, object]:
    return {
        "id": job_id,
        "run_id": 7001,
        "name": name,
        "status": "in_progress" if conclusion is None else "completed",
        "conclusion": conclusion,
        "head_sha": HEAD_SHA,
        "started_at": "2026-07-17T10:00:00Z",
        "completed_at": None if conclusion is None else "2026-07-17T10:00:00Z",
        "labels": [],
        "runner_id": None,
        "runner_name": None,
        "runner_group_id": None,
        "runner_group_name": None,
    }

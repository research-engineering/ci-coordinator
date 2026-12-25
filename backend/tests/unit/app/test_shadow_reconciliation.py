from __future__ import annotations

import re
from collections.abc import Mapping, Set
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from prometheus_support import prometheus_samples

from ci_coordinator.app.shadow_reconciliation import ShadowReconciliationProjector
from ci_coordinator.ci_economics.model import RunnerIdentity, WorkflowConclusion
from ci_coordinator.execution_orchestration.provider_signal import (
    UNKNOWN_FULL_CI_JOB_LIMITS,
    FullCiJobLimits,
    ProviderSignal,
)
from ci_coordinator.integrations.github.reconciliation_observer import (
    GitHubActionsReconciliationObserver,
)
from ci_coordinator.integrations.github.reconciliation_observer_decoding import ProviderJob
from ci_coordinator.integrations.github.transport import InstallationTransportFactory
from ci_coordinator.kernel import FixedClock
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.reconciliation import (
    CandidateEvidenceContext,
    OmittedSignal,
    OmittedSignalJobs,
    ProviderAttemptObservation,
    ReconciliationAttemptClaim,
    ReconciliationClaimAcquired,
    ReconciliationContract,
    ReconciliationConvergencePolicy,
    ReconciliationInput,
    ReconciliationResult,
    ReconciliationSnapshot,
    ReconciliationSubject,
    acquire_reconciliation_claim,
    convergence_failure,
    initial_convergence_state,
    reconcile,
)
from ci_coordinator.shadow_mode import (
    RepositoryShadowEvidence,
    RolloutEvidenceProfile,
    RolloutEvidenceState,
    ShadowComparisonClassification,
    ShadowEvidenceRecord,
    SurfaceEvidenceRequirement,
    evaluate_rollout_evidence,
)

REPOSITORY_ROOT = Path(__file__).parents[4]
NOW = datetime(2026, 7, 15, 12, tzinfo=UTC)
SUBJECT = ReconciliationSubject.create(
    installation_id=100,
    repository_id=200,
    event_name="push",
    ref="refs/heads/main",
    base_sha="a" * 40,
    head_sha="b" * 40,
    workflow_run_id=7001,
    run_attempt=1,
)
GATE = ProviderSignal.declared_native(
    workflow_path=".github/workflows/full-check.yml",
    job_id="full-check-gate",
    job_name="Full Check",
)
PROFILE = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 1, 1, 3600),))
BOUND = OmittedSignalJobs("backend-tests", ("Backend tests",), True)
UNNAMED = OmittedSignalJobs("backend-tests", (), False)
LIMITS = FullCiJobLimits((("Backend tests", 30), ("Everything", 60), ("Frontend tests", 30)), 45)
_SHADOW_COUNTERS = {
    "ci_coordinator_shadow_comparisons_total",
    "ci_coordinator_shadow_unsafe_omissions_total",
}
GREEN = {"Backend tests": "success", "Frontend tests": "success", "Full Check": "success"}


def test_green_full_ci_projects_positive_evidence_for_each_candidate_omission() -> None:
    docs = OmittedSignalJobs("docs-lint", (), False)
    metrics = RuntimeMetrics()

    records = _project(GREEN, (BOUND, docs), metrics=metrics)

    assert [record.key.surface for record in records] == ["backend-tests", "docs-lint"]
    assert {record.key.profile_id for record in records} == {PROFILE.profile_id}
    assert {record.key.event for record in records} == {SUBJECT.subject_id}
    assert {record.observed_at for record in records} == {NOW}
    assert {record.comparison.classification for record in records} == {
        ShadowComparisonClassification.SAFE
    }
    assert _unsafe(metrics) == 0


def test_failure_of_a_planned_job_says_nothing_against_an_omission_whose_job_passed() -> None:
    metrics = RuntimeMetrics()

    records = _project(
        {**GREEN, "Frontend tests": "failure", "Full Check": "failure"}, metrics=metrics
    )

    assert records == ()
    assert _unsafe(metrics) == 0


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
@pytest.mark.parametrize("complete", [True, False], ids=["complete", "partly-named"])
def test_failure_of_its_own_job_makes_the_omission_unsafe(conclusion: str, complete: bool) -> None:
    metrics = RuntimeMetrics()

    records = _project(
        {**GREEN, "Backend tests": conclusion, "Full Check": "failure"},
        (replace(BOUND, complete=complete),),
        metrics=metrics,
    )

    assert len(records) == 1
    assert records[0].comparison.classification is ShadowComparisonClassification.UNSAFE
    assert records[0].comparison.candidate.unsafe_candidate is True
    assert _unsafe(metrics) == 1


@pytest.mark.parametrize(
    ("binding", "jobs"),
    [
        (UNNAMED, (("Everything", "failure"),)),
        (BOUND, (("Everything", "failure"),)),
        (BOUND, (("Backend tests", "failure"), ("Backend tests", "success"))),
    ],
    ids=["unnamed", "absent", "ambiguous"],
)
def test_failed_run_without_an_attributable_job_blocks_without_an_unsafe_claim(
    binding: OmittedSignalJobs, jobs: tuple[tuple[str, str], ...]
) -> None:
    metrics = RuntimeMetrics()

    records = _project((*jobs, ("Full Check", "failure")), (binding,), metrics=metrics)

    assert len(records) == 1
    comparison = records[0].comparison
    assert comparison.classification is ShadowComparisonClassification.UNATTRIBUTED_FAILURE
    assert comparison.candidate.unsafe_candidate is False
    assert comparison.blocks_enforcement and not comparison.is_positive_evidence
    assert _unsafe(metrics) == 0
    assert (
        prometheus_samples(metrics)[
            ("ci_coordinator_shadow_comparisons_total", (("result", "unattributed_failure"),))
        ]
        == 1
    )
    assessment = evaluate_rollout_evidence(PROFILE, RepositoryShadowEvidence(202, records), now=NOW)
    assert assessment.surfaces[0].state is RolloutEvidenceState.BLOCKED


def test_every_shadow_alert_watches_a_counter_that_a_projection_can_raise() -> None:
    rules = (REPOSITORY_ROOT / "deploy/observability/ci-coordinator.rules.yml").read_text("utf-8")
    metrics = RuntimeMetrics()

    _project_every_retained_outcome(metrics)

    raised = {name for (name, _labels), value in prometheus_samples(metrics).items() if value > 0}
    watched = set(re.findall(r"\bci_coordinator_shadow_\w+", rules))
    assert "ci_coordinator_shadow_unsafe_omissions_total" in watched
    assert watched <= raised


def test_zero_is_exported_only_for_a_comparison_that_a_projection_can_raise() -> None:
    metrics = RuntimeMetrics()

    def comparisons() -> dict[str, float]:
        return {
            dict(labels)["result"]: value
            for (name, labels), value in prometheus_samples(metrics).items()
            if name == "ci_coordinator_shadow_comparisons_total"
        }

    exported = comparisons()
    _project_every_retained_outcome(metrics)

    raised = {result for result, value in comparisons().items() if value > 0}
    assert raised == {"safe", "unattributed_failure", "unsafe"}
    assert exported == dict.fromkeys(raised | {"other"}, 0)


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped", "neutral", "stale", None])
def test_unknown_own_result_in_a_failed_run_is_not_retained(conclusion: str | None) -> None:
    assert (
        _project(
            {
                "Backend tests": conclusion,
                "Frontend tests": "failure",
                "Full Check": "failure",
            }
        )
        == ()
    )


@pytest.mark.parametrize(
    "jobs",
    [
        {**GREEN, "Full Check": "cancelled"},
        {**GREEN, "Full Check": "timed_out"},
        {**GREEN, "Full Check": "stale"},
        {**GREEN, "Full Check": "action_required"},
        {**GREEN, "Full Check": "startup_failure"},
        {"Backend tests": "cancelled", "Frontend tests": "cancelled", "Full Check": "failure"},
        {"Backend tests": "success", "Frontend tests": "cancelled", "Full Check": "failure"},
        {"Backend tests": "skipped", "Frontend tests": "stale", "Full Check": "failure"},
    ],
    ids=[
        "gate-cancelled",
        "gate-timed-out",
        "gate-stale",
        "gate-action-required",
        "gate-startup-failure",
        "all-jobs-cancelled",
        "other-job-cancelled",
        "other-job-unknown",
    ],
)
@pytest.mark.parametrize("binding", [BOUND, UNNAMED], ids=["bound", "unnamed"])
def test_run_stopped_before_its_verdict_retains_nothing(
    jobs: dict[str, str], binding: OmittedSignalJobs
) -> None:
    metrics = RuntimeMetrics()

    assert _project(jobs, (binding,), metrics=metrics) == ()
    assert not any(
        value
        for (name, _), value in prometheus_samples(metrics).items()
        if name in _SHADOW_COUNTERS
    )


@pytest.mark.parametrize(
    ("job", "minutes", "binding", "limits", "expected"),
    [
        ("Backend tests", 30, BOUND, LIMITS, ShadowComparisonClassification.UNSAFE),
        ("Everything", 60, UNNAMED, LIMITS, ShadowComparisonClassification.UNATTRIBUTED_FAILURE),
        (
            "Backend tests (3.13)",
            45,
            UNNAMED,
            LIMITS,
            ShadowComparisonClassification.UNATTRIBUTED_FAILURE,
        ),
        (
            "Backend tests",
            1,
            UNNAMED,
            UNKNOWN_FULL_CI_JOB_LIMITS,
            ShadowComparisonClassification.UNATTRIBUTED_FAILURE,
        ),
        ("Frontend tests", 30, BOUND, LIMITS, None),
    ],
    ids=["own-job", "fallback-job", "unnamed-job", "unknown-limit", "planned-job"],
)
def test_cancelled_job_counts_as_timed_out_only_from_its_own_limit(
    job: str,
    minutes: int,
    binding: OmittedSignalJobs,
    limits: FullCiJobLimits,
    expected: ShadowComparisonClassification | None,
) -> None:
    jobs = {job: "cancelled", "Full Check": "failure"}
    if binding is BOUND:
        jobs = {"Backend tests": "success", **jobs}

    def project(seconds: int, metrics: RuntimeMetrics) -> list[ShadowComparisonClassification]:
        records = _project(
            jobs, (binding,), limits=limits, run_seconds={job: seconds}, metrics=metrics
        )
        return [record.comparison.classification for record in records]

    stopped, cancelled = RuntimeMetrics(), RuntimeMetrics()

    assert project(minutes * 60, stopped) == ([] if expected is None else [expected])
    assert _unsafe(stopped) == (expected is ShadowComparisonClassification.UNSAFE)
    assert project(minutes * 60 - 1, cancelled) == []
    assert _unsafe(cancelled) == 0


@pytest.mark.parametrize(
    ("conclusion", "seconds", "expected"),
    [
        ("failure", 5, ShadowComparisonClassification.UNSAFE),
        ("timed_out", 5, ShadowComparisonClassification.UNSAFE),
        ("cancelled", 60, ShadowComparisonClassification.UNATTRIBUTED_FAILURE),
        ("cancelled", 59, None),
        ("success", 60, None),
    ],
)
@pytest.mark.parametrize("other", ["success", "failure"])
def test_unknown_limit_makes_only_the_cancellation_of_an_own_job_ambiguous(
    conclusion: str, seconds: int, expected: ShadowComparisonClassification | None, other: str
) -> None:
    metrics = RuntimeMetrics()

    records = _project(
        {"Backend tests": conclusion, "Frontend tests": other, "Full Check": "failure"},
        limits=UNKNOWN_FULL_CI_JOB_LIMITS,
        run_seconds={"Backend tests": seconds},
        metrics=metrics,
    )

    assert [record.comparison.classification for record in records] == (
        [] if expected is None else [expected]
    )
    assert _unsafe(metrics) == (expected is ShadowComparisonClassification.UNSAFE)


def test_job_cancelled_while_it_waited_for_a_runner_did_not_time_out() -> None:
    jobs = {"Backend tests": "cancelled", "Full Check": "failure"}
    waited = {"Backend tests": 3600}

    assert len(_project(jobs, run_seconds=waited)) == 1
    assert _project(jobs, run_seconds=waited, without_runner={"Backend tests"}) == ()


@pytest.mark.parametrize("gate", ["failure", "cancelled", "timed_out"])
def test_real_failure_inside_a_cancelled_run_is_still_unsafe(gate: str) -> None:
    records = _project(
        {"Backend tests": "failure", "Frontend tests": "cancelled", "Full Check": gate}
    )

    assert [record.comparison.classification for record in records] == [
        ShadowComparisonClassification.UNSAFE
    ]


def test_gate_that_rejects_a_finished_run_blocks_an_unattributable_omission() -> None:
    records = _project({**GREEN, "Full Check": "failure"}, (UNNAMED,))

    assert [record.comparison.classification for record in records] == [
        ShadowComparisonClassification.UNATTRIBUTED_FAILURE
    ]


def test_green_gate_does_not_vouch_for_an_own_job_that_did_not_succeed() -> None:
    assert _project({**GREEN, "Backend tests": "skipped"}) == ()


def test_contract_without_job_attribution_can_block_but_never_adds_positive_evidence() -> None:
    failed = _project(
        {**GREEN, "Backend tests": "failure", "Full Check": "failure"}, attributed=False
    )

    assert _project(GREEN, attributed=False) == ()
    assert [record.comparison.classification for record in failed] == [
        ShadowComparisonClassification.UNATTRIBUTED_FAILURE
    ]


@pytest.mark.parametrize("gate", ["skipped", "neutral", None])
def test_inconclusive_gate_produces_no_evidence(gate: str | None) -> None:
    assert _project({**GREEN, "Full Check": gate}) == ()


def test_timeout_foreign_subject_and_non_candidate_produce_no_evidence() -> None:
    projector = ShadowReconciliationProjector(FixedClock(NOW))
    claim = _claim(_context((BOUND,)))
    outcomes = _observe(tuple(GREEN.items())).job_outcomes

    assert projector.project(claim, convergence_failure(claim, "deadline_exceeded"), ()) == ()
    assert (
        projector.project(claim, ReconciliationResult("another-subject", "success", ()), outcomes)
        == ()
    )
    assert (
        projector.project(
            _claim(None), ReconciliationResult(SUBJECT.subject_id, "success", ()), outcomes
        )
        == ()
    )


def _project_every_retained_outcome(metrics: RuntimeMetrics) -> None:
    failed = {**GREEN, "Backend tests": "failure", "Full Check": "failure"}
    _project(GREEN, metrics=metrics)
    _project(failed, metrics=metrics)
    _project(failed, (UNNAMED,), metrics=metrics)


def _project(
    jobs: Mapping[str, str | None] | tuple[tuple[str, str], ...],
    bindings: tuple[OmittedSignalJobs, ...] = (BOUND,),
    *,
    attributed: bool = True,
    metrics: RuntimeMetrics | None = None,
    limits: FullCiJobLimits = LIMITS,
    run_seconds: Mapping[str, int] | None = None,
    without_runner: Set[str] = frozenset(),
) -> tuple[ShadowEvidenceRecord, ...]:
    """Run the real provider projection, classifier and evidence projector together."""
    claim = _claim(_context(bindings, attributed=attributed, limits=limits))
    outcome = _observe(
        tuple(jobs.items()) if isinstance(jobs, Mapping) else jobs, run_seconds, without_runner
    )
    observations = outcome.observations
    result = reconcile(
        ReconciliationInput(
            ReconciliationSnapshot(SUBJECT, claim.contract, len(observations), observations)
        )
    )
    return ShadowReconciliationProjector(FixedClock(NOW), metrics).project(
        claim, result, outcome.job_outcomes
    )


def _observe(
    jobs: tuple[tuple[str, str | None], ...],
    run_seconds: Mapping[str, int] | None = None,
    without_runner: Set[str] = frozenset(),
) -> ProviderAttemptObservation:
    observer = GitHubActionsReconciliationObserver(cast(InstallationTransportFactory, object()))
    outcome = observer.project(
        SUBJECT,
        (GATE,),
        tuple(
            ProviderJob(
                job_id=index,
                name=name,
                status="in_progress" if conclusion is None else "completed",
                conclusion=cast(WorkflowConclusion | None, conclusion),
                head_sha=SUBJECT.head_sha,
                started_at=NOW,
                completed_at=(
                    None
                    if conclusion is None
                    else NOW + timedelta(seconds=(run_seconds or {}).get(name, 45))
                ),
                labels=(),
                runner=(
                    RunnerIdentity(None, None, None, None)
                    if name in without_runner
                    else RunnerIdentity(index, f"runner-{index}", None, None)
                ),
            )
            for index, (name, conclusion) in enumerate(jobs, start=1)
        ),
    )
    assert isinstance(outcome, ProviderAttemptObservation)
    return outcome


def _context(
    bindings: tuple[OmittedSignalJobs, ...],
    *,
    attributed: bool = True,
    limits: FullCiJobLimits = LIMITS,
) -> CandidateEvidenceContext:
    return CandidateEvidenceContext(
        profile_id=PROFILE.profile_id,
        repository="example-org/ci-coordinator",
        config_epoch="epoch-1",
        policy_hash="policy-1",
        diff_hash="diff-1",
        graph_hash="graph-1",
        baseline_plan_id="full-ci-1",
        candidate_plan_id="candidate-1",
        omitted_signals=tuple(OmittedSignal(item.signal_id, item.signal_id) for item in bindings),
        omitted_signal_jobs=bindings if attributed else None,
        job_limits=limits if attributed else None,
    )


def _claim(context: CandidateEvidenceContext | None) -> ReconciliationAttemptClaim:
    policy = ReconciliationConvergencePolicy()
    acquired = acquire_reconciliation_claim(
        initial_convergence_state(NOW, policy),
        SUBJECT,
        ReconciliationContract((GATE,), (), context),
        0,
        worker_id="a" * 64,
        now=NOW,
        policy=policy,
    )
    assert isinstance(acquired, ReconciliationClaimAcquired)
    return acquired.claim


def _unsafe(metrics: RuntimeMetrics) -> float:
    return prometheus_samples(metrics)[("ci_coordinator_shadow_unsafe_omissions_total", ())]

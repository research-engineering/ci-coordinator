"""Project terminal Full CI signal outcomes into immutable shadow evidence."""

from __future__ import annotations

from typing import Final, Literal

from ci_coordinator.execution_orchestration import UNKNOWN_FULL_CI_JOB_LIMITS, FullCiJobLimits
from ci_coordinator.kernel import Clock
from ci_coordinator.observability import RuntimeMetrics
from ci_coordinator.reconciliation import (
    OmittedSignalJobs,
    ProviderJobOutcome,
    ReconciliationAttemptClaim,
    ReconciliationFinding,
    ReconciliationResult,
    SignalConclusion,
)
from ci_coordinator.shadow_mode import (
    CoverageRelation,
    FullCiObservation,
    FullCiResult,
    ShadowCandidate,
    ShadowEvidenceRecord,
    compare_full_ci,
)

type _JobConclusion = SignalConclusion | Literal["possibly_timed_out"] | None
type _JobConclusions = dict[str, tuple[_JobConclusion, ...]]

_FAILED_JOB_CONCLUSIONS: Final[frozenset[_JobConclusion]] = frozenset({"failure", "timed_out"})
_SETTLED_JOB_CONCLUSIONS: Final[frozenset[_JobConclusion]] = frozenset(
    {"success", "skipped", "neutral"}
)


class ShadowReconciliationProjector:
    """Build per-omission evidence only from conclusive, attributable Full CI outcomes."""

    def __init__(self, clock: Clock, runtime_metrics: RuntimeMetrics | None = None) -> None:
        self._clock = clock
        self._runtime_metrics = runtime_metrics

    def project(
        self,
        claim: ReconciliationAttemptClaim,
        result: ReconciliationResult,
        job_outcomes: tuple[ProviderJobOutcome, ...],
    ) -> tuple[ShadowEvidenceRecord, ...]:
        context = claim.contract.candidate_evidence
        if (
            context is None
            or result.subject_id != claim.subject.subject_id
            or result.state not in {"success", "failure"}
        ):
            return ()
        observed_at = self._clock.now()
        conclusions = _conclusions_by_job_name(
            job_outcomes, context.job_limits or UNKNOWN_FULL_CI_JOB_LIMITS
        )
        run_result = _full_ci_result(
            result, conclusions, {signal.job_name for signal in claim.contract.provider_signals}
        )
        if run_result is FullCiResult.MISSING:
            return ()
        bindings = {item.signal_id: item for item in context.omitted_signal_jobs or ()}
        records: list[ShadowEvidenceRecord] = []
        for signal in context.omitted_signals:
            full_ci_result = _surface_result(
                run_result, bindings.get(signal.signal_id), conclusions
            )
            if full_ci_result is FullCiResult.MISSING:
                continue
            candidate = ShadowCandidate(
                repo=context.repository,
                event=claim.subject.subject_id,
                base_sha=claim.subject.base_sha,
                head_sha=claim.subject.head_sha,
                config_epoch=context.config_epoch,
                policy_hash=context.policy_hash,
                diff_hash=context.diff_hash,
                graph_hash=context.graph_hash,
                baseline_plan=context.baseline_plan_id,
                candidate_plan=context.candidate_plan_id,
                surface=signal.signal_id,
                coverage_relation=CoverageRelation.COVERED,
                actual_full_ci_result=full_ci_result,
                unsafe_candidate=full_ci_result is FullCiResult.FAILED,
            )
            observation = FullCiObservation(
                repo=candidate.repo,
                event=candidate.event,
                base_sha=candidate.base_sha,
                head_sha=candidate.head_sha,
                config_epoch=candidate.config_epoch,
                policy_hash=candidate.policy_hash,
                diff_hash=candidate.diff_hash,
                graph_hash=candidate.graph_hash,
                baseline_plan=candidate.baseline_plan,
                candidate_plan=candidate.candidate_plan,
                actual_full_ci_result=full_ci_result,
            )
            comparison = compare_full_ci(candidate, observation)
            if self._runtime_metrics is not None:
                self._runtime_metrics.shadow_comparison(comparison.classification)
            records.append(
                ShadowEvidenceRecord(
                    profile_id=context.profile_id,
                    observed_at=observed_at,
                    comparison=comparison,
                )
            )
        return tuple(records)


def _full_ci_result(
    result: ReconciliationResult, conclusions: _JobConclusions, gate_names: set[str]
) -> FullCiResult:
    """Separate a failed validation from a run that was stopped before its verdict."""
    if result.state == "success":
        return FullCiResult.PASSED
    if not any(_is_conclusive_failure(finding) for finding in result.findings):
        return FullCiResult.MISSING
    gates = {item for name in gate_names for item in conclusions.get(name, ())}
    others = {
        item for name, items in conclusions.items() if name not in gate_names for item in items
    }
    if others & (_FAILED_JOB_CONCLUSIONS | {"possibly_timed_out"}) or (
        gates == {"failure"} and others <= _SETTLED_JOB_CONCLUSIONS
    ):
        return FullCiResult.FAILED
    return FullCiResult.MISSING


def _surface_result(
    run_result: FullCiResult,
    jobs: OmittedSignalJobs | None,
    conclusions: _JobConclusions,
) -> FullCiResult:
    """Decide one omitted surface only from the jobs that execute it in this run."""
    if jobs is None:
        # The contract predates job attribution: it cannot prove what this run executed.
        return (
            FullCiResult.MISSING
            if run_result is FullCiResult.PASSED
            else FullCiResult.FAILED_UNATTRIBUTED
        )
    own = tuple(conclusions.get(name, ()) for name in jobs.job_names)
    if run_result is FullCiResult.PASSED:
        return (
            FullCiResult.PASSED
            if all(matches == ("success",) for matches in own)
            else FullCiResult.MISSING
        )
    if any(len(matches) == 1 and matches[0] in _FAILED_JOB_CONCLUSIONS for matches in own):
        return FullCiResult.FAILED
    if not jobs.complete or any(
        len(matches) != 1 or matches[0] == "possibly_timed_out" for matches in own
    ):
        return FullCiResult.FAILED_UNATTRIBUTED
    return FullCiResult.MISSING


def _conclusions_by_job_name(
    outcomes: tuple[ProviderJobOutcome, ...], limits: FullCiJobLimits
) -> _JobConclusions:
    conclusions: _JobConclusions = {}
    for outcome in outcomes:
        conclusions[outcome.job_name] = (
            *conclusions.get(outcome.job_name, ()),
            _conclusion(outcome, limits),
        )
    return conclusions


def _conclusion(outcome: ProviderJobOutcome, limits: FullCiJobLimits) -> _JobConclusion:
    """Tell a job the provider stopped at its own time limit from one that was cancelled."""
    if (
        outcome.conclusion != "cancelled"
        or outcome.run_seconds is None
        or not limits.reached_by(outcome.job_name, outcome.run_seconds)
    ):
        return outcome.conclusion
    return "timed_out" if limits.is_known(outcome.job_name) else "possibly_timed_out"


def _is_conclusive_failure(finding: ReconciliationFinding) -> bool:
    return finding.kind == "failed_expected_signal"

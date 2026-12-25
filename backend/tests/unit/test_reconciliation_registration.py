from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Never

import pytest
from package_b_support import (
    NATIVE_WORKFLOW_PATH,
    make_input,
    make_job_per_witness_catalog,
    make_native_workflow_target,
    make_policy,
)
from planning_command_support import dynamic_plan_command as _command

from ci_coordinator.app.reconciliation_registration import (
    DurableReconciliationRegistrar,
    bind_observed_omissions,
)
from ci_coordinator.execution_orchestration import FullCiJobLimits, ProviderSignal
from ci_coordinator.kernel import hash_object
from ci_coordinator.planning_core import DeterministicPlan, plan
from ci_coordinator.reconciliation import (
    OmittedSignalJobs,
    PlanningEvidenceContext,
    ReconciliationAttemptClaim,
    ReconciliationContract,
    ReconciliationResult,
    ReconciliationSnapshot,
    ReconciliationSubject,
    SubjectRegistered,
    SubjectRegistrationConflict,
)
from ci_coordinator.reconciliation.observation import SignalObservation
from ci_coordinator.repo_context import DependencyGraphNode, DiffFileChangeInput, PlanningInput
from ci_coordinator.validation_contract import ValidationCatalog
from ci_coordinator.verification_core import VerifiedPlan, verify

NOW = datetime(2026, 7, 15, tzinfo=UTC)
ROLLOUT_PROFILE_ID = "c" * 64
BACKEND_JOBS = OmittedSignalJobs("backend-tests", ("Backend",), True)
JOB_LIMITS = FullCiJobLimits((("Backend", 30),), 45)
PROVIDER_SIGNALS = (
    ProviderSignal.derive(
        execution_profile_id="python-314",
        shard_id="ci_shard_22222222222222222222222222222222",
    ),
    ProviderSignal.derive(
        execution_profile_id="python-313",
        shard_id="ci_shard_11111111111111111111111111111111",
    ),
)


class _Persistence:
    def __init__(self, mode: str = "registered") -> None:
        self.mode = mode
        self.calls: list[tuple[ReconciliationSubject, ReconciliationContract]] = []

    async def register_subject(
        self,
        subject: ReconciliationSubject,
        contract: ReconciliationContract,
    ) -> SubjectRegistered | SubjectRegistrationConflict:
        self.calls.append((subject, contract))
        if self.mode == "failure":
            raise RuntimeError("database unavailable")
        if self.mode == "cancel":
            raise asyncio.CancelledError
        snapshot = ReconciliationSnapshot(subject, contract, 0, ())
        if self.mode == "conflict":
            return SubjectRegistrationConflict(snapshot)
        return SubjectRegistered(snapshot)

    async def load_snapshot(self, claim: ReconciliationAttemptClaim) -> Never:
        del claim
        raise AssertionError("not used")

    async def append_observations(
        self,
        claim: ReconciliationAttemptClaim,
        expected_revision: int,
        observations: tuple[SignalObservation, ...],
    ) -> Never:
        del claim, expected_revision, observations
        raise AssertionError("not used")

    async def record_result(
        self,
        claim: ReconciliationAttemptClaim,
        expected_revision: int,
        result: ReconciliationResult,
    ) -> Never:
        del claim, expected_revision, result
        raise AssertionError("not used")

    async def defer_claim(
        self,
        claim: ReconciliationAttemptClaim,
    ) -> Never:
        del claim
        raise AssertionError("not used")


def test_registration_binds_request_to_exact_provider_signals_and_omissions() -> None:
    persistence = _Persistence()
    registrar = DurableReconciliationRegistrar(persistence, ROLLOUT_PROFILE_ID)
    verified = _verified_plan()

    admitted = asyncio.run(
        registrar.register(
            _command(NOW),
            verified,
            full_ci=False,
            provider_signals=PROVIDER_SIGNALS,
        )
    )

    assert admitted is True
    subject, contract = persistence.calls[0]
    assert subject.repository_id == 200
    assert subject.head_sha == "b" * 40
    assert contract.provider_signals == tuple(
        sorted(PROVIDER_SIGNALS, key=lambda signal: signal.signal_id)
    )
    assert tuple(signal.signal_id for signal in contract.omitted_signals) == ("backend-tests",)
    assert contract.candidate_evidence is None
    assert contract.planning_evidence is not None
    assert contract.planning_evidence.request_hash == hash_object(
        _command(NOW).request.identity_mapping()
    )
    assert contract.planning_evidence.verified_plan_id == verified.execution_plan_id
    assert contract.planning_evidence.planner_version == "planning-core/v2"
    assert contract.planning_evidence.verifier_version == "verification-core/v1"


def test_registration_retains_the_identity_of_the_diff_and_graph_a_plan_used() -> None:
    guide = DiffFileChangeInput(path="docs/guide.md", status="modified")
    used = make_input(guide)
    evidence = _registered_planning_evidence(used)
    other_diff = _registered_planning_evidence(
        make_input(DiffFileChangeInput(path="docs/guide.md", status="modified", additions=1))
    )
    other_graph = _registered_planning_evidence(
        make_input(
            guide,
            graph_nodes=(
                *used.dependency_graph.nodes,
                DependencyGraphNode("docs/other.md", (), ("docs",)),
            ),
        )
    )

    assert evidence == _registered_planning_evidence(make_input(guide))
    assert evidence.diff_hash == hash_object(used.diff.to_identity_mapping())
    assert evidence.graph_hash == used.dependency_graph.graph_hash
    assert evidence.diff_hash != other_diff.diff_hash
    assert (evidence.diff_hash, evidence.policy_hash) == (
        other_graph.diff_hash,
        other_graph.policy_hash,
    )
    assert evidence.graph_hash != other_graph.graph_hash
    assert len({item.verified_plan_hash for item in (evidence, other_diff, other_graph)}) == 3


@pytest.mark.parametrize(
    ("foreign_profiles", "measured"),
    [((), True), (("backend",), False)],
    ids=["same-workflow", "another-workflow"],
)
def test_omission_outside_the_observed_workflow_is_not_measured(
    foreign_profiles: tuple[str, ...], measured: bool
) -> None:
    verified = _verified_plan(make_job_per_witness_catalog())
    target = make_native_workflow_target(verified, foreign_profiles=foreign_profiles)
    named = _named_jobs("backend", "default", "docs")

    # backend-tests also needs the shared witness that this workflow does execute.
    assert bind_observed_omissions(verified, target, named) == ((BACKEND_JOBS,) if measured else ())


def test_registration_conflict_withholds_selected_execution() -> None:
    registrar = DurableReconciliationRegistrar(_Persistence("conflict"), ROLLOUT_PROFILE_ID)

    admitted = asyncio.run(
        registrar.register(
            _command(NOW),
            _verified_plan(),
            full_ci=False,
            provider_signals=PROVIDER_SIGNALS,
        )
    )

    assert admitted is False


@pytest.mark.parametrize(
    ("mode", "error"), [("cancel", asyncio.CancelledError), ("failure", RuntimeError)]
)
def test_registration_errors_reach_the_caller_failure_boundary(
    mode: str, error: type[BaseException]
) -> None:
    registrar = DurableReconciliationRegistrar(_Persistence(mode), ROLLOUT_PROFILE_ID)

    with pytest.raises(error):
        asyncio.run(
            registrar.register(
                _command(NOW),
                _verified_plan(),
                full_ci=False,
                provider_signals=PROVIDER_SIGNALS,
            )
        )


def test_registration_with_empty_provider_identity_fails_closed_before_persistence() -> None:
    persistence = _Persistence()
    registrar = DurableReconciliationRegistrar(persistence, ROLLOUT_PROFILE_ID)

    admitted = asyncio.run(
        registrar.register(
            _command(NOW),
            _verified_plan(),
            full_ci=False,
            provider_signals=(),
        )
    )

    assert admitted is False
    assert persistence.calls == []


def test_full_ci_contract_expects_candidate_omissions_to_execute() -> None:
    persistence = _Persistence()
    registrar = DurableReconciliationRegistrar(persistence, ROLLOUT_PROFILE_ID)

    admitted = asyncio.run(
        registrar.register(
            _command(NOW),
            _verified_plan(),
            full_ci=True,
            provider_signals=PROVIDER_SIGNALS,
            observed_omissions=(BACKEND_JOBS,),
            job_limits=JOB_LIMITS,
        )
    )

    assert admitted is True
    _, contract = persistence.calls[0]
    assert contract.provider_signals == tuple(
        sorted(PROVIDER_SIGNALS, key=lambda signal: signal.signal_id)
    )
    assert contract.omitted_signals == ()
    assert contract.candidate_evidence is not None
    assert contract.candidate_evidence.profile_id == ROLLOUT_PROFILE_ID
    assert contract.candidate_evidence.repository == "example-org/ci-coordinator"
    assert tuple(signal.signal_id for signal in contract.candidate_evidence.omitted_signals) == (
        "backend-tests",
    )
    assert contract.candidate_evidence.omitted_signal_jobs == (BACKEND_JOBS,)
    assert contract.candidate_evidence.job_limits == JOB_LIMITS


@pytest.mark.parametrize(
    ("full_ci", "observed_omissions"),
    [(True, ()), (False, (BACKEND_JOBS,))],
    ids=["unmeasured-full-ci", "counterfactual-selected"],
)
def test_only_a_measured_full_ci_run_carries_candidate_evidence(
    full_ci: bool, observed_omissions: tuple[OmittedSignalJobs, ...]
) -> None:
    persistence = _Persistence()

    admitted = asyncio.run(
        DurableReconciliationRegistrar(persistence, ROLLOUT_PROFILE_ID).register(
            _command(NOW),
            _verified_plan(),
            full_ci=full_ci,
            provider_signals=PROVIDER_SIGNALS,
            observed_omissions=observed_omissions,
        )
    )

    assert admitted is False
    assert persistence.calls == []


@pytest.mark.parametrize(
    ("needs", "named", "expected"),
    [
        (
            {},
            ("backend", "default", "docs"),
            OmittedSignalJobs("backend-tests", ("Backend",), True),
        ),
        ({}, ("default", "docs"), OmittedSignalJobs("backend-tests", (), False)),
        (
            {"docs": ("backend",)},
            ("backend", "default", "docs"),
            OmittedSignalJobs("backend-tests", (), True),
        ),
    ],
    ids=["own-job", "unnamed-own-job", "job-the-candidate-runs"],
)
def test_omission_binds_only_jobs_the_candidate_would_not_run(
    needs: dict[str, tuple[str, ...]],
    named: tuple[str, ...],
    expected: OmittedSignalJobs,
) -> None:
    verified = _verified_plan(make_job_per_witness_catalog())
    target = make_native_workflow_target(verified, needs=needs)

    assert bind_observed_omissions(verified, target, _named_jobs(*named)) == (expected,)


def _named_jobs(*job_ids: str) -> tuple[ProviderSignal, ...]:
    return tuple(
        ProviderSignal.declared_native(
            workflow_path=NATIVE_WORKFLOW_PATH, job_id=job_id, job_name=job_id.capitalize()
        )
        for job_id in job_ids
    )


def _registered_planning_evidence(planning_input: PlanningInput) -> PlanningEvidenceContext:
    persistence = _Persistence()
    admitted = asyncio.run(
        DurableReconciliationRegistrar(persistence, ROLLOUT_PROFILE_ID).register(
            _command(NOW),
            _verified(planning_input),
            full_ci=False,
            provider_signals=PROVIDER_SIGNALS,
        )
    )
    assert admitted is True
    evidence = persistence.calls[0][1].planning_evidence
    assert evidence is not None
    return evidence


def _verified_plan(catalog: ValidationCatalog | None = None) -> VerifiedPlan:
    return _verified(
        make_input(DiffFileChangeInput(path="docs/guide.md", status="modified")), catalog
    )


def _verified(
    planning_input: PlanningInput, catalog: ValidationCatalog | None = None
) -> VerifiedPlan:
    policy = make_policy(catalog=catalog)
    candidate = plan(planning_input, policy)
    assert isinstance(candidate, DeterministicPlan)
    return verify(planning_input, policy, candidate)

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal, cast

import pytest

from ci_coordinator.ci_economics import ProviderAttemptDeferred, ProviderAttemptSnapshot
from ci_coordinator.ci_economics.measurement import derive_attempt_measurements
from ci_coordinator.ci_economics.model import AttemptIdentity
from ci_coordinator.ci_economics.sources import ProviderRunCollectionSource
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.execution_orchestration.provider_signal import ProviderSignal
from ci_coordinator.integrations.github import reconciliation_observer
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.ci_economics_provider import GitHubCiEconomicsProvider
from ci_coordinator.integrations.github.contracts import (
    GitHubPaginationEvidence,
    GitHubRequest,
    GitHubResponse,
    GitHubTransportFailure,
    GitHubTransportResult,
)
from ci_coordinator.integrations.github.reconciliation_observer import (
    GitHubActionsReconciliationObserver,
    GitHubReconciliationObservationError,
    ObservationFailureReason,
    ReconciliationObserverLimits,
)
from ci_coordinator.integrations.github.reconciliation_observer_decoding import ProviderJob
from ci_coordinator.integrations.github.reconciliation_observer_pagination import next_page_number
from ci_coordinator.kernel import hash_object
from ci_coordinator.reconciliation import (
    ProviderAttemptObservation,
    ProviderJobOutcome,
    ProviderSignalAmbiguity,
    ReconciliationSubject,
    SignalConclusion,
)

REPOSITORY_ID = 202
WORKFLOW_RUN_ID = 303
RUN_ATTEMPT = 2
ATTEMPT_PATH = "/repos/acme/service/actions/runs/303/attempts/2"
JOBS_PATH = f"{ATTEMPT_PATH}/jobs"
SUBJECT = ReconciliationSubject.create(
    installation_id=101,
    repository_id=REPOSITORY_ID,
    event_name="push",
    ref="refs/heads/main",
    base_sha="a" * 40,
    head_sha="b" * 40,
    workflow_run_id=WORKFLOW_RUN_ID,
    run_attempt=RUN_ATTEMPT,
)
SIGNAL = ProviderSignal.derive(
    execution_profile_id="python-313",
    shard_id="ci_shard_0123456789abcdef0123456789abcdef",
)
OTHER_SIGNAL = ProviderSignal.derive(
    execution_profile_id="container",
    shard_id="ci_shard_fedcba9876543210fedcba9876543210",
)
SIGNALS = (SIGNAL,)
TWO_SIGNALS = tuple(sorted((SIGNAL, OTHER_SIGNAL), key=lambda item: item.signal_id))
SOURCE = ProviderRunCollectionSource(
    AttemptIdentity(
        RepositoryScope(SUBJECT.installation_id, SUBJECT.repository_id),
        SUBJECT.workflow_run_id,
        SUBJECT.run_attempt,
        SUBJECT.head_sha,
    ),
    datetime(2026, 9, 4, 12, tzinfo=UTC),
    GITHUB_API_VERSION,
    "e" * 64,
)


@dataclass
class _Transport:
    handler: Callable[[GitHubRequest], GitHubTransportResult | BaseException]
    requests: list[GitHubRequest] = field(default_factory=list)

    async def send(self, request: GitHubRequest) -> GitHubTransportResult:
        self.requests.append(request)
        result = self.handler(request)
        if isinstance(result, BaseException):
            raise result
        return result


@dataclass
class _Factory:
    transport: _Transport
    installations: list[int] = field(default_factory=list)
    bindings: list[tuple[int, int | None]] = field(default_factory=list)

    def for_installation(self, installation_id: int, *, repository_id: int | None) -> _Transport:
        self.installations.append(installation_id)
        self.bindings.append((installation_id, repository_id))
        return self.transport


def test_exact_subject_binding_produces_only_exact_contract_observations() -> None:
    jobs = [
        _job(1, SIGNAL.job_name, "completed", "success"),
        _job(2, "Configured omitted obligation", "queued", None),
        _job(3, "Unrelated", "completed", "failure"),
    ]
    transport = _Transport(_complete_handler(jobs))
    factory = _Factory(transport)

    outcome = asyncio.run(_observer(factory).poll(SUBJECT, SIGNALS))

    assert isinstance(outcome, ProviderAttemptObservation)
    observations = outcome.observations
    assert factory.installations == [SUBJECT.installation_id]
    assert factory.bindings == [(101, 202)]
    assert [request.path for request in transport.requests] == [
        f"/repositories/{REPOSITORY_ID}",
        JOBS_PATH,
    ]
    assert [(item.name, item.value) for item in transport.requests[1].query] == [
        ("page", "1"),
        ("per_page", "100"),
    ]
    assert outcome.job_outcomes == (
        ProviderJobOutcome(SIGNAL.job_name, "success", 120),
        ProviderJobOutcome("Configured omitted obligation", None),
        ProviderJobOutcome("Unrelated", "failure", 120),
    )
    assert [observation.signal_id for observation in observations] == [SIGNAL.signal_id]
    assert observations[0].status == "completed"
    assert observations[0].conclusion == "success"
    assert all(observation.workflow_run_id == WORKFLOW_RUN_ID for observation in observations)
    assert all(observation.run_attempt == RUN_ATTEMPT for observation in observations)
    assert observations[0].provider_job_id == 1
    assert observations[0].observation_id == "github_job_" + hash_object(
        {
            "provider": "github",
            "subjectId": SUBJECT.subject_id,
            "repositoryId": REPOSITORY_ID,
            "workflowRunId": WORKFLOW_RUN_ID,
            "runAttempt": RUN_ATTEMPT,
            "providerJobId": 1,
            "status": "completed",
            "conclusion": "success",
        }
    )


def test_attempt_entrypoint_retains_exact_provider_binding_without_reconciliation() -> None:
    jobs = [_job(1, SIGNAL.job_name, "completed", "success")]
    transport = _Transport(_complete_handler(jobs))
    factory = _Factory(transport)
    attempt = AttemptIdentity(
        RepositoryScope(101, REPOSITORY_ID), WORKFLOW_RUN_ID, RUN_ATTEMPT, SUBJECT.head_sha
    )

    observed = asyncio.run(_observer(factory).load_attempt_identity(attempt))

    assert [job.job_id for job in observed] == [1]
    assert observed[0].head_sha == attempt.head_sha
    assert factory.installations == [101]
    assert factory.bindings == [(101, 202)]
    assert [request.path for request in transport.requests] == [
        f"/repositories/{REPOSITORY_ID}",
        JOBS_PATH,
    ]


@pytest.mark.parametrize("length", [40, 41, 64])
def test_legacy_subject_reader_keeps_its_existing_sha_domain(length: int) -> None:
    subject = ReconciliationSubject.create(
        installation_id=SUBJECT.installation_id,
        repository_id=SUBJECT.repository_id,
        event_name=SUBJECT.event_name,
        ref=SUBJECT.ref,
        base_sha=SUBJECT.base_sha,
        head_sha="b" * length,
        workflow_run_id=SUBJECT.workflow_run_id,
        run_attempt=SUBJECT.run_attempt,
    )
    transport = _Transport(_complete_handler([]))
    factory = _Factory(transport)

    assert asyncio.run(_observer(factory).load_attempt(subject)) == ()
    assert factory.installations == [SUBJECT.installation_id]
    assert factory.bindings == [(101, 202)]
    assert [request.path for request in transport.requests] == [
        f"/repositories/{REPOSITORY_ID}",
        JOBS_PATH,
    ]


@pytest.mark.parametrize("value", [SUBJECT, None, "303/2"])
def test_attempt_entrypoint_rejects_foreign_nominal_values_before_io(value: object) -> None:
    transport = _Transport(_complete_handler([]))
    factory = _Factory(transport)

    with pytest.raises(TypeError, match="exact attempt identity"):
        asyncio.run(_observer(factory).load_attempt_identity(cast(AttemptIdentity, value)))
    assert not factory.installations
    assert not transport.requests


@pytest.mark.parametrize("path", [JOBS_PATH, "/repositories/202/actions/runs/303/attempts/2/jobs"])
@pytest.mark.parametrize("entrypoint", ["subject", "attempt"])
def test_jobs_are_read_through_exact_bounded_pagination(path: str, entrypoint: str) -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        page = dict((item.name, item.value) for item in request.query)["page"]
        if page == "1":
            return _response(
                _jobs_body(
                    [_job(1, SIGNAL.job_name, "completed", "success")],
                    total_count=2,
                ),
                pagination=_next_page(2, path=path),
            )
        assert page == "2", f"unexpected jobs page: {page}"
        return _response(
            _jobs_body(
                [_job(2, OTHER_SIGNAL.job_name, "completed", "failure")],
                total_count=2,
            )
        )

    transport = _Transport(handler)

    observer = _observer(_Factory(transport))
    if entrypoint == "subject":
        outcome = asyncio.run(observer.poll(SUBJECT, TWO_SIGNALS))
        assert isinstance(outcome, ProviderAttemptObservation)
        observations = outcome.observations
        assert [observation.signal_id for observation in observations] == [
            signal.signal_id for signal in TWO_SIGNALS
        ]
        assert {observation.provider_job_id for observation in observations} == {1, 2}
    else:
        attempt = AttemptIdentity(
            RepositoryScope(101, REPOSITORY_ID), WORKFLOW_RUN_ID, RUN_ATTEMPT, SUBJECT.head_sha
        )
        jobs = asyncio.run(observer.load_attempt_identity(attempt))
        assert [job.job_id for job in jobs] == [1, 2]
        assert all(job.head_sha == attempt.head_sha for job in jobs)
    assert [request.path for request in transport.requests] == [
        f"/repositories/{REPOSITORY_ID}",
        JOBS_PATH,
        JOBS_PATH,
    ]
    assert [
        tuple((item.name, item.value) for item in request.query)
        for request in transport.requests[1:]
    ] == [
        (("page", "1"), ("per_page", "100")),
        (("page", "2"), ("per_page", "100")),
    ]


def test_attempt_alias_oracle_rejects_a_missing_repository_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def omit_identity(
        pagination: GitHubPaginationEvidence,
        *,
        expected_path: str,
        current_page: int,
        page_size: int,
        repository_id: int | None = None,
    ) -> int | None:
        assert repository_id == REPOSITORY_ID
        return next_page_number(
            pagination,
            expected_path=expected_path,
            current_page=current_page,
            page_size=page_size,
            repository_id=None,
        )

    path = "/repositories/202/actions/runs/303/attempts/2/jobs"
    test_jobs_are_read_through_exact_bounded_pagination(path, "attempt")
    with monkeypatch.context() as patch:
        # noinspection PyUnresolvedReferences
        patch.setattr(reconciliation_observer, "next_page_number", omit_identity)
        test_jobs_are_read_through_exact_bounded_pagination(JOBS_PATH, "attempt")
        with pytest.raises(GitHubReconciliationObservationError) as rejected:
            test_jobs_are_read_through_exact_bounded_pagination(path, "attempt")
        assert rejected.value.reason is ObservationFailureReason.JOBS_TRUNCATED
    test_jobs_are_read_through_exact_bounded_pagination(path, "attempt")


def test_repository_id_mismatch_stops_before_job_lookup() -> None:
    transport = _Transport(lambda _: _response(_repository_body(repository_id=REPOSITORY_ID + 1)))

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.REPOSITORY_MISMATCH
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "body",
    [
        b'{"id":202,"id":202,"name":"service","full_name":"acme/service","owner":{"login":"acme"}}',
        b'{"id":202,"name":"service","full_name":"other/service","owner":{"login":"acme"}}',
        b"not-json",
    ],
    ids=["duplicate-key", "inconsistent-full-name", "invalid-json"],
)
def test_malformed_repository_identity_fails_closed(body: bytes) -> None:
    transport = _Transport(lambda _: _response(body))

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.REPOSITORY_MALFORMED


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [
        ("unknown", None),
        ("completed", "unknown"),
        ("completed", None),
        ("queued", "success"),
    ],
)
def test_unsupported_or_inconsistent_job_state_fails_closed(
    status: str,
    conclusion: str | None,
) -> None:
    transport = _Transport(_complete_handler([_job(1, SIGNAL.job_name, status, conclusion)]))

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.JOBS_MALFORMED


@pytest.mark.parametrize("conclusion", ["action_required", "stale", "startup_failure"])
def test_documented_unclassified_failure_conclusions_remain_terminal_failure(
    conclusion: str,
) -> None:
    transport = _Transport(_complete_handler([_job(1, SIGNAL.job_name, "completed", conclusion)]))

    outcome = asyncio.run(_observer(_Factory(transport)).poll(SUBJECT, SIGNALS))

    assert isinstance(outcome, ProviderAttemptObservation)
    observations = outcome.observations
    assert observations[0].status == "completed"
    assert observations[0].conclusion == "unknown"


def test_job_run_id_mismatch_fails_closed() -> None:
    mismatched = _job(1, SIGNAL.job_name, "completed", "success")
    mismatched["run_id"] = WORKFLOW_RUN_ID + 1
    transport = _Transport(_complete_handler([mismatched]))

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.JOBS_MALFORMED


@pytest.mark.parametrize("conclusion", ["skipped", "cancelled"])
@pytest.mark.parametrize(
    ("completed_at", "run_seconds"),
    [("2026-09-04T12:00:00Z", 0), ("2026-09-04T11:59:59Z", None)],
    ids=["ordered", "reversed"],
)
def test_time_order_of_an_unrelated_job_does_not_change_the_observed_outcome(
    conclusion: SignalConclusion, completed_at: str, run_seconds: int | None
) -> None:
    unstarted = {**_job(2, "Unrelated", "completed", conclusion), "completed_at": completed_at}
    transport = _Transport(
        _complete_handler([_job(1, SIGNAL.job_name, "completed", "success"), unstarted])
    )

    outcome = asyncio.run(_observer(_Factory(transport)).poll(SUBJECT, SIGNALS))

    assert isinstance(outcome, ProviderAttemptObservation)
    assert [(item.signal_id, item.conclusion) for item in outcome.observations] == [
        (SIGNAL.signal_id, "success")
    ]
    assert outcome.job_outcomes == (
        ProviderJobOutcome(SIGNAL.job_name, "success", 120),
        ProviderJobOutcome("Unrelated", conclusion, run_seconds),
    )


@pytest.mark.parametrize(
    "foreign", [{"run_id": WORKFLOW_RUN_ID + 1}, {"head_sha": "c" * 40}], ids=["run", "head"]
)
def test_reversed_job_times_do_not_relax_the_exact_run_binding(foreign: dict[str, object]) -> None:
    unstarted = {
        **_job(2, "Unrelated", "completed", "skipped"),
        "completed_at": "2026-09-04T11:59:59Z",
        **foreign,
    }
    transport = _Transport(
        _complete_handler([_job(1, SIGNAL.job_name, "completed", "success"), unstarted])
    )

    assert _poll_error(_Factory(transport)).reason is ObservationFailureReason.JOBS_MALFORMED


@pytest.mark.parametrize(
    ("completed_at", "known"),
    [("2026-09-04T12:00:00Z", True), ("2026-09-04T11:59:59Z", False)],
    ids=["ordered", "reversed"],
)
def test_duration_evidence_withholds_contradictory_job_times(
    completed_at: str, known: bool
) -> None:
    job = {**_job(1, "Unrelated", "completed", "skipped"), "completed_at": completed_at}
    observer = _observer(_Factory(_Transport(_complete_handler([job]))))
    attempt = AttemptIdentity(
        RepositoryScope(101, REPOSITORY_ID), WORKFLOW_RUN_ID, RUN_ATTEMPT, SUBJECT.head_sha
    )

    (loaded,) = asyncio.run(observer.load_attempt_identity(attempt))

    assert (loaded.started_at is not None, loaded.completed_at is not None) == (known, known)


def test_one_rerun_page_serves_outcomes_and_durations_under_separate_time_rules() -> None:
    """Outcomes keep every reported time; durations keep only the work of this attempt."""
    executed = _timed_job(1, SIGNAL.job_name, "success", "11:59:00", "12:00:00", "12:02:00")
    # A skipped job may end before it starts and belongs to no runner or runner group.
    skipped = {
        **_timed_job(2, "Skipped", "skipped", "12:02:01", "12:02:01", "12:02:00"),
        "runner_id": None,
        "runner_name": None,
        "runner_group_id": None,
        "runner_group_name": "",
    }
    # A partial rerun repeats an earlier job: a new creation time, the old result and interval.
    repeated = _timed_job(3, "Repeated", "cancelled", "11:59:00", "10:00:00", "11:00:00")
    observer = _observer(_Factory(_Transport(_complete_handler([executed, skipped, repeated]))))

    outcome = asyncio.run(observer.poll(SUBJECT, SIGNALS))
    snapshot = asyncio.run(GitHubCiEconomicsProvider(observer).load_stable(SOURCE))

    assert isinstance(outcome, ProviderAttemptObservation)
    assert outcome.job_outcomes == (
        ProviderJobOutcome(SIGNAL.job_name, "success", 120),
        ProviderJobOutcome("Skipped", "skipped", None),
        ProviderJobOutcome("Repeated", "cancelled", 3_600),
    )
    assert isinstance(snapshot, ProviderAttemptSnapshot)
    assert [job.timing.started_at is not None for job in snapshot.jobs] == [True, False, False]
    measured = derive_attempt_measurements(snapshot, ())
    # The executed job and the skipped one, which counts as zero; the repeated one stays unknown.
    for aggregate, value in ((measured.runner_occupancy, 120_000), (measured.queue, 60_000)):
        assert (aggregate.quality, aggregate.known_job_count, aggregate.total_job_count) == (
            "partial",
            2,
            3,
        )
        assert aggregate.known_value_ms == value
    assert measured.attempt_wall.quality == "unknown"


@pytest.mark.parametrize("reader", ["load_attempt", "load_attempt_identity"])
@pytest.mark.parametrize(
    ("foreign", "admitted"),
    [({}, True), ({"head_sha": "c" * 40}, False), ({"run_id": WORKFLOW_RUN_ID + 1}, False)],
    ids=["exact", "head", "run"],
)
def test_every_job_reader_admits_only_jobs_of_the_exact_commit_and_run(
    reader: Literal["load_attempt", "load_attempt_identity"],
    foreign: dict[str, object],
    admitted: bool,
) -> None:
    jobs = [
        _job(1, "Unrelated", "completed", "success"),
        {**_job(2, SIGNAL.job_name, "completed", "success"), **foreign},
    ]
    observer = _observer(_Factory(_Transport(_complete_handler(jobs))))
    attempt = AttemptIdentity(
        RepositoryScope(101, REPOSITORY_ID), WORKFLOW_RUN_ID, RUN_ATTEMPT, SUBJECT.head_sha
    )

    def read() -> tuple[ProviderJob, ...]:
        if reader == "load_attempt":
            return asyncio.run(observer.load_attempt(SUBJECT))
        return asyncio.run(observer.load_attempt_identity(attempt))

    if admitted:
        assert [job.job_id for job in read()] == [1, 2]
        return
    with pytest.raises(GitHubReconciliationObservationError) as rejected:
        read()
    assert rejected.value.reason is ObservationFailureReason.JOBS_MALFORMED


def test_projection_rejects_a_job_of_another_commit() -> None:
    observer = _observer(
        _Factory(_Transport(_complete_handler([_job(1, SIGNAL.job_name, "completed", "success")])))
    )
    jobs = asyncio.run(observer.load_attempt(SUBJECT))
    assert isinstance(observer.project(SUBJECT, SIGNALS, jobs), ProviderAttemptObservation)

    with pytest.raises(GitHubReconciliationObservationError) as rejected:
        observer.project(SUBJECT, SIGNALS, (replace(jobs[0], head_sha="c" * 40),))
    assert rejected.value.reason is ObservationFailureReason.PROVIDER_BINDING_MISMATCH


def test_two_jobs_matching_one_derived_name_are_terminal_ambiguity() -> None:
    transport = _Transport(
        _complete_handler(
            [
                _job(1, SIGNAL.job_name, "completed", "success"),
                _job(2, SIGNAL.job_name, "completed", "failure"),
            ]
        )
    )

    outcome = asyncio.run(_observer(_Factory(transport)).poll(SUBJECT, SIGNALS))

    assert outcome == ProviderSignalAmbiguity(SUBJECT.subject_id, SIGNAL)


def test_duplicate_provider_job_id_is_malformed() -> None:
    transport = _Transport(
        _complete_handler(
            [
                _job(1, SIGNAL.job_name, "completed", "success"),
                _job(1, "Unrelated", "completed", "failure"),
            ]
        )
    )

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.JOBS_MALFORMED


def test_matching_job_names_across_pages_are_terminal_ambiguity() -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        page = dict((item.name, item.value) for item in request.query)["page"]
        job_id = 1 if page == "1" else 2
        pagination = _next_page(2) if page == "1" else None
        return _response(
            _jobs_body(
                [_job(job_id, SIGNAL.job_name, "completed", "success")],
                total_count=2,
            ),
            pagination=pagination,
        )

    outcome = asyncio.run(_observer(_Factory(_Transport(handler))).poll(SUBJECT, SIGNALS))

    assert outcome == ProviderSignalAmbiguity(SUBJECT.subject_id, SIGNAL)


@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        (
            b'{"total_count":1,"jobs":[{"id":1,"id":1,"run_id":303,'
            b'"name":"Build","status":"completed","conclusion":"success"}]}'
        ),
        b'{"total_count":1,"jobs":{}}',
    ],
    ids=["invalid-json", "duplicate-key", "invalid-jobs-shape"],
)
def test_malformed_jobs_json_fails_closed(body: bytes) -> None:
    transport = _Transport(_complete_handler_body(body))

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.JOBS_MALFORMED


def test_provider_terminal_truncation_never_means_complete() -> None:
    transport = _Transport(
        _complete_handler_body(
            _jobs_body([_job(1, SIGNAL.job_name, "completed", "success")], total_count=2)
        )
    )

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.JOBS_TRUNCATED


def test_page_and_job_limits_fail_closed_before_unbounded_work() -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        return _response(
            _jobs_body(
                [_job(1, SIGNAL.job_name, "completed", "success")],
                total_count=2,
            ),
            pagination=_next_page(2),
        )

    page_limited = _observer(
        _Factory(_Transport(handler)),
        limits=ReconciliationObserverLimits(max_jobs=100),
    )
    job_limited = _observer(
        _Factory(
            _Transport(
                _complete_handler(
                    [
                        _job(1, SIGNAL.job_name, "completed", "success"),
                        _job(2, "Other", "completed", "success"),
                    ]
                )
            )
        ),
        limits=ReconciliationObserverLimits(max_jobs=1),
    )

    with pytest.raises(GitHubReconciliationObservationError) as page_error:
        asyncio.run(page_limited.poll(SUBJECT, SIGNALS))
    with pytest.raises(GitHubReconciliationObservationError) as job_error:
        asyncio.run(job_limited.poll(SUBJECT, SIGNALS))

    assert page_error.value.reason is ObservationFailureReason.JOBS_TRUNCATED
    assert job_error.value.reason is ObservationFailureReason.JOBS_TRUNCATED


def test_total_response_byte_budget_includes_repository_and_job_pages() -> None:
    repository_body = _repository_body()
    jobs_body = _jobs_body([_job(1, SIGNAL.job_name, "completed", "success")])
    observer = _observer(
        _Factory(_Transport(_complete_handler_body(jobs_body))),
        limits=ReconciliationObserverLimits(
            max_repository_response_bytes=len(repository_body),
            max_total_response_bytes=len(repository_body) + len(jobs_body) - 1,
        ),
    )

    with pytest.raises(GitHubReconciliationObservationError) as raised:
        asyncio.run(observer.poll(SUBJECT, SIGNALS))

    assert raised.value.reason is ObservationFailureReason.JOBS_TRUNCATED


def test_untrusted_next_page_identity_is_not_followed() -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        return _response(
            _jobs_body(
                [_job(1, SIGNAL.job_name, "completed", "success")],
                total_count=2,
            ),
            pagination=_next_page(2, path="/repos/other/service/actions/runs/303/attempts/2/jobs"),
        )

    transport = _Transport(handler)
    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.JOBS_TRUNCATED
    assert len(transport.requests) == 2


def test_transport_failures_are_redacted_and_fail_closed() -> None:
    failure = GitHubTransportFailure(kind="unavailable", message="secret provider detail")
    transport = _Transport(lambda _: failure)

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.PROVIDER_UNAVAILABLE
    assert str(error) == "GitHub reconciliation observation is unavailable"
    assert "secret" not in str(error)


def test_unexpected_transport_exception_is_not_misclassified_as_provider_unavailability() -> None:
    observer = _observer(_Factory(_Transport(lambda _: ValueError("adapter defect"))))

    with pytest.raises(ValueError, match="adapter defect"):
        asyncio.run(observer.poll(SUBJECT, SIGNALS))


def test_job_transport_failure_is_not_misreported_as_an_empty_observation() -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        return GitHubTransportFailure(kind="unavailable", message="provider unavailable")

    transport = _Transport(handler)

    error = _poll_error(_Factory(transport))

    assert error.reason is ObservationFailureReason.PROVIDER_UNAVAILABLE
    assert len(transport.requests) == 2


def _paged_handler(
    full_page_failure: GitHubTransportResult, *, failing_page: int = 1, total: int = 160
) -> Callable[[GitHubRequest], GitHubTransportResult]:
    """Serve every job page except one page of 100 jobs, which the provider cannot build."""
    jobs = [_job(1, SIGNAL.job_name, "completed", "success")]
    jobs += [_job(index, f"Job {index}", "completed", "success") for index in range(2, total + 1)]

    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        if request.operation == "actions.get_workflow_run_attempt":
            return _response(_json_bytes(_attempt()))
        page, size = _page_query(request)
        if (page, size) == (failing_page, 100):
            return full_page_failure
        pagination = _next_page(page + 1, page_size=size) if page * size < total else None
        return _response(
            _jobs_body(jobs[(page - 1) * size : page * size], total_count=total),
            pagination=pagination,
        )

    return handler


def _page_query(request: GitHubRequest) -> tuple[int, int]:
    query = {item.name: item.value for item in request.query}
    return int(query["page"]), int(query["per_page"])


def _rejected(status: int, api_version: str | None = GITHUB_API_VERSION) -> GitHubResponse:
    return GitHubResponse(
        status=status,
        api_version=api_version,
        headers=(),
        body=b"",
        pagination=GitHubPaginationEvidence.not_paginated(),
    )


@pytest.mark.parametrize(
    "failure",
    [
        GitHubTransportFailure(kind="timeout", message="timed out"),
        _rejected(502),
        _rejected(504),
        _rejected(502, api_version=None),
    ],
    ids=["client-timeout", "bad-gateway", "gateway-timeout", "unversioned-bad-gateway"],
)
@pytest.mark.parametrize("failing_page", [1, 2])
def test_jobs_are_read_again_in_smaller_pages_after_a_slow_full_page(
    failure: GitHubTransportResult, failing_page: int
) -> None:
    transport = _Transport(_paged_handler(failure, failing_page=failing_page))

    outcome = asyncio.run(_observer(_Factory(transport)).poll(SUBJECT, SIGNALS))

    assert isinstance(outcome, ProviderAttemptObservation)
    assert len(outcome.job_outcomes) == 160
    assert [item.conclusion for item in outcome.observations] == ["success"]
    full_pages = [(page, 100) for page in range(1, failing_page + 1)]
    assert [_page_query(request) for request in transport.requests[1:]] == [
        *full_pages,
        *((page, 25) for page in range(1, 8)),
    ]


def test_smaller_pages_still_admit_the_complete_job_limit() -> None:
    failure = GitHubTransportFailure(kind="timeout", message="timed out")

    def read(total: int) -> tuple[ProviderJob, ...]:
        observer = _observer(
            _Factory(_Transport(_paged_handler(failure, total=total))),
            limits=ReconciliationObserverLimits(max_jobs=510),
        )
        return asyncio.run(observer.load_attempt(SUBJECT))

    assert len(read(510)) == 510
    with pytest.raises(GitHubReconciliationObservationError) as raised:
        read(511)
    assert raised.value.reason is ObservationFailureReason.JOBS_TRUNCATED


def test_duration_evidence_survives_a_slow_full_page_within_the_same_bounds() -> None:
    failure = GitHubTransportFailure(kind="timeout", message="timed out")
    transport = _Transport(_paged_handler(failure, failing_page=2))

    snapshot = asyncio.run(
        GitHubCiEconomicsProvider(_observer(_Factory(transport))).load_stable(SOURCE)
    )

    assert isinstance(snapshot, ProviderAttemptSnapshot)
    assert len(snapshot.jobs) == 160
    job_pages = [_page_query(request) for request in transport.requests if request.query]
    assert job_pages == 2 * [(1, 100), (2, 100), *((page, 25) for page in range(1, 8))]


def test_smaller_pages_keep_the_bytes_of_the_attempt_status_in_the_budget() -> None:
    failure = GitHubTransportFailure(kind="timeout", message="timed out")
    measured = _Transport(_paged_handler(failure))
    consumed = 0

    def measure(request: GitHubRequest) -> GitHubTransportResult | BaseException:
        nonlocal consumed
        result = measured.handler(request)
        if isinstance(result, GitHubResponse):
            consumed += len(result.body)
        return result

    def read(limit: int) -> tuple[ProviderJob, ...]:
        limits = ReconciliationObserverLimits(
            max_repository_response_bytes=1_000, max_total_response_bytes=limit
        )
        observer = _observer(_Factory(_Transport(measure)), limits=limits)
        return asyncio.run(observer.load_attempt_identity(SOURCE.attempt, require_completed=True))

    assert len(read(8_388_608)) == 160
    complete_read = consumed
    assert len(read(complete_read)) == 160
    with pytest.raises(GitHubReconciliationObservationError) as raised:
        read(complete_read - 1)
    assert raised.value.reason is ObservationFailureReason.JOBS_TRUNCATED


@pytest.mark.parametrize(
    ("failure", "attempted_page_sizes"),
    [
        (GitHubTransportFailure(kind="timeout", message="timed out"), [100, 25]),
        (_rejected(500), [100, 25]),
        (GitHubTransportFailure(kind="unavailable", message="unavailable"), [100]),
        (_rejected(404), [100]),
        (_rejected(429), [100]),
    ],
    ids=["timeout", "server-error", "unavailable", "not-found", "rate-limited"],
)
def test_permanent_job_page_failure_stops_after_at_most_one_smaller_page(
    failure: GitHubTransportResult, attempted_page_sizes: list[int]
) -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        return failure

    transport = _Transport(handler)

    assert _poll_error(_Factory(transport)).reason is ObservationFailureReason.PROVIDER_UNAVAILABLE
    assert [_page_query(request)[1] for request in transport.requests[1:]] == attempted_page_sizes


def test_caller_cancellation_is_never_translated_into_provider_unavailability() -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult | BaseException:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        return asyncio.CancelledError()

    observer = _observer(_Factory(_Transport(handler)))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(observer.poll(SUBJECT, SIGNALS))


def test_ambiguous_contract_stops_before_provider_io() -> None:
    transport = _Transport(_complete_handler([]))
    observer = _observer(_Factory(transport))

    with pytest.raises(GitHubReconciliationObservationError) as raised:
        asyncio.run(observer.poll(SUBJECT, (SIGNAL, SIGNAL)))

    assert raised.value.reason is ObservationFailureReason.AMBIGUOUS_CONTRACT
    assert transport.requests == []


def test_provider_state_transition_changes_immutable_observation_identity() -> None:
    queued = _Transport(_complete_handler([_job(1, SIGNAL.job_name, "queued", None)]))
    completed = _Transport(_complete_handler([_job(1, SIGNAL.job_name, "completed", "success")]))

    first_outcome = asyncio.run(_observer(_Factory(queued)).poll(SUBJECT, SIGNALS))
    second_outcome = asyncio.run(_observer(_Factory(completed)).poll(SUBJECT, SIGNALS))
    assert isinstance(first_outcome, ProviderAttemptObservation)
    assert isinstance(second_outcome, ProviderAttemptObservation)
    first = first_outcome.observations[0]
    second = second_outcome.observations[0]

    assert first.observation_id != second.observation_id
    assert (first.status, first.conclusion) == ("in_progress", None)
    assert (second.status, second.conclusion) == ("completed", "success")


def test_unrelated_complete_jobs_are_not_fabricated_as_contract_observations() -> None:
    transport = _Transport(_complete_handler([_job(1, "Unrelated", "completed", "success")]))

    outcome = asyncio.run(_observer(_Factory(transport)).poll(SUBJECT, SIGNALS))

    assert isinstance(outcome, ProviderAttemptObservation)
    observations = outcome.observations
    assert observations == ()
    assert outcome.job_outcomes == (ProviderJobOutcome("Unrelated", "success", 120),)


def test_job_that_never_had_a_runner_reports_no_run_time() -> None:
    waited = {
        **_job(1, "Unrelated", "completed", "cancelled"),
        "runner_id": 0,
        "runner_name": "",
        "runner_group_id": 0,
        "runner_group_name": "",
    }

    outcome = asyncio.run(
        _observer(_Factory(_Transport(_complete_handler([waited])))).poll(SUBJECT, SIGNALS)
    )

    assert isinstance(outcome, ProviderAttemptObservation)
    assert outcome.job_outcomes == (ProviderJobOutcome("Unrelated", "cancelled"),)


def test_hosted_runner_wire_evidence_reaches_stable_economics_snapshot() -> None:
    job = {
        **_job(1, SIGNAL.job_name, "completed", "success"),
        "runner_group_id": 0,
        "runner_group_name": "GitHub Actions",
    }
    transport = _Transport(_complete_handler([job]))
    factory = _Factory(transport)

    outcome = asyncio.run(GitHubCiEconomicsProvider(_observer(factory)).load_stable(SOURCE))

    assert isinstance(outcome, ProviderAttemptSnapshot)
    assert outcome.subject_id == SOURCE.source_id and outcome.attempt == SOURCE.attempt
    assert len(outcome.jobs) == 1
    fact = outcome.jobs[0]
    assert fact.provider_job_id == 1 and fact.conclusion == "success"
    assert fact.runner.canonical_mapping() == {
        "runnerId": 11,
        "runnerName": "runner-a",
        "runnerGroupId": None,
        "runnerGroupName": None,
    }
    assert fact.timing.started_at == datetime(2026, 9, 4, 12, tzinfo=UTC)
    assert fact.timing.completed_at == datetime(2026, 9, 4, 12, 2, tzinfo=UTC)
    assert factory.installations == [SUBJECT.installation_id, SUBJECT.installation_id]
    assert [request.path for request in transport.requests] == [
        "/repositories/202",
        ATTEMPT_PATH,
        JOBS_PATH,
        "/repositories/202",
        JOBS_PATH,
    ]


@pytest.mark.parametrize("status", ["in_progress", "queued", "waiting", "a_future_status"])
def test_finished_jobs_of_an_open_attempt_are_not_a_complete_snapshot(status: str) -> None:
    """The provider creates a dependent job only after the jobs it needs have finished."""
    transport = _Transport(
        _complete_handler([_job(1, "build", "completed", "success")], attempt={"status": status})
    )

    outcome = asyncio.run(
        GitHubCiEconomicsProvider(_observer(_Factory(transport))).load_stable(SOURCE)
    )

    assert outcome == ProviderAttemptDeferred("provider_not_terminal")
    assert [request.path for request in transport.requests] == ["/repositories/202", ATTEMPT_PATH]


@pytest.mark.parametrize(
    "change",
    [
        {"repository": {"id": REPOSITORY_ID + 1}},
        {"repository": None},
        {"id": WORKFLOW_RUN_ID + 1},
        {"run_attempt": RUN_ATTEMPT - 1},
        {"head_sha": "c" * 40},
        {"status": None},
        {"padding": "x" * 1_048_576},
    ],
    ids=["repository", "no-repository", "run", "attempt", "commit", "no-status", "oversize"],
)
def test_attempt_completion_is_bound_to_the_exact_attempt(change: dict[str, object]) -> None:
    transport = _Transport(
        _complete_handler([_job(1, "build", "completed", "success")], attempt=change)
    )

    outcome = asyncio.run(
        GitHubCiEconomicsProvider(_observer(_Factory(transport))).load_stable(SOURCE)
    )

    assert outcome == ProviderAttemptDeferred("provider_malformed")
    assert len(transport.requests) == 2


def test_unreadable_attempt_stops_before_its_jobs_are_read() -> None:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "repositories.get_by_id":
            return _response(_repository_body())
        return GitHubTransportFailure("unavailable", "offline")

    transport = _Transport(handler)

    outcome = asyncio.run(
        GitHubCiEconomicsProvider(_observer(_Factory(transport))).load_stable(SOURCE)
    )

    assert outcome == ProviderAttemptDeferred("provider_unavailable")
    assert [request.path for request in transport.requests] == ["/repositories/202", ATTEMPT_PATH]


def _observer(
    factory: _Factory,
    *,
    limits: ReconciliationObserverLimits | None = None,
) -> GitHubActionsReconciliationObserver:
    if limits is None:
        return GitHubActionsReconciliationObserver(factory)
    return GitHubActionsReconciliationObserver(factory, limits=limits)


def _poll_error(factory: _Factory) -> GitHubReconciliationObservationError:
    with pytest.raises(GitHubReconciliationObservationError) as raised:
        asyncio.run(_observer(factory).poll(SUBJECT, SIGNALS))
    return raised.value


def _complete_handler(
    jobs: list[dict[str, object]],
    *,
    attempt: dict[str, object] | None = None,
) -> Callable[[GitHubRequest], GitHubTransportResult]:
    jobs_handler = _complete_handler_body(_jobs_body(jobs))

    def handler(request: GitHubRequest) -> GitHubTransportResult:
        if request.operation == "actions.get_workflow_run_attempt":
            return _response(_json_bytes({**_attempt(), **(attempt or {})}))
        return jobs_handler(request)

    return handler


def _attempt() -> dict[str, object]:
    return {
        "id": WORKFLOW_RUN_ID,
        "run_attempt": RUN_ATTEMPT,
        "head_sha": SUBJECT.head_sha,
        "repository": {"id": REPOSITORY_ID},
        "status": "completed",
        "conclusion": "success",
    }


def _complete_handler_body(body: bytes) -> Callable[[GitHubRequest], GitHubTransportResult]:
    def handler(request: GitHubRequest) -> GitHubTransportResult:
        return (
            _response(_repository_body())
            if request.operation == "repositories.get_by_id"
            else _response(body)
        )

    return handler


def _repository_body(repository_id: int = REPOSITORY_ID) -> bytes:
    return _json_bytes(
        {
            "id": repository_id,
            "name": "service",
            "full_name": "acme/service",
            "owner": {"login": "acme"},
        }
    )


def _jobs_body(
    jobs: list[dict[str, object]],
    *,
    total_count: int | None = None,
) -> bytes:
    return _json_bytes(
        {"total_count": len(jobs) if total_count is None else total_count, "jobs": jobs}
    )


def _job(
    job_id: int,
    name: str,
    status: str,
    conclusion: str | None,
) -> dict[str, object]:
    return {
        "id": job_id,
        "run_id": WORKFLOW_RUN_ID,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "head_sha": SUBJECT.head_sha,
        "started_at": "2026-09-04T12:00:00Z" if status == "completed" else None,
        "completed_at": "2026-09-04T12:02:00Z" if status == "completed" else None,
        "labels": ["self-hosted", "linux"],
        "runner_id": 11,
        "runner_name": "runner-a",
        "runner_group_id": 12,
        "runner_group_name": "linux",
    }


def _timed_job(
    job_id: int, name: str, conclusion: str, created: str, started: str, completed: str
) -> dict[str, object]:
    return {
        **_job(job_id, name, "completed", conclusion),
        "created_at": f"2026-09-04T{created}Z",
        "started_at": f"2026-09-04T{started}Z",
        "completed_at": f"2026-09-04T{completed}Z",
    }


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def _response(
    body: bytes,
    *,
    pagination: GitHubPaginationEvidence | None = None,
) -> GitHubResponse:
    return GitHubResponse(
        status=200,
        api_version=GITHUB_API_VERSION,
        headers=(),
        body=body,
        pagination=pagination or GitHubPaginationEvidence.not_paginated(),
    )


def _next_page(
    page: int,
    *,
    path: str = JOBS_PATH,
    page_size: int = 100,
) -> GitHubPaginationEvidence:
    return GitHubPaginationEvidence(
        complete=False,
        pages_observed=1,
        item_count=None,
        next_page=f"https://api.github.com{path}?page={page}&per_page={page_size}",
        termination="next_page",
    )

"""Stable GitHub attempt evidence promotion."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from ci_economics.factories import CONTRACT

from ci_coordinator.ci_economics import ProviderAttemptDeferred, ProviderAttemptSnapshot
from ci_coordinator.ci_economics.collection import ProviderCollectionFailureReason
from ci_coordinator.ci_economics.measurement import derive_attempt_measurements
from ci_coordinator.ci_economics.model import (
    MAX_JOB_CANONICAL_BYTES,
    AttemptIdentity,
    AttemptMeasurements,
    RunnerIdentity,
    WorkflowConclusion,
)
from ci_coordinator.ci_economics.sources import (
    CollectionSource,
    ProviderRunCollectionSource,
    ReconciliationCollectionSource,
)
from ci_coordinator.integrations.github.ci_economics_provider import GitHubCiEconomicsProvider
from ci_coordinator.integrations.github.reconciliation_observer import (
    GitHubActionsReconciliationObserver,
    GitHubReconciliationObservationError,
    ObservationFailureReason,
)
from ci_coordinator.integrations.github.reconciliation_observer_decoding import (
    ProviderJob,
    decode_job_page,
)
from ci_coordinator.kernel import canonical_json
from ci_coordinator.reconciliation import ReconciliationSubject
from ci_coordinator.reconciliation.observation import SignalStatus

NOW = datetime(2026, 9, 4, 12, tzinfo=UTC)
SUBJECT = ReconciliationSubject.create(
    installation_id=101,
    repository_id=202,
    event_name="push",
    ref="refs/heads/main",
    base_sha="a" * 40,
    head_sha="b" * 40,
    workflow_run_id=303,
    run_attempt=2,
)
RUNNER = RunnerIdentity(11, "runner-a", 12, "linux")
SOURCE = ReconciliationCollectionSource(SUBJECT, CONTRACT)
PROVIDER_SOURCE = ProviderRunCollectionSource(SOURCE.attempt, NOW, "2026-03-10", "e" * 64)


@dataclass
class _Observer:
    outcomes: list[tuple[ProviderJob, ...] | GitHubReconciliationObservationError]
    attempts: list[AttemptIdentity] = field(default_factory=list)
    completion_checks: list[bool] = field(default_factory=list)

    async def load_attempt_identity(
        self, attempt: AttemptIdentity, *, require_completed: bool = False
    ) -> tuple[ProviderJob, ...]:
        self.attempts.append(attempt)
        self.completion_checks.append(require_completed)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, GitHubReconciliationObservationError):
            raise outcome
        return outcome


def _provider(observer: _Observer) -> GitHubCiEconomicsProvider:
    return GitHubCiEconomicsProvider(cast(GitHubActionsReconciliationObserver, observer))


def _job(
    job_id: int,
    *,
    status: SignalStatus = "completed",
    conclusion: WorkflowConclusion | None = "success",
    completed_at: datetime = NOW + timedelta(minutes=2),
) -> ProviderJob:
    return ProviderJob(
        job_id=job_id,
        name=f"job-{job_id}",
        status=status,
        conclusion=conclusion,
        head_sha=SUBJECT.head_sha,
        started_at=NOW,
        completed_at=completed_at,
        labels=("linux", "self-hosted"),
        runner=RUNNER,
    )


@pytest.mark.parametrize(
    "source", [SOURCE, PROVIDER_SOURCE], ids=["reconciliation", "provider-run"]
)
def test_two_equal_complete_reads_promote_one_provider_snapshot(source: CollectionSource) -> None:
    jobs = (_job(2), _job(1, conclusion="action_required"))
    observer = _Observer([jobs, tuple(reversed(jobs))])

    outcome = asyncio.run(_provider(observer).load_stable(source))

    assert isinstance(outcome, ProviderAttemptSnapshot)
    assert observer.attempts == [source.attempt, source.attempt]
    assert observer.completion_checks == [True, False]
    assert outcome.subject_id == source.source_id
    assert outcome.attempt == source.attempt
    assert [job.provider_job_id for job in outcome.jobs] == [1, 2]
    assert outcome.jobs[0].conclusion == "action_required"
    assert all(job.delivery_id is None for job in outcome.jobs)


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        ((), (), "provider_incomplete"),
        ((_job(1, status="in_progress", conclusion=None),), (), "provider_not_terminal"),
        ((_job(1),), (), "provider_incomplete"),
        (
            (_job(1),),
            (_job(1, completed_at=NOW + timedelta(minutes=3)),),
            "provider_unstable",
        ),
    ],
    ids=["first-empty", "first-active", "second-empty", "changed-fact"],
)
def test_incomplete_nonterminal_or_changing_reads_are_never_promoted(
    first: tuple[ProviderJob, ...],
    second: tuple[ProviderJob, ...],
    reason: ProviderCollectionFailureReason,
) -> None:
    observer = _Observer([first, second])

    outcome = asyncio.run(_provider(observer).load_stable(SOURCE))

    assert outcome == ProviderAttemptDeferred(reason)


def _load_job(job: ProviderJob) -> ProviderAttemptSnapshot | ProviderAttemptDeferred:
    return asyncio.run(_provider(_Observer([(job,), (job,)])).load_stable(SOURCE))


@pytest.mark.parametrize("character", ["x", "\u00e9", "\\", "\U0001f600", "\x01"])
def test_labels_at_every_decoder_bound_need_a_storable_canonical_size(character: str) -> None:
    labels = tuple(f"{index:02}" + character * 126 for index in range(32))
    outcome = _load_job(replace(_job(1), labels=labels))
    if character == "x":
        assert isinstance(outcome, ProviderAttemptSnapshot)
        assert outcome.jobs[0].labels == labels
    else:
        assert outcome == ProviderAttemptDeferred("provider_malformed")


def test_job_canonical_size_admits_exactly_the_storage_bound() -> None:
    labels = tuple(f"{index:02}" + "\u00e9" * 126 for index in range(29))
    base = _load_job(replace(_job(1), name="n", labels=labels))
    assert isinstance(base, ProviderAttemptSnapshot)
    remaining = MAX_JOB_CANONICAL_BYTES - len(canonical_json(base.jobs[0].canonical_mapping()))
    assert 0 < remaining < 512
    exact = _load_job(replace(_job(1), name="n" * (1 + remaining), labels=labels))
    assert isinstance(exact, ProviderAttemptSnapshot)
    assert len(canonical_json(exact.jobs[0].canonical_mapping())) == MAX_JOB_CANONICAL_BYTES
    assert _load_job(
        replace(_job(1), name="n" * (2 + remaining), labels=labels)
    ) == ProviderAttemptDeferred("provider_malformed")


@pytest.mark.parametrize("field_name", ["name", "label", "runner_name", "runner_group_name"])
@pytest.mark.parametrize(("text", "storable"), [("a\0b", False), ("a\\u0000b", True)])
def test_only_a_decoded_null_character_is_unstorable(
    field_name: str, text: str, storable: bool
) -> None:
    match field_name:
        case "name":
            job = replace(_job(1), name=text)
        case "label":
            job = replace(_job(1), labels=(text,))
        case "runner_name":
            job = replace(_job(1), runner=replace(RUNNER, runner_name=text))
        case _:
            job = replace(_job(1), runner=replace(RUNNER, runner_group_name=text))
    outcome = _load_job(job)
    assert isinstance(outcome, ProviderAttemptSnapshot) is storable
    if not storable:
        assert outcome == ProviderAttemptDeferred("provider_malformed")


type _WireJob = dict[str, object]


def _wire_job(
    job_id: int,
    created: str,
    started: str,
    completed: str,
    *,
    conclusion: str = "success",
    group: tuple[int | None, str | None] = (12, "linux"),
) -> _WireJob:
    assigned = conclusion != "skipped"
    return {
        "id": job_id,
        "run_id": 303,
        "head_sha": SUBJECT.head_sha,
        "name": f"job-{job_id}",
        "status": "completed",
        "conclusion": conclusion,
        "created_at": f"2026-09-04T{created}Z",
        "started_at": f"2026-09-04T{started}Z",
        "completed_at": f"2026-09-04T{completed}Z",
        "labels": ["linux"],
        "runner_id": 11 if assigned else None,
        "runner_name": "runner-a" if assigned else None,
        "runner_group_id": group[0] if assigned else None,
        "runner_group_name": group[1] if assigned else None,
    }


def _measure(jobs: list[_WireJob], *, run_attempt: int) -> AttemptMeasurements:
    page = decode_job_page(
        json.dumps({"total_count": len(jobs), "jobs": jobs}).encode(),
        expected_run_id=303,
        expected_head_sha=SUBJECT.head_sha,
    )
    assert page is not None
    source = replace(PROVIDER_SOURCE, attempt=replace(SOURCE.attempt, run_attempt=run_attempt))
    snapshot = asyncio.run(_provider(_Observer([page.jobs, page.jobs])).load_stable(source))
    assert isinstance(snapshot, ProviderAttemptSnapshot)
    return derive_attempt_measurements(snapshot, ())


# GitHub lists every job again in a partial rerun: repeated jobs keep their old interval and get
# a new creation time. A skipped job may end one second before it starts.
_SKIPPED = _wire_job(4, "10:05:01", "10:05:01", "10:05:00", conclusion="skipped")
_FIRST_ATTEMPT = [
    _wire_job(1, "10:00:00", "10:00:05", "10:02:05", conclusion="failure"),
    _wire_job(2, "10:00:00", "10:00:10", "10:05:00"),
    _wire_job(3, "10:00:00", "10:00:20", "10:04:20"),
]


def _partial_rerun(*, repeated_group: tuple[int | None, str | None]) -> list[_WireJob]:
    return [
        _wire_job(1, "11:00:00", "11:00:07", "11:01:07"),
        _wire_job(2, "11:00:00", "10:00:10", "10:05:00", group=repeated_group),
        _wire_job(3, "11:00:00", "10:00:20", "10:04:20", group=repeated_group),
        _wire_job(4, "11:01:08", "11:01:08", "11:01:07", conclusion="skipped"),
    ]


@pytest.mark.parametrize("unstarted", [[], [_SKIPPED]], ids=["all-ran", "one-skipped"])
def test_first_attempt_is_measured_exactly_from_the_jobs_endpoint(
    unstarted: list[_WireJob],
) -> None:
    measured = _measure([*_FIRST_ATTEMPT, *unstarted], run_attempt=1)

    aggregates = (measured.queue, measured.runner_occupancy, measured.attempt_wall)
    assert [item.quality for item in aggregates] == ["exact"] * 3
    assert [item.known_value_ms for item in aggregates] == [
        35_000,
        650_000,
        301_000 if unstarted else 300_000,
    ]


@pytest.mark.parametrize(
    "repeated_group", [(12, "linux"), (None, "GitHub Actions")], ids=["own-group", "hosted"]
)
def test_partial_rerun_counts_only_the_jobs_it_executed(
    repeated_group: tuple[int | None, str | None],
) -> None:
    measured = _measure(_partial_rerun(repeated_group=repeated_group), run_attempt=2)

    occupancy = measured.runner_occupancy
    assert (occupancy.quality, occupancy.known_value_ms) == ("partial", 60_000)
    assert (occupancy.known_job_count, occupancy.total_job_count) == (2, 4)
    assert (measured.queue.quality, measured.queue.known_value_ms) == ("partial", 7_000)
    assert measured.attempt_wall.quality == "unknown"


@pytest.mark.parametrize(
    ("provider_reason", "collection_reason"),
    [
        (ObservationFailureReason.PROVIDER_UNAVAILABLE, "provider_unavailable"),
        (ObservationFailureReason.PROVIDER_BINDING_MISMATCH, "provider_binding_mismatch"),
        (ObservationFailureReason.REPOSITORY_MISMATCH, "provider_binding_mismatch"),
        (ObservationFailureReason.ATTEMPT_NOT_COMPLETED, "provider_not_terminal"),
        (ObservationFailureReason.ATTEMPT_MALFORMED, "provider_malformed"),
        (ObservationFailureReason.JOBS_TRUNCATED, "provider_incomplete"),
        (ObservationFailureReason.JOBS_MALFORMED, "provider_malformed"),
    ],
)
def test_provider_errors_are_closed_into_collection_failure_algebra(
    provider_reason: ObservationFailureReason,
    collection_reason: ProviderCollectionFailureReason,
) -> None:
    observer = _Observer([GitHubReconciliationObservationError(provider_reason)])

    outcome = asyncio.run(_provider(observer).load_stable(SOURCE))

    assert outcome == ProviderAttemptDeferred(collection_reason)


@pytest.mark.parametrize("source", [SUBJECT, SOURCE.attempt, None])
def test_provider_rejects_a_non_source_before_reading(source: object) -> None:
    observer = _Observer([])
    with pytest.raises(TypeError, match="exact collection source"):
        asyncio.run(_provider(observer).load_stable(cast(CollectionSource, source)))
    assert not observer.attempts


@pytest.mark.parametrize("sha_length", [41, 64])
def test_valid_reconciliation_outside_economics_identity_domain_is_deferred(
    sha_length: int,
) -> None:
    subject = ReconciliationSubject.create(
        installation_id=101,
        repository_id=202,
        event_name="push",
        ref="refs/heads/main",
        base_sha="a" * sha_length,
        head_sha="b" * sha_length,
        workflow_run_id=303,
        run_attempt=2,
    )
    observer = _Observer([])

    outcome = asyncio.run(
        _provider(observer).load_stable(ReconciliationCollectionSource(subject, CONTRACT))
    )

    assert outcome == ProviderAttemptDeferred("provider_malformed")
    assert not observer.attempts

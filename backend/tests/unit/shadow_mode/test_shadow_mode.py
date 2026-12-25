from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError, fields, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo

import pytest

from ci_coordinator.kernel import hash_object
from ci_coordinator.shadow_mode import (
    CoverageRelation,
    FullCiObservation,
    FullCiResult,
    RepositoryShadowEvidence,
    RolloutEvidenceProfile,
    RolloutEvidenceState,
    SafeObservation,
    ShadowCandidate,
    ShadowComparison,
    ShadowComparisonClassification,
    ShadowEvidenceConflict,
    ShadowEvidenceConflictError,
    ShadowEvidenceKey,
    ShadowEvidenceRecord,
    ShadowEvidenceStored,
    SurfaceEvidenceRequirement,
    UnsafeOmissionFinding,
    classify_unsafe_omission,
    compare_full_ci,
    derive_metrics,
    evaluate_rollout_evidence,
    record_and_compare,
)

NOW = datetime(2026, 7, 14, 12, 0, tzinfo=UTC)
REPOSITORY_ID = 202


class _DatetimeSubclass(datetime):
    pass


class _UnknownOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None

    def tzname(self, dt: datetime | None) -> None:
        return None


@pytest.mark.parametrize(
    "observed_at",
    (
        datetime(2026, 7, 14, 12),
        datetime(2026, 7, 14, 12, tzinfo=_UnknownOffset()),
        _DatetimeSubclass(2026, 7, 14, 12, tzinfo=UTC),
    ),
    ids=("naive", "offset-none", "aware-subclass"),
)
def test_shadow_record_rejects_non_exact_or_unaware_time_before_recording(
    observed_at: datetime,
) -> None:
    candidate = shadow_candidate()
    recorder = RecordingRecorder()

    with pytest.raises(ValueError, match=r"^shadow evidence timestamp must be timezone-aware$"):
        asyncio.run(
            record_and_compare(
                candidate,
                matching_observation(candidate),
                profile_id="profile-1",
                observed_at=observed_at,
                recorder=recorder,
            )
        )

    assert recorder.records == []


@pytest.mark.parametrize(
    "now",
    (
        datetime(2026, 7, 14, 12),
        datetime(2026, 7, 14, 12, tzinfo=_UnknownOffset()),
        _DatetimeSubclass(2026, 7, 14, 12, tzinfo=UTC),
    ),
    ids=("naive", "offset-none", "aware-subclass"),
)
@pytest.mark.parametrize("has_evidence", (False, True), ids=("empty", "safe"))
def test_rollout_evaluation_rejects_non_exact_or_unaware_time(
    now: datetime, has_evidence: bool
) -> None:
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 1, 1, 60),))
    records = (
        (evidence(shadow_candidate(), NOW - timedelta(seconds=10), profile_id=profile.profile_id),)
        if has_evidence
        else ()
    )

    with pytest.raises(
        ValueError, match=r"^rollout evidence evaluation time must be timezone-aware$"
    ):
        evaluate_rollout_evidence(profile, _of(records), now=now)


def test_rollout_evidence_preserves_equivalent_fixed_offset_instants() -> None:
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 2, 60, 300),))
    records = (
        evidence(shadow_candidate(), NOW - timedelta(seconds=70), profile_id=profile.profile_id),
        evidence(
            shadow_candidate(event="delivery-2", head_sha="head-2"),
            NOW - timedelta(seconds=10),
            profile_id=profile.profile_id,
        ),
    )
    offset_records = (
        replace(
            records[0], observed_at=records[0].observed_at.astimezone(timezone(timedelta(hours=2)))
        ),
        replace(
            records[1], observed_at=records[1].observed_at.astimezone(timezone(timedelta(hours=-5)))
        ),
    )

    expected = evaluate_rollout_evidence(profile, _of(records), now=NOW)
    actual = evaluate_rollout_evidence(
        profile,
        _of(offset_records),
        now=datetime(2026, 7, 14, 14, tzinfo=timezone(timedelta(hours=2))),
    )

    assert actual == expected
    assert actual.satisfied
    assert actual.surfaces[0].safe_comparison_count == 2
    assert actual.surfaces[0].observed_duration_seconds == 60
    assert tuple(record.key for record in offset_records) == tuple(record.key for record in records)


def test_safe_replay_is_positive_evidence_without_enforcement_block() -> None:
    candidate = shadow_candidate()

    comparison = compare_full_ci(candidate, matching_observation(candidate))

    assert comparison.classification is ShadowComparisonClassification.SAFE
    assert comparison.is_positive_evidence is True
    assert comparison.blocks_enforcement is False
    assert classify_unsafe_omission(comparison) == SafeObservation(surface="backend-tests")


def test_unsafe_omission_blocks_its_named_surface() -> None:
    candidate = shadow_candidate(coverage_relation=CoverageRelation.OMITTED)

    comparison = compare_full_ci(candidate, matching_observation(candidate))
    finding = classify_unsafe_omission(comparison)

    assert comparison.classification is ShadowComparisonClassification.UNSAFE
    assert comparison.blocks_enforcement is True
    assert finding == UnsafeOmissionFinding(
        surface="backend-tests",
        reason="candidate omits a required validation surface",
    )
    assert finding.blocks_enforcement is True


def test_unattributed_full_ci_failure_blocks_without_claiming_an_unsafe_omission() -> None:
    candidate = replace(shadow_candidate(), actual_full_ci_result=FullCiResult.FAILED_UNATTRIBUTED)

    comparison = compare_full_ci(candidate, matching_observation(candidate))

    assert comparison.classification is ShadowComparisonClassification.UNATTRIBUTED_FAILURE
    assert comparison.is_positive_evidence is False
    assert comparison.blocks_enforcement is True
    assert classify_unsafe_omission(comparison) is None
    metrics = derive_metrics((comparison,))
    assert (metrics.unattributed_failure, metrics.unsafe, metrics.total) == (1, 0, 1)


def test_missing_full_ci_observation_is_unknown_and_never_positive_evidence() -> None:
    comparison = compare_full_ci(shadow_candidate(), None)

    assert comparison.classification is ShadowComparisonClassification.UNKNOWN
    assert comparison.is_positive_evidence is False
    assert comparison.blocks_enforcement is True
    assert classify_unsafe_omission(comparison) is None


def test_replay_mismatch_blocks_the_candidate_surface() -> None:
    candidate = shadow_candidate()
    observation = replace(matching_observation(candidate), config_epoch="epoch-2")

    comparison = compare_full_ci(candidate, observation)

    assert comparison.classification is ShadowComparisonClassification.REPLAY_MISMATCH
    assert comparison.surface == "backend-tests"
    assert comparison.blocks_enforcement is True
    assert comparison.mismatched_fields == ("config_epoch",)
    assert classify_unsafe_omission(comparison) is None


def test_contradictory_full_ci_result_is_a_replay_mismatch_not_safe() -> None:
    candidate = shadow_candidate()
    observation = replace(
        matching_observation(candidate),
        actual_full_ci_result=FullCiResult.FAILED,
    )

    comparison = compare_full_ci(candidate, observation)

    assert comparison.classification is ShadowComparisonClassification.REPLAY_MISMATCH
    assert comparison.is_positive_evidence is False
    assert comparison.blocks_enforcement is True
    assert comparison.mismatched_fields == ("actual_full_ci_result",)


def test_recording_only_records_shadow_evidence_and_cannot_mutate_candidate() -> None:
    candidate = shadow_candidate()
    recorder = RecordingRecorder()

    comparison = asyncio.run(
        record_and_compare(
            candidate,
            matching_observation(candidate),
            profile_id="profile-1",
            observed_at=NOW,
            recorder=recorder,
        )
    )

    assert candidate == shadow_candidate()
    assert recorder.records == [
        ShadowEvidenceRecord(profile_id="profile-1", observed_at=NOW, comparison=comparison)
    ]
    with pytest.raises(FrozenInstanceError):
        # noinspection PyDataclass
        candidate.surface = "changed"  # type: ignore[misc]


def test_unknown_comparison_is_not_persisted_and_cannot_inflate_evidence() -> None:
    recorder = RecordingRecorder()

    comparison = asyncio.run(
        record_and_compare(
            shadow_candidate(),
            None,
            profile_id="profile-1",
            observed_at=NOW,
            recorder=recorder,
        )
    )

    assert comparison.classification is ShadowComparisonClassification.UNKNOWN
    assert recorder.records == []


def test_shadow_evidence_conflict_blocks_a_seemingly_safe_comparison() -> None:
    candidate = shadow_candidate()
    comparison = compare_full_ci(candidate, matching_observation(candidate))
    recorder = ConflictingRecorder(
        ShadowEvidenceRecord(profile_id="profile-1", observed_at=NOW, comparison=comparison)
    )

    with pytest.raises(ShadowEvidenceConflictError):
        asyncio.run(
            record_and_compare(
                candidate,
                matching_observation(candidate),
                profile_id="profile-1",
                observed_at=NOW,
                recorder=recorder,
            )
        )


def test_metrics_are_derived_from_comparison_outcomes_only() -> None:
    safe_candidate = shadow_candidate()
    unsafe_candidate = shadow_candidate(coverage_relation=CoverageRelation.OMITTED)
    mismatch_candidate = shadow_candidate(config_epoch="epoch-3")
    comparisons = (
        compare_full_ci(safe_candidate, matching_observation(safe_candidate)),
        compare_full_ci(unsafe_candidate, matching_observation(unsafe_candidate)),
        compare_full_ci(safe_candidate, None),
        compare_full_ci(mismatch_candidate, matching_observation(shadow_candidate())),
    )

    assert derive_metrics(comparisons).total == 4
    assert derive_metrics(comparisons).safe == 1
    assert derive_metrics(comparisons).unsafe == 1
    assert derive_metrics(comparisons).unknown == 1
    assert derive_metrics(comparisons).replay_mismatch == 1


def test_rollout_profile_requires_fresh_non_vacuous_safe_evidence_for_every_surface() -> None:
    candidate = shadow_candidate()
    later_candidate = shadow_candidate(event="delivery-2", head_sha="head-2")
    profile = RolloutEvidenceProfile(
        (
            SurfaceEvidenceRequirement("backend-tests", 2, 60, 300),
            SurfaceEvidenceRequirement("frontend-tests", 1, 1, 300),
        ),
    )
    records = (
        evidence(candidate, NOW - timedelta(seconds=70), profile_id=profile.profile_id),
        evidence(later_candidate, NOW - timedelta(seconds=10), profile_id=profile.profile_id),
    )

    assessment = evaluate_rollout_evidence(profile, _of(records), now=NOW)

    assert assessment.satisfied is False
    assert assessment.surfaces[0].state is RolloutEvidenceState.SATISFIED
    assert assessment.surfaces[1].state is RolloutEvidenceState.MISSING


@pytest.mark.parametrize(
    "thresholds",
    (
        (9_007_199_254_740_992, 1, 1),
        (1, 9_007_199_254_740_992, 1),
        (1, 1, 9_007_199_254_740_992),
    ),
)
def test_rollout_requirement_rejects_threshold_outside_canonical_identity_domain(
    thresholds: tuple[int, int, int],
) -> None:
    with pytest.raises(ValueError, match="must be a positive JSON-safe integer"):
        SurfaceEvidenceRequirement("backend-tests", *thresholds)


def test_rollout_profile_identity_is_canonical_and_versioned() -> None:
    backend = SurfaceEvidenceRequirement("backend-tests", 2, 60, 300)
    frontend = SurfaceEvidenceRequirement("frontend-tests", 1, 1, 300)

    profile = RolloutEvidenceProfile((frontend, backend))

    assert profile.requirements == (backend, frontend)
    assert profile == RolloutEvidenceProfile((backend, frontend))
    assert profile.profile_id == hash_object(
        {
            "schemaVersion": "ci-shadow-rollout-evidence-profile/v1",
            "evaluatorVersion": "ci-shadow-rollout-evidence-evaluator/v2",
            "requirements": [
                {
                    "surface": "backend-tests",
                    "minimumComparisonCount": 2,
                    "minimumObservationSeconds": 60,
                    "maximumEvidenceAgeSeconds": 300,
                },
                {
                    "surface": "frontend-tests",
                    "minimumComparisonCount": 1,
                    "minimumObservationSeconds": 1,
                    "maximumEvidenceAgeSeconds": 300,
                },
            ],
        }
    )


@pytest.mark.parametrize(
    "changed_requirement",
    (
        SurfaceEvidenceRequirement("backend-tests", 3, 60, 300),
        SurfaceEvidenceRequirement("backend-tests", 2, 61, 300),
        SurfaceEvidenceRequirement("backend-tests", 2, 60, 301),
    ),
)
def test_rollout_profile_identity_changes_with_every_threshold(
    changed_requirement: SurfaceEvidenceRequirement,
) -> None:
    baseline = SurfaceEvidenceRequirement("backend-tests", 2, 60, 300)

    assert (
        RolloutEvidenceProfile((baseline,)).profile_id
        != RolloutEvidenceProfile((changed_requirement,)).profile_id
    )


def test_shadow_evidence_key_remains_profile_repository_event_surface() -> None:
    candidate = shadow_candidate()
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 2, 60, 300),))

    record = evidence(candidate, NOW, profile_id=profile.profile_id)

    assert tuple(field.name for field in fields(record.key)) == (
        "profile_id",
        "repository",
        "event",
        "surface",
    )
    assert record.key == ShadowEvidenceKey(
        profile_id=profile.profile_id,
        repository="acme/ci-coordinator",
        event="delivery-1",
        surface="backend-tests",
    )


def test_rollout_evidence_rejects_duplicate_durable_evidence_keys() -> None:
    candidate = shadow_candidate()
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 2, 60, 300),))
    records = tuple(
        evidence(candidate, NOW - timedelta(seconds=age), profile_id=profile.profile_id)
        for age in (70, 10)
    )

    with pytest.raises(ValueError, match="must not repeat a durable key"):
        RepositoryShadowEvidence(REPOSITORY_ID, records)


@pytest.mark.parametrize("repository_id", [0, -1, True, "202", 9_007_199_254_740_992])
def test_rollout_evidence_requires_an_exact_repository_identity(repository_id: object) -> None:
    with pytest.raises(ValueError, match="repository id must be a positive"):
        RepositoryShadowEvidence(repository_id, ())  # type: ignore[arg-type]


def test_rollout_assessment_covers_exactly_one_named_repository() -> None:
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 1, 1, 60),))
    record = evidence(shadow_candidate(), NOW, profile_id=profile.profile_id)

    other = evaluate_rollout_evidence(
        profile, RepositoryShadowEvidence(REPOSITORY_ID + 1, ()), now=NOW
    )

    assert other.repository_id == REPOSITORY_ID + 1
    assert other.satisfied is False
    assert other.surfaces[0].state is RolloutEvidenceState.MISSING
    with pytest.raises(TypeError, match="requires the evidence of one repository"):
        evaluate_rollout_evidence(profile, (record,), now=NOW)  # type: ignore[arg-type]


def test_shadow_comparison_rejects_forged_safe_classification() -> None:
    candidate = shadow_candidate(coverage_relation=CoverageRelation.OMITTED)

    with pytest.raises(ValueError, match="does not match canonical classification"):
        ShadowComparison(
            candidate=candidate,
            observation=matching_observation(candidate),
            classification=ShadowComparisonClassification.SAFE,
            reason="replay identity, FullCI result, and coverage relation agree",
        )


def test_rollout_profile_rejects_blocked_or_stale_evidence_even_after_safe_samples() -> None:
    candidate = shadow_candidate()
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 1, 1, 60),))
    stale = evaluate_rollout_evidence(
        profile,
        _of(
            (
                evidence(
                    candidate,
                    NOW - timedelta(seconds=61),
                    profile_id=profile.profile_id,
                ),
            )
        ),
        now=NOW,
    )
    unsafe = replace(
        candidate,
        coverage_relation=CoverageRelation.OMITTED,
        event="delivery-2",
    )
    blocked = evaluate_rollout_evidence(
        profile,
        _of(
            (
                evidence(
                    candidate,
                    NOW - timedelta(seconds=10),
                    profile_id=profile.profile_id,
                ),
                evidence(
                    unsafe,
                    NOW - timedelta(seconds=1),
                    profile_id=profile.profile_id,
                ),
            )
        ),
        now=NOW,
    )

    assert stale.satisfied is False
    assert stale.surfaces[0].state is RolloutEvidenceState.STALE
    assert blocked.satisfied is False
    assert blocked.surfaces[0].state is RolloutEvidenceState.BLOCKED


@pytest.mark.parametrize(
    ("changed", "count", "duration", "state"),
    [
        ({}, 1, 0, RolloutEvidenceState.INSUFFICIENT_COUNT),
        ({"head_sha": "head-2"}, 2, 60, RolloutEvidenceState.SATISFIED),
        ({"base_sha": "base-2"}, 2, 60, RolloutEvidenceState.SATISFIED),
        ({"candidate_plan": "candidate-plan-2"}, 2, 60, RolloutEvidenceState.SATISFIED),
    ],
    ids=["re-run", "head", "base", "plan"],
)
def test_running_one_decision_again_adds_neither_count_nor_duration(
    changed: dict[str, object], count: int, duration: int, state: RolloutEvidenceState
) -> None:
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 2, 60, 300),))
    records = (
        evidence(
            shadow_candidate(event="run-2", **changed),
            NOW - timedelta(seconds=10),
            profile_id=profile.profile_id,
        ),
        evidence(
            shadow_candidate(event="run-1"),
            NOW - timedelta(seconds=70),
            profile_id=profile.profile_id,
        ),
    )

    surface = evaluate_rollout_evidence(profile, _of(records), now=NOW).surfaces[0]

    assert (surface.safe_comparison_count, surface.observed_duration_seconds) == (count, duration)
    assert surface.state is state


def test_running_one_decision_again_neither_refreshes_nor_hides_it() -> None:
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 1, 1, 60),))
    first = evidence(
        shadow_candidate(event="run-1"),
        NOW - timedelta(seconds=61),
        profile_id=profile.profile_id,
    )
    rerun = evidence(
        shadow_candidate(event="run-2"), NOW - timedelta(seconds=1), profile_id=profile.profile_id
    )
    unsafe_rerun = evidence(
        shadow_candidate(event="run-3", coverage_relation=CoverageRelation.OMITTED),
        NOW - timedelta(seconds=1),
        profile_id=profile.profile_id,
    )

    refreshed = evaluate_rollout_evidence(profile, _of((first, rerun)), now=NOW).surfaces[0]
    contradicted = evaluate_rollout_evidence(
        profile, _of((first, rerun, unsafe_rerun)), now=NOW
    ).surfaces[0]

    assert refreshed.state is RolloutEvidenceState.STALE
    assert contradicted.state is RolloutEvidenceState.BLOCKED
    assert contradicted.blocked_comparison_count == 1


def test_rollout_profile_does_not_count_evidence_from_another_profile() -> None:
    candidate = shadow_candidate()
    profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 1, 1, 60),))
    other_profile = RolloutEvidenceProfile((SurfaceEvidenceRequirement("backend-tests", 2, 1, 60),))
    record = ShadowEvidenceRecord(
        profile_id=other_profile.profile_id,
        observed_at=NOW - timedelta(seconds=10),
        comparison=compare_full_ci(candidate, matching_observation(candidate)),
    )

    assessment = evaluate_rollout_evidence(profile, _of((record,)), now=NOW)

    assert assessment.satisfied is False
    assert assessment.surfaces[0].state is RolloutEvidenceState.MISSING


@pytest.mark.parametrize(
    "field_name",
    ("policy_hash", "graph_hash", "baseline_plan", "candidate_plan"),
)
def test_candidate_rejects_missing_required_replay_identity(field_name: str) -> None:
    with pytest.raises(ValueError, match=f"{field_name} must be a non-empty string"):
        shadow_candidate(**{field_name: ""})


def _of(records: tuple[ShadowEvidenceRecord, ...]) -> RepositoryShadowEvidence:
    return RepositoryShadowEvidence(REPOSITORY_ID, records)


def shadow_candidate(**overrides: object) -> ShadowCandidate:
    values: dict[str, object] = {
        "repo": "acme/ci-coordinator",
        "event": "delivery-1",
        "base_sha": "base-sha",
        "head_sha": "head-sha",
        "config_epoch": "epoch-1",
        "policy_hash": "policy-hash",
        "diff_hash": "diff-hash",
        "graph_hash": "graph-hash",
        "baseline_plan": "baseline-plan-hash",
        "candidate_plan": "candidate-plan-hash",
        "surface": "backend-tests",
        "coverage_relation": CoverageRelation.COVERED,
        "actual_full_ci_result": FullCiResult.PASSED,
        "unsafe_candidate": False,
    }
    values.update(overrides)
    return ShadowCandidate(**values)  # type: ignore[arg-type]


def matching_observation(candidate: ShadowCandidate) -> FullCiObservation:
    return FullCiObservation(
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
        actual_full_ci_result=candidate.actual_full_ci_result,
    )


def evidence(
    candidate: ShadowCandidate,
    observed_at: datetime,
    *,
    profile_id: str,
) -> ShadowEvidenceRecord:
    return ShadowEvidenceRecord(
        profile_id=profile_id,
        observed_at=observed_at,
        comparison=compare_full_ci(candidate, matching_observation(candidate)),
    )


class RecordingRecorder:
    def __init__(self) -> None:
        self.records: list[ShadowEvidenceRecord] = []

    async def record(self, record: ShadowEvidenceRecord) -> ShadowEvidenceStored:
        self.records.append(record)
        return ShadowEvidenceStored(record)


class ConflictingRecorder:
    def __init__(self, existing: ShadowEvidenceRecord) -> None:
        self._existing = existing

    async def record(self, record: ShadowEvidenceRecord) -> ShadowEvidenceConflict:
        del record
        return ShadowEvidenceConflict(self._existing)

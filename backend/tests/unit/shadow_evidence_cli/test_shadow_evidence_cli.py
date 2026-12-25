from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from ci_coordinator.kernel import FixedClock, hash_object
from ci_coordinator.persistence.errors import PersistenceInvariantViolation
from ci_coordinator.shadow_evidence_cli import run_shadow_evidence
from ci_coordinator.shadow_mode import (
    CoverageRelation,
    FullCiObservation,
    FullCiResult,
    RepositoryShadowEvidence,
    ShadowCandidate,
    ShadowEvidenceRecord,
    ShadowEvidenceWrite,
    compare_full_ci,
)

NOW = datetime(2026, 12, 25, tzinfo=UTC)
SECRET_DSN = "postgresql+psycopg://user:password@example/db"
PROFILE = {
    "schemaVersion": "ci-shadow-rollout-evidence-profile/v1",
    "evaluatorVersion": "ci-shadow-rollout-evidence-evaluator/v2",
    "requirements": [
        {
            "surface": "backend-tests",
            "minimumComparisonCount": 2,
            "minimumObservationSeconds": 3600,
            "maximumEvidenceAgeSeconds": 86400,
        }
    ],
}
PROFILE_ID = hash_object(PROFILE)


class _Engine:
    disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class _Store:
    def __init__(
        self, records: tuple[ShadowEvidenceRecord, ...], error: Exception | None = None
    ) -> None:
        self._records = records
        self._error = error
        self.requests: list[tuple[str, int]] = []

    async def record(self, record: ShadowEvidenceRecord) -> ShadowEvidenceWrite:
        raise AssertionError("the command is read-only")

    async def list_records(self, profile_id: str, repository_id: int) -> RepositoryShadowEvidence:
        self.requests.append((profile_id, repository_id))
        if self._error is not None:
            raise self._error
        return RepositoryShadowEvidence(repository_id, self._records)


def test_profile_id_is_the_identity_that_the_evaluation_requires(tmp_path: Path) -> None:
    document = tmp_path / "profile.json"
    document.write_text(json.dumps(PROFILE, indent=2), encoding="utf-8")

    code, output, errors, _engine, store = _run(("profile-id", "--profile", str(document)))

    assert (code, errors) == (0, "")
    assert json.loads(output) == {"profileId": PROFILE_ID}
    assert store.requests == []


def test_safe_evidence_satisfies_the_profile_and_lists_no_blocker(tmp_path: Path) -> None:
    code, output, errors, engine, store = _evaluate(tmp_path, _record(1, 30), _record(2, 90))

    assert (code, errors) == (0, "")
    assert store.requests == [(PROFILE_ID, 200)]
    assert engine.disposed
    assert json.loads(output) == {
        "schemaVersion": "ci-coordinator-shadow-evidence-report/v1",
        "profileId": PROFILE_ID,
        "repositoryId": 200,
        "evaluatedAt": "2026-12-25T00:00:00.000Z",
        "satisfied": True,
        "surfaces": [
            {
                "surface": "backend-tests",
                "state": "satisfied",
                "safeComparisonCount": 2,
                "blockedComparisonCount": 0,
                "observedDurationSeconds": 3600,
            }
        ],
        "blockingRecords": [],
    }


def test_an_unsafe_record_is_reported_with_its_check_and_commit(tmp_path: Path) -> None:
    code, output, _errors, _engine, _store = _evaluate(
        tmp_path, _record(1, 30), _record(2, 90), _record(3, 60, FullCiResult.FAILED)
    )

    report = json.loads(output)
    assert code == 3
    assert report["satisfied"] is False
    assert report["surfaces"][0]["state"] == "blocked"
    assert report["blockingRecords"] == [
        {
            "surface": "backend-tests",
            "classification": "unsafe",
            "observedAt": "2026-12-24T23:00:00.000Z",
            "repository": "example-org/consumer",
            "reconciliationSubjectId": "subject-3",
            "baseSha": "a" * 40,
            "headSha": f"{3:040x}",
            "configEpochId": "config-epoch",
            "candidatePlanId": "candidate-plan",
        }
    ]


@pytest.mark.parametrize(
    ("outcome", "classification"),
    [
        (FullCiResult.FAILED, "unsafe"),
        (FullCiResult.FAILED_UNATTRIBUTED, "unattributed_failure"),
    ],
)
def test_a_blocker_of_an_unnamed_surface_refuses_a_satisfied_profile(
    tmp_path: Path, outcome: FullCiResult, classification: str
) -> None:
    code, output, errors, _engine, _store = _evaluate(
        tmp_path,
        _record(1, 30),
        _record(2, 90),
        _record(3, 60, outcome, surface="docs-lint"),
    )

    report = json.loads(output)
    assert (code, errors) == (3, "")
    assert report["satisfied"] is False
    assert [(item["surface"], item["state"]) for item in report["surfaces"]] == [
        ("backend-tests", "satisfied")
    ]
    assert [(item["surface"], item["classification"]) for item in report["blockingRecords"]] == [
        ("docs-lint", classification)
    ]


def test_a_repository_without_evidence_does_not_satisfy_the_profile(tmp_path: Path) -> None:
    code, output, _errors, _engine, _store = _evaluate(tmp_path)

    assert code == 3
    assert json.loads(output)["surfaces"][0]["state"] == "missing"


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (json.dumps({**PROFILE, "evaluatorVersion": "v1"}), "profile_rejected"),
        (json.dumps({**PROFILE, "requirements": []}), "profile_rejected"),
        (json.dumps({**PROFILE, "requirements": [{"surface": "x"}]}), "profile_rejected"),
        (json.dumps({**PROFILE, "owner": "x"}), "profile_rejected"),
        ('{"schemaVersion": 1, "schemaVersion": 2}', "profile_rejected"),
        (None, "profile_rejected"),
    ],
)
def test_an_unadmitted_profile_is_refused_before_any_database_read(
    tmp_path: Path, content: str | None, code: str
) -> None:
    document = tmp_path / "profile.json"
    if content is not None:
        document.write_text(content, encoding="utf-8")

    exit_code, output, errors, _engine, store = _run(
        ("evaluate", "--profile", str(document), "--repository-id", "200")
    )

    assert (exit_code, output, json.loads(errors)) == (2, "", {"code": code})
    assert store.requests == []


@pytest.mark.parametrize(
    ("argv", "environ", "code"),
    [
        (("evaluate", "--repository-id", "0"), {}, "arguments_rejected"),
        (("evaluate", "--repository-id", "name"), {}, "arguments_rejected"),
        (("evaluate",), {}, "arguments_rejected"),
        ((), {}, "arguments_rejected"),
        (
            ("evaluate", "--repository-id", "200"),
            {"CI_COORDINATOR_DATABASE_DSN": " "},
            "configuration_or_storage_failure",
        ),
    ],
)
def test_incomplete_configuration_fails_closed(
    tmp_path: Path, argv: tuple[str, ...], environ: dict[str, str], code: str
) -> None:
    document = tmp_path / "profile.json"
    document.write_text(json.dumps(PROFILE), encoding="utf-8")
    arguments = (*argv, "--profile", str(document)) if argv else ()

    exit_code, output, errors, _engine, store = _run(arguments, environ=environ)

    assert (exit_code, output, json.loads(errors)) == (2, "", {"code": code})
    assert store.requests == []


@pytest.mark.parametrize(
    ("error", "exit_code", "code"),
    [
        (PersistenceInvariantViolation(SECRET_DSN), 4, "retained_evidence_invalid"),
        (RuntimeError(SECRET_DSN), 2, "configuration_or_storage_failure"),
    ],
)
def test_a_failed_read_is_redacted_and_never_reported_as_missing_evidence(
    tmp_path: Path, error: Exception, exit_code: int, code: str
) -> None:
    actual, output, errors, engine, _store = _evaluate(tmp_path, error=error)

    assert (actual, output, json.loads(errors)) == (exit_code, "", {"code": code})
    assert engine.disposed


def _evaluate(
    tmp_path: Path, *records: ShadowEvidenceRecord, error: Exception | None = None
) -> tuple[int, str, str, _Engine, _Store]:
    document = tmp_path / "profile.json"
    document.write_text(json.dumps(PROFILE), encoding="utf-8")
    return _run(
        ("evaluate", "--profile", str(document), "--repository-id", "200"),
        store=_Store(records, error),
    )


def _run(
    argv: tuple[str, ...],
    *,
    environ: dict[str, str] | None = None,
    store: _Store | None = None,
) -> tuple[int, str, str, _Engine, _Store]:
    stdout, stderr, engine = StringIO(), StringIO(), _Engine()
    evidence = _Store(()) if store is None else store
    code = asyncio.run(
        run_shadow_evidence(
            argv,
            environ={"CI_COORDINATOR_DATABASE_DSN": SECRET_DSN} if environ is None else environ,
            stdout=stdout,
            stderr=stderr,
            clock=FixedClock(NOW),
            engine_factory=lambda _dsn: cast(AsyncEngine, engine),
            store_factory=lambda _engine: evidence,
        )
    )
    return code, stdout.getvalue(), stderr.getvalue(), engine, evidence


def _record(
    number: int,
    minutes_ago: int,
    outcome: FullCiResult = FullCiResult.PASSED,
    *,
    surface: str = "backend-tests",
) -> ShadowEvidenceRecord:
    facts = {
        "repo": "example-org/consumer",
        "event": f"subject-{number}",
        "base_sha": "a" * 40,
        "head_sha": f"{number:040x}",
        "config_epoch": "config-epoch",
        "policy_hash": "policy",
        "diff_hash": "diff",
        "graph_hash": "graph",
        "baseline_plan": "full-ci-plan",
        "candidate_plan": "candidate-plan",
    }
    comparison = compare_full_ci(
        ShadowCandidate(
            **facts,
            surface=surface,
            coverage_relation=CoverageRelation.COVERED,
            actual_full_ci_result=outcome,
            unsafe_candidate=outcome is FullCiResult.FAILED,
        ),
        FullCiObservation(**facts, actual_full_ci_result=outcome),
    )
    return ShadowEvidenceRecord(PROFILE_ID, NOW - timedelta(minutes=minutes_ago), comparison)

"""Read-only command that evaluates the retained shadow evidence of one repository."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Never, TextIO

from sqlalchemy.ext.asyncio import AsyncEngine

from ci_coordinator.kernel import Clock, SystemClock, canonical_json
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.errors import PersistenceInvariantViolation
from ci_coordinator.persistence.runtime_adapters import TransactionalShadowEvidenceStore
from ci_coordinator.persistence.shadow_reconciliation_unit_of_work import (
    PostgresShadowReconciliationUnitOfWork,
)
from ci_coordinator.runtime.environment import snapshot_process_environment
from ci_coordinator.runtime_settings import admit_python_runtime
from ci_coordinator.shadow_mode import (
    RolloutEvidenceAssessment,
    RolloutEvidenceProfile,
    ShadowEvidencePersistence,
    ShadowEvidenceRecord,
    evaluate_rollout_evidence,
    parse_rollout_evidence_profile,
)

type EngineFactory = Callable[[str], AsyncEngine]
type EvidenceStoreFactory = Callable[[AsyncEngine], ShadowEvidencePersistence]


class ShadowEvidenceCliError(ValueError):
    """An argument, the profile or the database configuration cannot be admitted."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _RedactedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        del message
        raise ShadowEvidenceCliError("arguments_rejected")


@dataclass(frozen=True, slots=True)
class ShadowEvidenceCommand:
    """Without a repository the command only names the profile and needs no database."""

    profile: RolloutEvidenceProfile
    repository_id: int | None
    database_dsn: str | None = field(repr=False)


def parse_shadow_evidence_command(
    argv: Sequence[str], environ: Mapping[str, str]
) -> ShadowEvidenceCommand:
    parser = _RedactedArgumentParser(
        prog="ci-coordinator-shadow-evidence",
        description="Evaluate the retained shadow evidence of one repository.",
    )
    operations = parser.add_subparsers(dest="operation", required=True)
    for operation in ("profile-id", "evaluate"):
        arguments = operations.add_parser(operation)
        arguments.add_argument("--profile", required=True, type=Path)
        if operation == "evaluate":
            arguments.add_argument("--repository-id", required=True, type=int)
    parsed = parser.parse_args(argv)
    try:
        profile = parse_rollout_evidence_profile(parsed.profile.read_bytes())
    except (OSError, TypeError, ValueError) as error:
        raise ShadowEvidenceCliError("profile_rejected") from error
    if parsed.operation == "profile-id":
        return ShadowEvidenceCommand(profile, None, None)
    if parsed.repository_id < 1:
        raise ShadowEvidenceCliError("arguments_rejected")
    database_dsn = environ.get("CI_COORDINATOR_DATABASE_DSN", "")
    if not database_dsn.strip():
        raise ShadowEvidenceCliError("configuration_or_storage_failure")
    return ShadowEvidenceCommand(profile, parsed.repository_id, database_dsn)


async def run_shadow_evidence(
    argv: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    stdout: TextIO,
    stderr: TextIO,
    clock: Clock | None = None,
    engine_factory: EngineFactory = create_postgres_engine,
    store_factory: EvidenceStoreFactory | None = None,
) -> int:
    try:
        command = parse_shadow_evidence_command(
            argv, snapshot_process_environment() if environ is None else environ
        )
        if command.repository_id is None or command.database_dsn is None:
            _write_json(stdout, {"profileId": command.profile.profile_id})
            return 0
        engine = engine_factory(command.database_dsn)
        try:
            store = (_postgres_store if store_factory is None else store_factory)(engine)
            evidence = await store.list_records(command.profile.profile_id, command.repository_id)
        finally:
            await engine.dispose()
        now = (SystemClock() if clock is None else clock).now()
        assessment = evaluate_rollout_evidence(command.profile, evidence, now=now)
        blocking = tuple(
            record for record in evidence.records if record.comparison.blocks_enforcement
        )
        # The assessment covers only the surfaces that the profile names; a blocker of any
        # other surface can still refuse the receipt.
        satisfied = assessment.satisfied and not blocking
        _write_json(stdout, _report(assessment, blocking, now, satisfied=satisfied))
        return 0 if satisfied else 3
    except ShadowEvidenceCliError as error:
        _write_json(stderr, {"code": error.code})
        return 2
    except PersistenceInvariantViolation:
        _write_json(stderr, {"code": "retained_evidence_invalid"})
        return 4
    except Exception:
        _write_json(stderr, {"code": "configuration_or_storage_failure"})
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    if admit_python_runtime() is not None:
        _write_json(sys.stderr, {"code": "unsupported_python_runtime"})
        return 2
    return asyncio.run(
        run_shadow_evidence(
            sys.argv[1:] if argv is None else argv, stdout=sys.stdout, stderr=sys.stderr
        )
    )


def _postgres_store(engine: AsyncEngine) -> ShadowEvidencePersistence:
    return TransactionalShadowEvidenceStore(lambda: PostgresShadowReconciliationUnitOfWork(engine))


def _report(
    assessment: RolloutEvidenceAssessment,
    blocking: tuple[ShadowEvidenceRecord, ...],
    now: datetime,
    *,
    satisfied: bool,
) -> dict[str, object]:
    return {
        "schemaVersion": "ci-coordinator-shadow-evidence-report/v1",
        "profileId": assessment.profile_id,
        "repositoryId": assessment.repository_id,
        "evaluatedAt": _timestamp(now),
        "satisfied": satisfied,
        "surfaces": [
            {
                "surface": item.surface,
                "state": item.state.value,
                "safeComparisonCount": item.safe_comparison_count,
                "blockedComparisonCount": item.blocked_comparison_count,
                "observedDurationSeconds": item.observed_duration_seconds,
            }
            for item in assessment.surfaces
        ],
        "blockingRecords": [_blocking_record(record) for record in blocking],
    }


def _blocking_record(record: ShadowEvidenceRecord) -> dict[str, object]:
    candidate = record.comparison.candidate
    return {
        "surface": candidate.surface,
        "classification": record.comparison.classification.value,
        "observedAt": _timestamp(record.observed_at),
        "repository": candidate.repo,
        "reconciliationSubjectId": candidate.event,
        "baseSha": candidate.base_sha,
        "headSha": candidate.head_sha,
        "configEpochId": candidate.config_epoch,
        "candidatePlanId": candidate.candidate_plan,
    }


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _write_json(output: TextIO, value: object) -> None:
    output.write(canonical_json(value).decode("utf-8") + "\n")

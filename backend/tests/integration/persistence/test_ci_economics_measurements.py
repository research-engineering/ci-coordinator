from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Literal, cast

import pytest
from sqlalchemy import delete, text, update
from tests.integration.persistence._ci_economics_support import (
    database_now,
    snapshot,
    store,
    subject,
)

from ci_coordinator.ci_economics import CiEconomicsStoreUnavailable, ProviderAttemptSnapshot
from ci_coordinator.ci_economics.model import AttemptIdentity
from ci_coordinator.ci_economics.read_models import IndependentAttemptSnapshot
from ci_coordinator.ci_economics.sources import ProviderRunCollectionSource
from ci_coordinator.integrations.github.ci_economics_provider import GitHubCiEconomicsProvider
from ci_coordinator.integrations.github.reconciliation_observer import (
    GitHubActionsReconciliationObserver,
)
from ci_coordinator.integrations.github.reconciliation_observer_decoding import (
    ProviderJob,
    decode_job_page,
)
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.schema import (
    ci_workflow_attempt_collections,
    ci_workflow_attempt_snapshot_jobs,
    ci_workflow_attempt_snapshots,
)

pytestmark = pytest.mark.persistence


@pytest.mark.parametrize(
    "mutation", ["digest", "job_count", "missing_jobs", "missing_source", "source_head"]
)
def test_retained_read_rejects_inconsistent_database_evidence(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    mutation: Literal["digest", "job_count", "missing_jobs", "missing_source", "source_head"],
) -> None:
    async def scenario() -> None:
        runtime = create_postgres_engine(runtime_postgres_database_url)
        admin = create_postgres_engine(postgres_database_url)
        try:
            now = await database_now(runtime)
            evidence = snapshot(subject(410), now)
            source = ProviderRunCollectionSource(evidence.attempt, now, "2026-03-10", "a" * 64)
            evidence = replace(evidence, subject_id=source.source_id)
            repository = store(runtime)
            assert await repository.register_provider_source(source) == "registered"
            claim = await repository.claim_next(worker_id="1" * 64)
            assert claim is not None
            assert await repository.record_snapshot(claim, evidence) == "captured"
            assert await repository.load_measurements(evidence.attempt) is not None
            async with admin.begin() as connection:
                await connection.execute(text("SET LOCAL session_replication_role = replica"))
                if mutation in {"digest", "job_count"}:
                    values: dict[str, object] = (
                        {"snapshot_digest": "b" * 64} if mutation == "digest" else {"job_count": 2}
                    )
                    statement = (
                        update(ci_workflow_attempt_snapshots)
                        .where(ci_workflow_attempt_snapshots.c.subject_id == source.source_id)
                        .values(values)
                    )
                    await connection.execute(statement)
                elif mutation == "missing_jobs":
                    await connection.execute(
                        delete(ci_workflow_attempt_snapshot_jobs).where(
                            ci_workflow_attempt_snapshot_jobs.c.subject_id == source.source_id
                        )
                    )
                elif mutation == "missing_source":
                    await connection.execute(
                        delete(ci_workflow_attempt_collections).where(
                            ci_workflow_attempt_collections.c.subject_id == source.source_id
                        )
                    )
                else:
                    assert mutation == "source_head"
                    await connection.execute(
                        update(ci_workflow_attempt_collections)
                        .where(ci_workflow_attempt_collections.c.subject_id == source.source_id)
                        .values(head_sha="b" * 40)
                    )
            with pytest.raises(CiEconomicsStoreUnavailable):
                await repository.load_measurements(evidence.attempt)
        finally:
            await runtime.dispose()
            await admin.dispose()

    asyncio.run(scenario())


class _PartialRerun:
    """Real decoding of one executed, one repeated and one skipped job of a second attempt."""

    async def load_attempt_identity(
        self, attempt: AttemptIdentity, *, require_completed: bool = False
    ) -> tuple[ProviderJob, ...]:
        times = (
            ("success", "11:00:00", "11:00:07", "11:01:07"),
            ("success", "11:00:00", "10:00:10", "10:05:00"),
            ("skipped", "11:01:08", "11:01:08", "11:01:07"),
        )
        jobs = [
            {
                "id": job_id,
                "run_id": attempt.workflow_run_id,
                "head_sha": attempt.head_sha,
                "name": f"job-{job_id}",
                "status": "completed",
                "conclusion": conclusion,
                "created_at": f"2026-12-22T{created}Z",
                "started_at": f"2026-12-22T{started}Z",
                "completed_at": f"2026-12-22T{completed}Z",
                "labels": ["linux"],
                "runner_id": None if conclusion == "skipped" else 11,
                "runner_name": None if conclusion == "skipped" else "runner-a",
            }
            for job_id, (conclusion, created, started, completed) in enumerate(times, start=1)
        ]
        page = decode_job_page(
            json.dumps({"total_count": len(jobs), "jobs": jobs}).encode(),
            expected_run_id=attempt.workflow_run_id,
            expected_head_sha=attempt.head_sha,
        )
        assert page is not None
        return page.jobs


def test_partial_rerun_is_retained_and_measured_without_repeated_work(
    runtime_postgres_database_url: str,
) -> None:
    async def scenario() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            now = await database_now(engine)
            attempt = replace(snapshot(subject(411), now).attempt, run_attempt=2)
            source = ProviderRunCollectionSource(attempt, now, "2026-03-10", "a" * 64)
            repository = store(engine)
            assert await repository.register_provider_source(source) == "registered"
            claim = await repository.claim_next(worker_id="1" * 64)
            assert claim is not None
            evidence = await GitHubCiEconomicsProvider(
                cast(GitHubActionsReconciliationObserver, _PartialRerun())
            ).load_stable(source)
            assert isinstance(evidence, ProviderAttemptSnapshot)
            assert await repository.record_snapshot(claim, evidence) == "captured"

            measured = await repository.load_measurements(attempt)

            assert measured is not None
            assert isinstance(measured.snapshot, IndependentAttemptSnapshot)
            assert measured.snapshot.evidence == evidence
            occupancy = measured.measurements.runner_occupancy
            assert (occupancy.quality, occupancy.known_value_ms) == ("partial", 60_000)
            assert (occupancy.known_job_count, occupancy.total_job_count) == (2, 3)
        finally:
            await engine.dispose()

    asyncio.run(scenario())

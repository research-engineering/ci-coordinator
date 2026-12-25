from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from production_admission_support import ROLLOUT_PROFILE_ID

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.config_control.planning_projection import project_dynamic_ci_planning
from ci_coordinator.persistence import PostgresShadowReconciliationUnitOfWork
from ci_coordinator.persistence.production_cutover_unit_of_work import (
    PostgresProductionCutoverUnitOfWork,
)
from ci_coordinator.persistence.production_registration_adapter import (
    TransactionalProductionRegistrationStore,
)
from ci_coordinator.production_admission.cutover_commands import (
    ProductionCutoverApplied,
    ProductionCutoverRejected,
)
from ci_coordinator.reconciliation import ReconciliationSubject
from ci_coordinator.shadow_evidence_cli import run_shadow_evidence
from ci_coordinator.shadow_mode import (
    CoverageRelation,
    FullCiObservation,
    FullCiResult,
    ShadowCandidate,
    ShadowEvidenceRecord,
    ShadowEvidenceStored,
    compare_full_ci,
)

from ._production_cutover_support import CutoverDatabase, cutover_database
from ._reconciliation_support import POLICY, contract, database_time

pytestmark = pytest.mark.persistence

REJECTED = ProductionCutoverRejected("shadow_evidence_blocked")


@pytest.mark.parametrize("outcome", (FullCiResult.FAILED, FullCiResult.FAILED_UNATTRIBUTED))
@pytest.mark.parametrize("plan_id", ("full-ci-plan", '"classification":"safe"'))
def test_a_retained_blocker_of_an_enabled_surface_rejects_the_stage(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    outcome: FullCiResult,
    plan_id: str,
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            await _retain(db, _enabled_surface(db), FullCiResult.PASSED, run_id=901)
            await _retain(db, _enabled_surface(db), outcome, run_id=902, plan_id=plan_id)
            command = db.stage_command()

            assert (
                await db.store.stage(
                    command, grant=db.fixture.signed.grant, evidence=db.fixture.staged
                )
                == REJECTED
            )
            assert await db.store.inspect(db.fixture.draft.scope) is None
            assert await db.store.resolve(command) is None

    asyncio.run(scenario())


def test_a_blocker_retained_after_the_stage_rejects_activation_but_never_the_latch(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            staged = await db.stage()
            scope = db.fixture.draft.scope
            await _retain(
                db,
                _enabled_surface(db),
                FullCiResult.FAILED,
                scope=replace(scope, installation_id=scope.installation_id + 1),
            )

            latched = await db.begin(staged)

            assert latched.latch_override_id is not None
            assert await db.activate(latched) == REJECTED
            assert await db.store.inspect(db.fixture.draft.scope) == latched

    asyncio.run(scenario())


def test_only_evidence_about_the_activated_omissions_can_block_them(
    postgres_database_url: str, runtime_postgres_database_url: str
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            surface = _enabled_surface(db)
            scope = db.fixture.draft.scope
            await _retain(db, surface, FullCiResult.PASSED, run_id=901)
            await _retain(db, "removed-check", FullCiResult.FAILED, run_id=902)
            await _retain(db, surface, FullCiResult.FAILED, run_id=903, profile_id="9" * 64)
            await _retain(
                db,
                surface,
                FullCiResult.FAILED,
                run_id=904,
                scope=replace(scope, repository_id=scope.repository_id + 1),
            )

            latched = await db.begin(await db.stage())

            assert isinstance(await db.activate(latched), ProductionCutoverApplied)

    asyncio.run(scenario())


def test_the_read_only_command_shows_the_blocker_of_one_repository(
    postgres_database_url: str, runtime_postgres_database_url: str, tmp_path: Path
) -> None:
    async def scenario() -> None:
        async with cutover_database(postgres_database_url, runtime_postgres_database_url) as db:
            surface = _enabled_surface(db)
            scope = db.fixture.draft.scope
            document = tmp_path / "profile.json"
            document.write_text(json.dumps(_profile_document(surface)), encoding="utf-8")
            _code, identity = await _command(runtime_postgres_database_url, "profile-id", document)
            profile_id = identity["profileId"]
            assert type(profile_id) is str
            neighbour = replace(scope, repository_id=scope.repository_id + 1)
            await _retain(db, surface, FullCiResult.PASSED, run_id=901, profile_id=profile_id)
            await _retain(
                db, surface, FullCiResult.FAILED, run_id=902, profile_id=profile_id, scope=neighbour
            )

            code, own = await _command(
                runtime_postgres_database_url, "evaluate", document, scope.repository_id
            )
            [observed] = own["surfaces"]
            assert (code, observed["state"], observed["safeComparisonCount"]) == (
                3,
                "insufficient_duration",
                1,
            )
            assert own["blockingRecords"] == []

            code, other = await _command(
                runtime_postgres_database_url, "evaluate", document, neighbour.repository_id
            )
            assert (code, other["surfaces"][0]["state"]) == (3, "blocked")
            [blocker] = other["blockingRecords"]
            assert (blocker["surface"], blocker["classification"]) == (surface, "unsafe")

    asyncio.run(scenario())


def _profile_document(surface: str) -> dict[str, object]:
    return {
        "schemaVersion": "ci-shadow-rollout-evidence-profile/v1",
        "evaluatorVersion": "ci-shadow-rollout-evidence-evaluator/v2",
        "requirements": [
            {
                "surface": surface,
                "minimumComparisonCount": 1,
                "minimumObservationSeconds": 1,
                "maximumEvidenceAgeSeconds": 86400,
            }
        ],
    }


async def _command(
    database_url: str, operation: str, profile: Path, repository_id: int | None = None
) -> tuple[int, dict[str, Any]]:
    stdout, stderr = StringIO(), StringIO()
    code = await run_shadow_evidence(
        (
            operation,
            "--profile",
            str(profile),
            *(() if repository_id is None else ("--repository-id", str(repository_id))),
        ),
        environ={"CI_COORDINATOR_DATABASE_DSN": database_url},
        stdout=stdout,
        stderr=stderr,
    )
    assert stderr.getvalue() == ""
    return code, json.loads(stdout.getvalue())


def _enabled_surface(db: CutoverDatabase) -> str:
    planning = project_dynamic_ci_planning(db.fixture.draft)
    assert planning is not None
    return next(
        item.obligation_id for item in planning.validation_catalog.obligations if item.omit_allowed
    )


async def _retain(
    db: CutoverDatabase,
    surface: str,
    outcome: FullCiResult,
    *,
    run_id: int = 901,
    profile_id: str = ROLLOUT_PROFILE_ID,
    scope: RepositoryScope | None = None,
    plan_id: str = "full-ci-plan",
) -> None:
    observed = db.fixture.draft.scope if scope is None else scope
    subject = ReconciliationSubject.create(
        installation_id=observed.installation_id,
        repository_id=observed.repository_id,
        event_name="push",
        ref="refs/heads/master",
        base_sha="a" * 40,
        head_sha="b" * 40,
        workflow_run_id=run_id,
        run_attempt=1,
    )
    registrations = TransactionalProductionRegistrationStore(
        lambda: PostgresProductionCutoverUnitOfWork(db.runtime), POLICY
    )
    assert await registrations.register_full_ci(subject, contract())
    facts = {
        "repo": "example-org/consumer",
        "event": subject.subject_id,
        "base_sha": subject.base_sha,
        "head_sha": subject.head_sha,
        "config_epoch": db.fixture.draft.epoch_id,
        "policy_hash": "c" * 64,
        "diff_hash": "d" * 64,
        "graph_hash": "e" * 64,
        "baseline_plan": plan_id,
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
    async with PostgresShadowReconciliationUnitOfWork(db.runtime) as transaction:
        stored = await transaction.shadow_evidence.record(
            ShadowEvidenceRecord(profile_id, await database_time(db.runtime), comparison)
        )
        assert isinstance(stored, ShadowEvidenceStored)
        await transaction.commit()

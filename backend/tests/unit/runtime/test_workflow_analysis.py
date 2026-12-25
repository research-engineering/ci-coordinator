from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx2 as httpx
import pytest
from anyio import BrokenWorkerProcess, move_on_after, to_process
from control_plane_http_support import (
    StaticControlPlaneAuthenticator,
    StaticRoleAdmission,
    human_principal,
)
from fastapi import FastAPI

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.dependencies import (
    HttpRouteDependencies,
    ObservabilityRouteDependencies,
    WorkflowDiscoveryRouteDependencies,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.observability import ReadinessStatus, RuntimeMetrics
from ci_coordinator.runtime.workflow_analysis import analyze_workflow_snapshot_in_worker
from ci_coordinator.workflow_discovery import (
    RepositoryIdentity,
    RepositoryWorkflowSnapshot,
    SnapshotAnalysisOutcome,
    WorkflowDiscoveryCompleted,
    WorkflowDiscoveryService,
    WorkflowDiscoveryUnavailable,
    WorkflowSource,
    analyze_workflow_snapshot,
)
from ci_coordinator.workflow_discovery.ports import WorkflowSnapshotAnalysis
from ci_coordinator.workflow_discovery.source import git_blob_sha1

SCOPE = RepositoryScope(1, 2)
DISCOVERY_PATH = "/api/v1/workbench/repositories/1/2/workflow-discovery"


def _snapshot(*documents: str) -> RepositoryWorkflowSnapshot:
    contents = tuple(document.encode() for document in documents)
    return RepositoryWorkflowSnapshot.create(
        repository=RepositoryIdentity(SCOPE, "example", "repo", "master"),
        revision="a" * 40,
        sources=tuple(
            WorkflowSource(
                f".github/workflows/w{index}.yml", git_blob_sha1(content), len(content), content
            )
            for index, content in enumerate(contents)
        ),
    )


def _small_snapshot() -> RepositoryWorkflowSnapshot:
    return _snapshot(
        "name: CI\non:\n  workflow_dispatch:\n  push:\njobs:\n"
        "  full:\n    name: Full CI\n    steps:\n      - run: make\n",
        "jobs: [unsupported]\n",
    )


def _dense_snapshot() -> RepositoryWorkflowSnapshot:
    variables = "".join(f"      KEY_{index}: value\n" for index in range(9_000))
    return _snapshot(*(f"on: push\njobs:\n  dense:\n    env:\n{variables}" for _ in range(20)))


def _oversized_snapshot() -> RepositoryWorkflowSnapshot:
    return _snapshot(
        "on: push\njobs:\n" + "".join(f"  job-{index}: {{}}\n" for index in range(257))
    )


@pytest.mark.parametrize("default_branch_head", (True, False))
def test_worker_preserves_the_complete_analysis_outcome(default_branch_head: bool) -> None:
    snapshot = _small_snapshot()

    result = asyncio.run(analyze_workflow_snapshot_in_worker(snapshot, default_branch_head))

    assert isinstance(result, WorkflowDiscoveryCompleted)
    assert result == analyze_workflow_snapshot(snapshot, default_branch_head)


def test_worker_preserves_a_typed_analysis_limit() -> None:
    result = asyncio.run(analyze_workflow_snapshot_in_worker(_oversized_snapshot(), True))

    assert result == WorkflowDiscoveryUnavailable("report_limit_exceeded")


@pytest.mark.parametrize("failure_type", (BrokenWorkerProcess, OSError))
def test_worker_failure_is_typed_unavailability(
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[Exception],
) -> None:
    async def run_sync(*_: object, **__: object) -> object:
        raise failure_type

    monkeypatch.setattr(to_process, "run_sync", run_sync)

    result = asyncio.run(analyze_workflow_snapshot_in_worker(_small_snapshot(), True))

    assert result == WorkflowDiscoveryUnavailable("unavailable")


def test_cancel_scope_ends_an_analysis_that_already_runs() -> None:
    async def scenario() -> bool:
        await analyze_workflow_snapshot_in_worker(_small_snapshot(), True)
        with move_on_after(0.5) as scope:
            await analyze_workflow_snapshot_in_worker(_dense_snapshot(), True)
        return scope.cancelled_caught

    assert asyncio.run(scenario())


def test_request_deadline_ends_a_long_analysis_while_other_requests_are_served() -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        async def analyze(
            snapshot: RepositoryWorkflowSnapshot, default_branch_head: bool
        ) -> SnapshotAnalysisOutcome:
            started.set()
            return await analyze_workflow_snapshot_in_worker(snapshot, default_branch_head)

        reader = _Reader(_dense_snapshot())
        transport = httpx.ASGITransport(app=_application(reader, analyze))
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as client:
            discovery = asyncio.create_task(client.get(DISCOVERY_PATH))
            await started.wait()
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert not discovery.done()
            expired = await discovery

        assert (expired.status_code, expired.json()) == (
            503,
            {"ok": False, "error": "unavailable"},
        )
        assert not reader.held
        following = await analyze_workflow_snapshot_in_worker(_small_snapshot(), True)
        assert following == analyze_workflow_snapshot(_small_snapshot(), True)

    asyncio.run(scenario())


@dataclass
class _Reader:
    snapshot: RepositoryWorkflowSnapshot
    held: bool = False

    @asynccontextmanager
    async def read(
        self, *, scope: RepositoryScope, revision: str | None
    ) -> AsyncGenerator[RepositoryWorkflowSnapshot]:
        self.held = True
        try:
            yield self.snapshot
        finally:
            self.held = False


class _Authorizer:
    async def allows_scope(self, *, actor: str, scope: RepositoryScope) -> bool:
        return True


async def _ready() -> ReadinessStatus:
    return ReadinessStatus(True, ())


def _application(reader: _Reader, analysis: WorkflowSnapshotAnalysis) -> FastAPI:
    return create_app(
        HttpRouteDependencies(
            observability=ObservabilityRouteDependencies(
                readiness=_ready, metrics=RuntimeMetrics()
            ),
            workflow_discovery=WorkflowDiscoveryRouteDependencies(
                authenticator=StaticControlPlaneAuthenticator(human_principal()),
                role_admission=StaticRoleAdmission(),
                use_case=WorkflowDiscoveryService(
                    authorizer=_Authorizer(), reader=reader, analysis=analysis
                ),
            ),
        ),
        request_timeout_seconds=3,
    )

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from ci_coordinator.integrations.github.base_revision import GitHubBaseRevisionVerifier
from ci_coordinator.integrations.github.contracts import (
    GitHubPaginationEvidence,
    GitHubQueryParameter,
    GitHubResponse,
    GitHubTransportFailure,
    GitHubTransportResult,
)

from .test_github_repository_context import (
    BASE_SHA,
    _Factory,
    _json,
    _request,
    _response,
    _Transport,
)

ACTIVATED_AT = datetime(2026, 7, 14, 12, tzinfo=UTC)
WORKFLOW_PATH = ".github/workflows/full-check.yml"
type Run = dict[str, object]


def workflow_run(**changes: object) -> Run:
    return {
        "id": 6001,
        "repository": {"id": 202},
        "path": WORKFLOW_PATH,
        "head_sha": BASE_SHA,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-07-14T13:00:00Z",
        **changes,
    }


def workflow_runs(*runs: Run, total: int | None = None) -> GitHubResponse:
    return _response(
        _json({"total_count": len(runs) if total is None else total, "workflow_runs": list(runs)})
    )


def _verified(answer: GitHubTransportResult) -> tuple[bool, _Transport]:
    transport = _Transport(lambda _: answer)
    result = asyncio.run(
        GitHubBaseRevisionVerifier(_Factory(transport)).is_verified(
            _request(), workflow_path=WORKFLOW_PATH, policy_activated_at=ACTIVATED_AT
        )
    )
    return result, transport


@pytest.mark.parametrize(
    "runs",
    [
        (workflow_run(),),
        (workflow_run(event="merge_group"),),
        (workflow_run(path=WORKFLOW_PATH + "@refs/heads/main"),),
        (workflow_run(created_at="2026-07-14T12:01:00Z"),),
        (workflow_run(), workflow_run(created_at="2026-07-13T00:00:00Z")),
        (workflow_run(), workflow_run(event="pull_request", conclusion="failure")),
    ],
    ids=[
        "push",
        "merge-group",
        "path-with-ref",
        "settled-activation",
        "older-policy-run-also-green",
        "pull-request-run-is-irrelevant",
    ],
)
def test_successful_runs_of_the_same_workflow_verify_the_base(runs: tuple[Run, ...]) -> None:
    verified, transport = _verified(workflow_runs(*runs))

    assert verified is True
    assert [(request.operation, request.path, request.query) for request in transport.requests] == [
        (
            "actions.list_workflow_runs",
            "/repos/acme/repository/actions/workflows/full-check.yml/runs",
            (
                GitHubQueryParameter("head_sha", BASE_SHA),
                GitHubQueryParameter("page", "1"),
                GitHubQueryParameter("per_page", "20"),
            ),
        )
    ]


@pytest.mark.parametrize(
    "answer",
    [
        workflow_runs(),
        workflow_runs(workflow_run(conclusion="failure")),
        workflow_runs(workflow_run(conclusion="cancelled")),
        workflow_runs(workflow_run(status="in_progress", conclusion=None)),
        workflow_runs(workflow_run(), workflow_run(conclusion="failure")),
        workflow_runs(workflow_run(event="pull_request")),
        workflow_runs(workflow_run(event="workflow_dispatch")),
        workflow_runs(workflow_run(created_at="2026-07-14T11:59:59Z")),
        workflow_runs(workflow_run(created_at="2026-07-14T12:00:59Z")),
        workflow_runs(workflow_run(created_at="2026-07-14T13:00:00")),
        workflow_runs(workflow_run(created_at=None)),
        workflow_runs(workflow_run(head_sha="f" * 40)),
        workflow_runs(workflow_run(repository={"id": 203})),
        workflow_runs(workflow_run(repository=None)),
        workflow_runs(workflow_run(path=".github/workflows/other.yml")),
        workflow_runs(workflow_run(), total=2),
        _response(b"{}"),
        _response(b"[]"),
        GitHubTransportFailure(kind="unavailable", message="offline"),
        replace(
            workflow_runs(workflow_run()),
            pagination=GitHubPaginationEvidence(
                complete=False,
                pages_observed=1,
                item_count=1,
                next_page="https://api.github.com/next",
                termination="next_page",
            ),
        ),
    ],
    ids=[
        "never-run",
        "failed",
        "superseded",
        "still-running",
        "one-of-two-failed",
        "only-a-pull-request-run",
        "only-a-manual-run",
        "before-active-policy",
        "during-activation",
        "naive-time",
        "missing-time",
        "other-commit",
        "other-repository",
        "missing-repository",
        "other-workflow",
        "incomplete-count",
        "missing-runs",
        "malformed",
        "provider-unavailable",
        "further-pages",
    ],
)
def test_any_other_evidence_leaves_the_base_unverified(answer: GitHubTransportResult) -> None:
    verified, _ = _verified(answer)

    assert verified is False

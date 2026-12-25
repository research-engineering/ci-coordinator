from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, Literal

from ci_coordinator.github_ingestion.provenance import GitHubRepository, WebhookProvenance
from ci_coordinator.kernel import canonical_json

MAX_WORKFLOW_OBSERVATION_BYTES: Final = 16_384

type WorkflowRunStatus = Literal[
    "requested",
    "queued",
    "in_progress",
    "waiting",
    "completed",
    "unknown",
]
type WorkflowRunConclusion = Literal[
    "success",
    "failure",
    "cancelled",
    "timed_out",
    "skipped",
    "neutral",
    "action_required",
    "startup_failure",
    "stale",
]
type WorkflowJobConclusion = Literal[
    "success",
    "failure",
    "cancelled",
    "timed_out",
    "skipped",
    "neutral",
    "action_required",
    "startup_failure",
    "stale",
]


@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    provenance: WebhookProvenance
    repository: GitHubRepository
    action: str | None


@dataclass(frozen=True, slots=True)
class NormalizedPushEvent(NormalizedEvent):
    ref: str
    base_sha: str
    head_sha: str
    deleted: bool
    kind: Literal["push"] = field(default="push", init=False)


@dataclass(frozen=True, slots=True)
class NormalizedPullRequestEvent(NormalizedEvent):
    pull_request_number: int
    base_sha: str
    head_sha: str
    kind: Literal["pull_request"] = field(default="pull_request", init=False)


@dataclass(frozen=True, slots=True)
class NormalizedMergeGroupEvent(NormalizedEvent):
    base_sha: str
    head_sha: str
    head_ref: str | None
    kind: Literal["merge_group"] = field(default="merge_group", init=False)


@dataclass(frozen=True, slots=True)
class NormalizedWorkflowRunEvent(NormalizedEvent):
    workflow_run_id: int
    run_attempt: int
    workflow_id: int | None
    workflow_file: str
    workflow_name: str
    head_branch: str | None
    head_sha: str
    workflow_event: str
    status: WorkflowRunStatus
    conclusion: WorkflowRunConclusion | None
    created_at: datetime | None
    run_started_at: datetime | None
    updated_at: datetime | None
    kind: Literal["workflow_run"] = field(default="workflow_run", init=False)


@dataclass(frozen=True, slots=True)
class WorkflowJobRunnerIdentity:
    runner_id: int
    runner_name: str
    runner_group_id: int | None
    runner_group_name: str | None


@dataclass(frozen=True, slots=True)
class NormalizedWorkflowJobEvent(NormalizedEvent):
    workflow_run_id: int
    run_attempt: int
    head_sha: str
    workflow_job_id: int
    job_name: str
    status: Literal["completed"]
    conclusion: WorkflowJobConclusion
    created_at: datetime
    started_at: datetime
    completed_at: datetime
    labels: tuple[str, ...]
    runner: WorkflowJobRunnerIdentity | None
    kind: Literal["workflow_job"] = field(default="workflow_job", init=False)


type NormalizedGitHubEvent = (
    NormalizedPushEvent
    | NormalizedPullRequestEvent
    | NormalizedMergeGroupEvent
    | NormalizedWorkflowRunEvent
    | NormalizedWorkflowJobEvent
)

type DurableWorkflowObservation = NormalizedWorkflowRunEvent | NormalizedWorkflowJobEvent


def workflow_observation_mapping(event: DurableWorkflowObservation) -> dict[str, object]:
    """Return the exact canonical evidence that one completed observation retains."""
    if type(event) is NormalizedWorkflowJobEvent:
        return _job_event_mapping(event)
    if type(event) is NormalizedWorkflowRunEvent:
        return _run_event_mapping(event)
    raise TypeError("workflow observation requires an exact normalized event")


def workflow_observation_fits_storage(event: DurableWorkflowObservation) -> bool:
    encoded = canonical_json(workflow_observation_mapping(event))
    return len(encoded) <= MAX_WORKFLOW_OBSERVATION_BYTES


def _job_event_mapping(event: NormalizedWorkflowJobEvent) -> dict[str, object]:
    return {
        "schemaVersion": "ci-workflow-job-observation/v1",
        "installationId": event.repository.installation_id,
        "repositoryId": event.repository.repository_id,
        "workflowRunId": event.workflow_run_id,
        "runAttempt": event.run_attempt,
        "headSha": event.head_sha,
        "providerJobId": event.workflow_job_id,
        "name": event.job_name,
        "status": event.status,
        "conclusion": event.conclusion,
        "createdAt": _format_instant(event.created_at),
        "startedAt": _format_instant(event.started_at),
        "completedAt": _format_instant(event.completed_at),
        "labels": list(event.labels),
        "runner": (
            None
            if event.runner is None
            else {
                "runnerId": event.runner.runner_id,
                "runnerName": event.runner.runner_name,
                "runnerGroupId": event.runner.runner_group_id,
                "runnerGroupName": event.runner.runner_group_name,
            }
        ),
    }


def _run_event_mapping(event: NormalizedWorkflowRunEvent) -> dict[str, object]:
    if event.created_at is None or event.run_started_at is None or event.updated_at is None:
        raise ValueError("completed workflow run requires complete timestamps")
    return {
        "schemaVersion": "ci-workflow-run-observation/v1",
        "installationId": event.repository.installation_id,
        "repositoryId": event.repository.repository_id,
        "workflowRunId": event.workflow_run_id,
        "runAttempt": event.run_attempt,
        "workflowId": event.workflow_id,
        "workflowFile": event.workflow_file,
        "workflowName": event.workflow_name,
        "headBranch": event.head_branch,
        "headSha": event.head_sha,
        "workflowEvent": event.workflow_event,
        "status": event.status,
        "conclusion": event.conclusion,
        "createdAt": _format_instant(event.created_at),
        "runStartedAt": _format_instant(event.run_started_at),
        "updatedAt": _format_instant(event.updated_at),
    }


def _format_instant(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("workflow observation timestamp must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")

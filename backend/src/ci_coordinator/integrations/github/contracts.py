from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

type GitHubHttpMethod = Literal["GET", "POST", "PATCH", "PUT", "DELETE"]
type GitHubOperation = Literal[
    "actions.get_workflow_run",
    "actions.get_workflow_run_attempt",
    "actions.list_repository_workflow_runs",
    "actions.list_workflow_run_attempt_jobs",
    "actions.list_workflow_runs",
    "app_identity.get_installation",
    "app_identity.get_repository_installation",
    "app_identity.list_installations",
    "checks.list_check_runs",
    "diff.compare",
    "diff.get_pull_request",
    "diff.list_pull_request_files",
    "governance_observation.get_repository",
    "governance_observation.list_effective_branch_rules",
    "provider_inventory.list_repositories",
    "repositories.get_by_id",
    "reviewer_attestation.get_permission",
    "reviewer_attestation.get_repository",
    "reviewer_attestation.get_user",
    "runner.list_group_self_hosted_runners",
    "runner.list_self_hosted_runners",
    "runner.list_visible_self_hosted_runner_groups",
    "workflow_authority.get_blob",
    "workflow_authority.get_commit",
    "workflow_authority.get_repository",
    "workflow_authority.get_tree",
    "workflow_catalog.get_content",
    "workflow_catalog.get_workflow",
    "workflow_catalog.list_workflows",
    "workflow_discovery.get_blob",
    "workflow_discovery.get_commit",
    "workflow_discovery.get_recursive_tree",
    "workflow_discovery.get_reference",
    "workflow_discovery.get_repository",
    "workflow_discovery.get_tree",
]
type GitHubPaginationTermination = Literal[
    "not_paginated",
    "exhausted",
    "next_page",
    "page_limit",
    "unknown",
]
type GitHubTransportFailureKind = Literal["cancelled", "timeout", "unavailable"]
type GitHubFailureKind = Literal[
    "missing_api_version_provenance",
    "api_version_provenance_mismatch",
    "cancelled",
    "timeout",
    "transport_unavailable",
    "rate_limited",
    "forbidden",
    "not_found",
    "non_success",
]


@dataclass(frozen=True, slots=True)
class GitHubHeader:
    name: str
    value: str

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("GitHub header name must not be empty")


@dataclass(frozen=True, slots=True)
class GitHubQueryParameter:
    name: str
    value: str

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("GitHub query parameter name must not be empty")


@dataclass(frozen=True, slots=True)
class GitHubPaginationEvidence:
    complete: bool
    pages_observed: int
    item_count: int | None
    next_page: str | None
    termination: GitHubPaginationTermination

    def __post_init__(self) -> None:
        if self.pages_observed < 1:
            raise ValueError("GitHub pagination must record at least one observed page")
        if self.item_count is not None and self.item_count < 0:
            raise ValueError("GitHub pagination item_count must not be negative")
        if self.complete and self.next_page is not None:
            raise ValueError("complete GitHub pagination cannot retain a next page")
        if not self.complete and self.termination in {"not_paginated", "exhausted"}:
            raise ValueError("incomplete GitHub pagination requires a non-terminal reason")
        if self.complete and self.termination == "next_page":
            raise ValueError("next_page pagination termination is incomplete")

    @classmethod
    def not_paginated(cls) -> GitHubPaginationEvidence:
        return cls(
            complete=True,
            pages_observed=1,
            item_count=None,
            next_page=None,
            termination="not_paginated",
        )


@dataclass(frozen=True, slots=True)
class GitHubRateLimitEvidence:
    limit: int | None
    remaining: int | None
    reset_at: str | None
    retry_after: str | None

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 0:
            raise ValueError("GitHub rate limit must not be negative")
        if self.remaining is not None and self.remaining < 0:
            raise ValueError("GitHub rate limit remaining count must not be negative")


@dataclass(frozen=True, slots=True)
class GitHubRequest:
    operation: str
    method: GitHubHttpMethod
    path: str
    api_version: str | None
    query: tuple[GitHubQueryParameter, ...] = ()
    headers: tuple[GitHubHeader, ...] = ()
    body: bytes | None = None

    def __post_init__(self) -> None:
        if not self.operation:
            raise ValueError("GitHub operation must not be empty")
        if not self.path.startswith("/"):
            raise ValueError("GitHub request path must start with '/'")


@dataclass(frozen=True, slots=True)
class GitHubResponse:
    status: int
    api_version: str | None
    headers: tuple[GitHubHeader, ...]
    body: bytes
    pagination: GitHubPaginationEvidence
    rate_limit: GitHubRateLimitEvidence | None = None
    received_at: datetime | None = None

    def __post_init__(self) -> None:
        if not 100 <= self.status <= 599:
            raise ValueError("GitHub response status must be an HTTP status code")
        if self.received_at is not None and (
            type(self.received_at) is not datetime
            or self.received_at.tzinfo is None
            or self.received_at.utcoffset() is None
        ):
            raise ValueError("GitHub response receipt time must be an aware datetime")


@dataclass(frozen=True, slots=True)
class GitHubTransportFailure:
    kind: GitHubTransportFailureKind
    message: str
    rate_limit: GitHubRateLimitEvidence | None = None

    def __post_init__(self) -> None:
        if not self.message:
            raise ValueError("GitHub transport failure message must not be empty")


@dataclass(frozen=True, slots=True)
class GitHubFailure:
    kind: GitHubFailureKind
    request: GitHubRequest
    message: str
    response: GitHubResponse | None = None
    rate_limit: GitHubRateLimitEvidence | None = None

    @property
    def status(self) -> int | None:
        return self.response.status if self.response is not None else None


@dataclass(frozen=True, slots=True)
class GitHubSuccess:
    request: GitHubRequest
    response: GitHubResponse
    kind: Literal["success"] = "success"


@dataclass(frozen=True, slots=True)
class GitHubIncomplete:
    request: GitHubRequest
    response: GitHubResponse
    kind: Literal["incomplete"] = "incomplete"


@dataclass(frozen=True, slots=True)
class GitHubUnavailable:
    failure: GitHubFailure
    kind: Literal["unavailable"] = "unavailable"


type GitHubTransportResult = GitHubResponse | GitHubTransportFailure
type GitHubOutcome = GitHubSuccess | GitHubIncomplete | GitHubUnavailable

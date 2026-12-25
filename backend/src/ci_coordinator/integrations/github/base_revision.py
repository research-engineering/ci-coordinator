"""Provider evidence that a plan's base revision already passed the same workflow."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final

from ci_coordinator.integrations.github._response_decoding import (
    json_object_or_none,
    object_or_none,
)
from ci_coordinator.integrations.github._routes import GitHubPage, GitHubRepository
from ci_coordinator.integrations.github.actions_client import ActionsClient
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.contracts import GitHubSuccess
from ci_coordinator.integrations.github.reconciliation_observer_pagination import (
    terminal_pagination,
)
from ci_coordinator.integrations.github.transport import InstallationTransportFactory
from ci_coordinator.plan_issuance import PlanRequest

_WORKFLOW_DIRECTORY: Final = ".github/workflows/"
_RUN_PAGE: Final = GitHubPage(1, 20)
# Only these events execute the listed head commit itself. A pull request run executes
# a merge commit, and a manual run may have a narrower scope.
_COMMIT_EVENTS: Final = frozenset({"push", "merge_group"})
# The activation time is read before its transaction commits, on another clock.
_ACTIVATION_SETTLING: Final = timedelta(seconds=60)


class GitHubBaseRevisionVerifier:
    """Admit a base commit only when every run of the workflow on it succeeded."""

    def __init__(self, transport_factory: InstallationTransportFactory) -> None:
        self._transport_factory = transport_factory

    async def is_verified(
        self,
        request: PlanRequest,
        *,
        workflow_path: str,
        policy_activated_at: datetime,
    ) -> bool:
        client = ActionsClient(
            self._transport_factory.for_installation(
                request.installation_id, repository_id=request.repository_id
            ),
            api_version=GITHUB_API_VERSION,
        )
        outcome = await client.list_workflow_runs(
            GitHubRepository(request.owner, request.repository),
            workflow_path.removeprefix(_WORKFLOW_DIRECTORY),
            head_sha=request.base_sha,
            page=_RUN_PAGE,
        )
        if not isinstance(outcome, GitHubSuccess) or not terminal_pagination(
            outcome.response.pagination
        ):
            return False
        page = json_object_or_none(outcome.response.body)
        runs = None if page is None else page.get("workflow_runs")
        if page is None or not isinstance(runs, list) or page.get("total_count") != len(runs):
            return False

        verified = False
        for item in runs:
            run = object_or_none(item)
            repository = None if run is None else object_or_none(run.get("repository"))
            if (
                run is None
                or repository is None
                or repository.get("id") != request.repository_id
                or run.get("head_sha") != request.base_sha
                or not _names_workflow(run.get("path"), workflow_path)
            ):
                return False
            if run.get("event") not in _COMMIT_EVENTS:
                continue
            created_at = _timestamp_or_none(run.get("created_at"))
            if (
                run.get("status") != "completed"
                or run.get("conclusion") != "success"
                or created_at is None
            ):
                return False
            verified = verified or created_at >= policy_activated_at + _ACTIVATION_SETTLING
        return verified


def _names_workflow(value: object, workflow_path: str) -> bool:
    # The provider may append the workflow ref to the path.
    return type(value) is str and value.partition("@")[0] == workflow_path


def _timestamp_or_none(value: object) -> datetime | None:
    if type(value) is not str:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else None

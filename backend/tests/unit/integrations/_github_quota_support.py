"""A GitHub double that enforces one request quota per installation."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx2 as httpx
from cryptography.hazmat.primitives import serialization

from ci_coordinator.integrations.github import GitHubAppTransportFactory
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.installation_pauses import GitHubInstallationPauses
from ci_coordinator.kernel import FixedClock

from ._github_app_transport_support import APP_ID, _private_key

NOW = datetime(2026, 7, 14, 12, 0, tzinfo=UTC)
WORKFLOW_ID = 404
HEAD_SHA = "a" * 40


@dataclass
class Ticks:
    """Monotonic clock that only a test moves."""

    seconds: float = 0.0

    def now(self) -> float:
        return self.seconds


@dataclass
class QuotaGitHub:
    """Repositories by installation, and the creation time of each run by repository."""

    repositories: dict[int, tuple[int, ...]]
    runs: dict[int, dict[int, datetime]] = field(default_factory=dict)
    quota: dict[int, int] = field(default_factory=dict)
    reset_seconds: int = 600
    unavailable: bool = False
    requests: list[tuple[int, str]] = field(default_factory=list)
    refused: list[tuple[int, str]] = field(default_factory=list)

    def factory(self, pauses: GitHubInstallationPauses | None = None) -> GitHubAppTransportFactory:
        return GitHubAppTransportFactory(
            app_id=APP_ID,
            private_key_pem=_private_pem(),
            clock=FixedClock(NOW),
            transport=httpx.MockTransport(self.answer),
            installation_pauses=pauses,
        )

    def sent(self, installation_id: int) -> int:
        return sum(1 for known, _ in self.requests if known == installation_id)

    async def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/app/installations/"):
            installation_id = int(path.split("/")[3])
            self.requests.append((installation_id, path))
            if path.endswith("/access_tokens"):
                expires_at = (NOW + timedelta(hours=1)).isoformat()
                return _json({"token": f"token-{installation_id}", "expires_at": expires_at}, 201)
            account = {"id": 77, "login": "acme", "type": "Organization"}
            return _json(
                {
                    "id": installation_id,
                    "repository_selection": "all",
                    "suspended_at": None,
                    "account": account,
                }
            )
        installation_id = int(request.headers["authorization"].removeprefix("Bearer token-"))
        self.requests.append((installation_id, path))
        if self.unavailable:
            return _json({"message": "unavailable"}, 503)
        remaining = self.quota.get(installation_id)
        if remaining == 0:
            self.refused.append((installation_id, path))
            return _json(
                {"message": f"API rate limit exceeded for installation ID {installation_id}."},
                403,
                {
                    "x-ratelimit-limit": "5000",
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(int(NOW.timestamp()) + self.reset_seconds),
                },
            )
        if remaining is not None:
            self.quota[installation_id] = remaining - 1
        return self._read(self.repositories[installation_id], path, request.url.params)

    def _read(
        self, repositories: tuple[int, ...], path: str, query: httpx.QueryParams
    ) -> httpx.Response:
        if path == "/installation/repositories":
            page, size = int(query["page"]), int(query["per_page"])
            listed = repositories[(page - 1) * size : page * size]
            following = f"https://api.github.com{path}?page={page + 1}&per_page={size}"
            return _json(
                {
                    "total_count": len(repositories),
                    "repositories": [_repository(identity) for identity in listed],
                },
                headers={"link": f'<{following}>; rel="next"'}
                if page * size < len(repositories)
                else None,
            )
        parts = path.split("/")
        if parts[1] == "repositories":
            return _json(_repository(int(parts[2])))
        repository_id = int(parts[3].removeprefix("service-"))
        runs = self.runs.get(repository_id, {})

        def run(run_id: int) -> dict[str, object]:
            return {
                "id": run_id,
                "run_attempt": 1,
                "repository": {"id": repository_id},
                "head_sha": HEAD_SHA,
                "created_at": _instant(runs[run_id]),
                "status": "completed",
                "conclusion": "success",
                "workflow_id": WORKFLOW_ID,
                "path": ".github/workflows/full.yml",
                "event": "push",
            }

        if parts[4:] == ["actions", "runs"]:
            first, last = query["created"].split("..")
            found = [run(known) for known in runs if first <= _instant(runs[known]) <= last]
            return _json({"total_count": len(found), "workflow_runs": found})
        run_id = int(parts[6])
        if parts[-1] != "jobs":
            return _json(run(run_id))
        created = _instant(runs[run_id])
        job = {
            "id": run_id * 10,
            "run_id": run_id,
            "run_attempt": 1,
            "head_sha": HEAD_SHA,
            "name": "tests",
            "status": "completed",
            "conclusion": "success",
            "created_at": created,
            "started_at": created,
            "completed_at": created,
            "labels": ["linux"],
            "runner_id": 5,
            "runner_group_id": 6,
            "runner_name": "runner",
            "runner_group_name": "group",
            "steps": [],
        }
        return _json({"total_count": 1, "jobs": [job]})


def _repository(repository_id: int) -> dict[str, object]:
    return {
        "id": repository_id,
        "node_id": f"R_{repository_id}",
        "name": f"service-{repository_id}",
        "full_name": f"acme/service-{repository_id}",
        "visibility": "private",
        "default_branch": "main",
        "archived": False,
        "disabled": False,
        "fork": False,
        "created_at": "2020-01-01T00:00:00Z",
        "owner": {"id": 77, "login": "acme"},
    }


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _private_pem() -> str:
    return (
        _private_key()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


def _json(
    value: object, status: int = 200, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        status,
        headers={
            "content-type": "application/json",
            "x-github-api-version-selected": GITHUB_API_VERSION,
            **(headers or {}),
        },
        stream=httpx.ByteStream(json.dumps(value).encode()),
    )

"""Process-local waits that GitHub's rate-limit answers impose on scheduled work."""

from __future__ import annotations

import math
from typing import Final

from ci_coordinator.integrations.github._rate_limits import refusal_wait_seconds
from ci_coordinator.integrations.github.contracts import (
    GitHubRequest,
    GitHubResponse,
    GitHubTransportFailure,
    GitHubTransportResult,
)
from ci_coordinator.integrations.github.transport import AppTransportFactory, GitHubTransport
from ci_coordinator.kernel import MonotonicClock

# A read that the wait refused must still be recognized when it reports back after the wait.
_REPORTING_MARGIN_SECONDS: Final = 5


class GitHubInstallationPauses:
    """Remember, per installation, until when GitHub refused further requests.

    Every installation request may report a refusal. Only scheduled work waits for it; the
    memory is lost with the process, and the first refused request then restores it.
    """

    def __init__(self, clock: MonotonicClock) -> None:
        self._clock = clock
        self._paused_until: dict[int, float] = {}

    def observe(self, installation_id: int, result: GitHubTransportResult) -> None:
        if not isinstance(result, GitHubResponse):
            return
        wait = refusal_wait_seconds(result)
        if wait is None:
            return
        now = self._clock.now()
        until = max(now + wait, self._paused_until.get(installation_id, now))
        self._paused_until = {
            known: end
            for known, end in self._paused_until.items()
            if end + _REPORTING_MARGIN_SECONDS > now
        }
        self._paused_until[installation_id] = until

    def paused_installations(self) -> frozenset[int]:
        now = self._clock.now()
        return frozenset(known for known, end in self._paused_until.items() if end > now)

    def wait_seconds(self, installation_id: int) -> int | None:
        """Return the wait of a read that just failed, or None when no refusal explains it."""
        end = self._paused_until.get(installation_id)
        if end is None:
            return None
        remaining = end - self._clock.now()
        return None if remaining <= -_REPORTING_MARGIN_SECONDS else max(1, math.ceil(remaining))


class ScheduledGitHubTransportFactory:
    """Transports for scheduled work: no request leaves for an installation that must wait."""

    def __init__(self, factory: AppTransportFactory, pauses: GitHubInstallationPauses) -> None:
        self._factory = factory
        self._pauses = pauses

    def for_app(self) -> GitHubTransport:
        return _ScheduledTransport(self._factory.for_app(), self._pauses, None)

    def for_installation(
        self, installation_id: int, *, repository_id: int | None
    ) -> GitHubTransport:
        return _ScheduledTransport(
            self._factory.for_installation(installation_id, repository_id=repository_id),
            self._pauses,
            installation_id,
        )


class _ScheduledTransport:
    def __init__(
        self,
        transport: GitHubTransport,
        pauses: GitHubInstallationPauses,
        installation_id: int | None,
    ) -> None:
        self._transport = transport
        self._pauses = pauses
        self._installation_id = installation_id

    async def send(self, request: GitHubRequest) -> GitHubTransportResult:
        paused = self._pauses.paused_installations()
        if (
            any(request.path == f"/app/installations/{known}" for known in paused)
            if self._installation_id is None
            else self._installation_id in paused
        ):
            return GitHubTransportFailure(
                kind="unavailable",
                message="GitHub installation waits for its rate limit",
            )
        return await self._transport.send(request)

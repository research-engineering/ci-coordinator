from __future__ import annotations

from typing import cast

import pytest

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.integrations.github import (
    GitHubHeader,
    GitHubPaginationEvidence,
    GitHubRateLimitEvidence,
    GitHubRequest,
    GitHubResponse,
    GitHubTransportFailure,
)
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.installation_pauses import (
    GitHubInstallationPauses,
    ScheduledGitHubTransportFactory,
)
from ci_coordinator.integrations.github.repository_membership import GitHubRepositoryAccess
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable

from ._github_app_transport_support import _request
from ._github_quota_support import NOW, QuotaGitHub, Ticks

SCOPE = RepositoryScope(101, 202)
OTHER = RepositoryScope(102, 203)


def _answer(
    status: int = 403,
    *,
    remaining: int | None = 0,
    reset: int | None = 600,
    retry: str | None = None,
    body: bytes = b"{}",
    headers: tuple[GitHubHeader, ...] = (),
) -> GitHubResponse:
    reset_at = None if reset is None else str(int(NOW.timestamp()) + reset)
    return GitHubResponse(
        status,
        GITHUB_API_VERSION,
        headers,
        body,
        GitHubPaginationEvidence.not_paginated(),
        GitHubRateLimitEvidence(5000, remaining, reset_at, retry),
        NOW,
    )


@pytest.mark.parametrize(
    ("answer", "wait"),
    [
        (_answer(), 600),
        (_answer(429), 600),
        (_answer(reset=3_600), 3_600),
        (_answer(remaining=None, reset=None, retry="30"), 30),
        (_answer(reset=20, retry="90"), 90),
        (_answer(reset=0), 1),
        # Without a usable time GitHub asks for at least one minute.
        (_answer(reset=None), 60),
        (_answer(reset=3_601), 60),
        (_answer(remaining=None, reset=None, retry="soon"), 60),
        (_answer(429, remaining=None, reset=None), 60),
        (
            _answer(
                remaining=10,
                reset=None,
                body=b'{"message":"You have exceeded a secondary rate limit"}',
            ),
            60,
        ),
        # An ordinary refusal, an outage and a success ask for no wait.
        (_answer(remaining=10), None),
        (_answer(503), None),
        (_answer(200), None),
    ],
)
def test_only_a_rate_limit_answer_imposes_its_bounded_wait(
    answer: GitHubResponse, wait: int | None
) -> None:
    clock = Ticks(1_000.0)
    pauses = GitHubInstallationPauses(clock)
    pauses.observe(101, answer)
    assert pauses.wait_seconds(101) == wait
    assert pauses.paused_installations() == (frozenset() if wait is None else {101})
    assert pauses.wait_seconds(102) is None
    if wait is not None:
        clock.seconds += wait - 0.5
        assert pauses.paused_installations() == {101} and pauses.wait_seconds(101) == 1
        clock.seconds += 0.5
        assert pauses.paused_installations() == frozenset()


def test_a_read_that_reports_shortly_after_the_wait_is_still_explained_by_it() -> None:
    clock = Ticks()
    pauses = GitHubInstallationPauses(clock)
    pauses.observe(101, _answer(retry="30", reset=None))
    clock.seconds = 34.9
    assert pauses.paused_installations() == frozenset() and pauses.wait_seconds(101) == 1
    clock.seconds = 35
    assert pauses.wait_seconds(101) is None


def test_a_shorter_answer_does_not_end_a_longer_wait_and_ended_waits_are_forgotten() -> None:
    clock = Ticks()
    pauses = GitHubInstallationPauses(clock)
    pauses.observe(101, _answer(reset=600))
    pauses.observe(101, _answer(retry="5", reset=None))
    pauses.observe(101, GitHubTransportFailure("timeout", "timed out"))
    assert pauses.wait_seconds(101) == 600
    clock.seconds = 700
    pauses.observe(102, _answer())
    assert set(pauses._paused_until) == {102}


async def test_scheduled_requests_wait_while_other_callers_and_installations_continue() -> None:
    github = QuotaGitHub({101: (202,), 102: (203,)}, quota={101: 1})
    clock = Ticks()
    pauses = GitHubInstallationPauses(clock)
    factory = github.factory(pauses)
    scheduled = GitHubRepositoryAccess(ScheduledGitHubTransportFactory(factory, pauses))
    try:
        assert await scheduled.allows_repository(SCOPE)
        with pytest.raises(RepositoryAccessUnavailable):
            await scheduled.allows_repository(SCOPE)
        assert github.refused == [(101, "/installation/repositories")]
        sent = github.sent(101)
        clock.seconds = 599
        for _ in range(3):
            with pytest.raises(RepositoryAccessUnavailable):
                await scheduled.allows_repository(SCOPE)
        assert github.sent(101) == sent
        assert await scheduled.allows_repository(OTHER)
        # An operator request is not scheduled: GitHub itself still decides about it.
        with pytest.raises(RepositoryAccessUnavailable):
            await GitHubRepositoryAccess(factory).allows_repository(SCOPE)
        assert github.sent(101) == sent + 2
        github.quota.clear()
        clock.seconds = 1_199
        assert await scheduled.allows_repository(SCOPE)
    finally:
        await factory.aclose()


async def test_a_refused_operator_request_pauses_scheduled_requests() -> None:
    github = QuotaGitHub({101: (202,)}, quota={101: 0})
    pauses = GitHubInstallationPauses(Ticks())
    factory = github.factory(pauses)
    try:
        request = _request(path="/repositories/202")
        direct = factory.for_installation(101, repository_id=202)
        assert cast(GitHubResponse, await direct.send(request)).status == 403
        sent = len(github.requests)
        scheduled = ScheduledGitHubTransportFactory(factory, pauses)
        refused = await scheduled.for_installation(101, repository_id=202).send(request)
        assert isinstance(refused, GitHubTransportFailure) and refused.kind == "unavailable"
        identity = GitHubRequest(
            "app_identity.get_installation", "GET", "/app/installations/101", GITHUB_API_VERSION
        )
        assert isinstance(await scheduled.for_app().send(identity), GitHubTransportFailure)
        assert len(github.requests) == sent
    finally:
        await factory.aclose()

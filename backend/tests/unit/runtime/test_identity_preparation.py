from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from io import StringIO

import httpx2 as httpx
import pytest
from integrations.keycloak import _support as identity

from ci_coordinator.control_plane_identity import KeycloakUnavailable
from ci_coordinator.integrations.keycloak import KeycloakIntegration
from ci_coordinator.observability import RuntimeDiagnosticObserver, StructuredEventLogger
from ci_coordinator.runtime import identity_preparation
from ci_coordinator.runtime.identity_preparation import IdentityProviderPreparation


class _Realm(httpx.AsyncBaseTransport):
    """A realm that refuses, stays silent or answers, under the control of the test."""

    def __init__(self) -> None:
        self.refuses = False
        self.keys: list[object] = [identity.public_jwk()]
        self.answers = asyncio.Event()
        self.answers.set()
        self.requests: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        await self.answers.wait()
        if self.refuses:
            raise httpx.ConnectError("private-realm-address", request=request)
        if str(request.url) == identity.DISCOVERY_URL:
            return identity.response(body=identity.discovery_document())
        assert str(request.url) == identity.JWKS_URI
        return identity.response(body=identity.json_bytes({"keys": self.keys}))


class _Harness:
    def __init__(self) -> None:
        self.realm = _Realm()
        self.clock = identity.ManualMonotonicClock()
        self.provider = KeycloakIntegration(
            issuer=identity.ISSUER,
            browser_client_id=identity.BROWSER_CLIENT_ID,
            browser_client_secret="browser-secret",
            api_client_id=identity.API_CLIENT_ID,
            redirect_uri=identity.REDIRECT_URI,
            post_logout_redirect_uri=identity.POST_LOGOUT_REDIRECT_URI,
            clock=self.clock,
            transport=self.realm,
        )
        self.output = StringIO()
        logger = logging.Logger("identity-preparation-test")
        logger.addHandler(logging.StreamHandler(self.output))
        self.preparation = IdentityProviderPreparation(
            self.provider, RuntimeDiagnosticObserver(StructuredEventLogger(logger))
        )

    def sign_in_starts(self) -> bool:
        try:
            self.provider.browser.authorization_url(
                state=identity.OPAQUE, nonce=identity.OPAQUE, code_challenge=identity.OPAQUE
            )
        except KeycloakUnavailable:
            return False
        return True

    def failures(self) -> list[tuple[str, str, str]]:
        records = [json.loads(line) for line in self.output.getvalue().splitlines()]
        return [(row["event"], row["stage"], row["exceptionType"]) for row in records]


_FAILURE = ("unexpected_failure", "identity_provider_prepare", "KeycloakUnavailable")


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():  # noqa: ASYNC110 - These states have no event.
            await asyncio.sleep(0.001)


def test_available_provider_is_ready_for_sign_in_when_startup_continues() -> None:
    async def scenario() -> None:
        h = _Harness()
        await h.preparation.prepare()
        assert h.sign_in_starts()
        assert h.preparation._retry_task is None
        await h.preparation.aclose()
        assert h.realm.requests == [identity.DISCOVERY_URL, identity.JWKS_URI]
        assert h.failures() == []

    asyncio.run(scenario())


def test_unavailable_provider_is_recorded_and_retried_until_sign_in_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(identity_preparation, "FAILED_REFRESH_RETRY_SECONDS", 0.01)

    async def scenario() -> None:
        h = _Harness()
        h.realm.refuses = True
        await h.preparation.prepare()
        assert not h.sign_in_starts()
        assert h.failures() == [_FAILURE]

        h.clock.value = 30
        await _until(lambda: len(h.realm.requests) == 2)
        await _until(lambda: len(h.failures()) >= 2)
        assert not h.sign_in_starts()

        h.realm.refuses = False
        h.clock.value = 60
        await _until(h.sign_in_starts)
        retry = h.preparation._retry_task
        assert retry is not None
        await _until(retry.done)
        recorded = h.failures()
        assert set(recorded) == {_FAILURE}
        assert h.provider._refresh_task is not None and not h.provider._refresh_task.done()
        await h.preparation.aclose()
        assert h.failures() == recorded
        assert "private-realm-address" not in h.output.getvalue()

    asyncio.run(scenario())


def test_login_redirect_without_an_admitted_key_does_not_end_the_recorded_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(identity_preparation, "FAILED_REFRESH_RETRY_SECONDS", 0.01)

    async def scenario() -> None:
        h = _Harness()
        h.realm.keys = [{**identity.public_jwk(), "alg": "RS384"}]
        await h.preparation.prepare()
        assert h.sign_in_starts()
        assert h.failures() == [_FAILURE]
        with pytest.raises(KeycloakUnavailable):
            await h.provider._keys.get_key(identity.KID)
        await _until(lambda: len(h.failures()) >= 2)

        h.realm.keys = [identity.public_jwk()]
        h.clock.value = 30
        retry = h.preparation._retry_task
        assert retry is not None
        await _until(retry.done)
        recorded = h.failures()
        assert set(recorded) == {_FAILURE}
        assert await h.provider._keys.get_key(identity.KID) is not None
        await h.preparation.aclose()
        assert h.failures() == recorded

    asyncio.run(scenario())


def test_silent_provider_holds_startup_only_for_its_bound_and_keeps_its_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert identity_preparation.IDENTITY_STARTUP_WAIT_SECONDS == 5
    monkeypatch.setattr(identity_preparation, "IDENTITY_STARTUP_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(identity_preparation, "FAILED_REFRESH_RETRY_SECONDS", 3_600)

    async def scenario() -> None:
        h = _Harness()
        h.realm.answers.clear()
        async with asyncio.timeout(5):
            await h.preparation.prepare()
        assert not h.sign_in_starts()
        assert h.failures() == []

        h.realm.answers.set()
        await _until(h.sign_in_starts)
        await _until(lambda: h.provider._refresh_task is not None)
        assert h.realm.requests == [identity.DISCOVERY_URL, identity.JWKS_URI]
        await h.preparation.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [RuntimeError("defect"), TimeoutError("defect")])
def test_other_preparation_failure_still_refuses_the_start(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    async def fail() -> None:
        raise failure

    async def scenario() -> None:
        h = _Harness()
        monkeypatch.setattr(h.provider, "prepare", fail)
        with pytest.raises(type(failure)) as observed:
            await h.preparation.prepare()
        assert observed.value is failure
        assert h.preparation._retry_task is None
        await h.preparation.aclose()
        assert not h.provider._http.is_open

    asyncio.run(scenario())


@pytest.mark.parametrize("silent", [False, True], ids=["waiting", "requesting"])
def test_close_ends_a_pending_retry_before_the_provider(
    monkeypatch: pytest.MonkeyPatch, silent: bool
) -> None:
    monkeypatch.setattr(identity_preparation, "IDENTITY_STARTUP_WAIT_SECONDS", 0.01)

    async def scenario() -> None:
        h = _Harness()
        h.realm.refuses = not silent
        if silent:
            h.realm.answers.clear()
        await h.preparation.prepare()
        await asyncio.sleep(0)
        async with asyncio.timeout(5):
            await h.preparation.aclose()
            await h.preparation.aclose()
        assert not h.provider._http.is_open
        assert h.preparation._retry_task is not None and h.preparation._retry_task.cancelled()
        assert len(h.realm.requests) == 1
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())

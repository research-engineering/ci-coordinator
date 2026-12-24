from __future__ import annotations

import asyncio
import json
import re
from http.cookies import SimpleCookie

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from http_edge_support import every_http_route_dependency
from starlette.routing import Match
from starlette.types import Receive, Scope, Send

from ci_coordinator.api.http.app import (
    _body_limit_policies,
    _request_admission_policies,
    create_app,
)
from ci_coordinator.api.http.body_limits import BodyLimitPolicy
from ci_coordinator.api.http.errors import repository_access_error_handler
from ci_coordinator.api.http.public_request_limits import PublicRequestLimitPolicy
from ci_coordinator.api.http.request_admission import RequestAdmissionMiddleware
from ci_coordinator.api.http.routers.control_plane_identity import (
    KEYCLOAK_LOGIN_CALLBACK_PATH,
    KEYCLOAK_PUBLIC_REQUEST_LIMITS,
)
from ci_coordinator.api.http.routers.repository_attestations import (
    REPOSITORY_ATTESTATION_CALLBACK_PATH,
    REPOSITORY_ATTESTATION_PUBLIC_REQUEST_LIMITS,
)
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable

_ROUTES = every_http_route_dependency()
_APP = create_app(_ROUTES, request_timeout_seconds=30, include_operator_ui=False)
_PATH_ENDINGS = ("", "\n", "\r", "\n\n", "\x00", " ")
_PUBLIC_LIMITS = KEYCLOAK_PUBLIC_REQUEST_LIMITS + REPOSITORY_ATTESTATION_PUBLIC_REQUEST_LIMITS


@pytest.mark.parametrize("policy", _body_limit_policies(_ROUTES), ids=lambda policy: policy.path)
def test_route_body_bound_covers_every_path_the_router_dispatches(policy: BodyLimitPolicy) -> None:
    (method,) = policy.methods
    client = TestClient(_APP, raise_server_exceptions=False)
    dispatched: dict[str, bool] = {}
    for ending in _PATH_ENDINGS:
        path = _concrete_path(policy.path) + ending
        dispatched[ending] = _is_dispatched(method, path)

        response = client.request(
            method,
            path.replace("\n", "%0A").replace("\r", "%0D").replace("\0", "%00").replace(" ", "%20"),
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(policy.maximum_body_bytes + 1),
            },
            content=b"{}",
        )

        if dispatched[ending]:
            assert (response.status_code, response.json()) == (413, policy.too_large_response)
        else:
            assert response.status_code == 404
    assert dispatched[""] and dispatched["\n"]


@pytest.mark.parametrize("ending", _PATH_ENDINGS, ids=repr)
def test_request_admission_covers_every_path_the_router_dispatches(ending: str) -> None:
    policies = _request_admission_policies(_ROUTES)
    middleware = RequestAdmissionMiddleware(
        _unreachable_downstream,
        timeout_seconds=30,
        policies=policies,
        liveness_paths=frozenset(),
        default_timeout_response={},
    )

    for policy in policies:
        for method in policy.methods:
            path = _concrete_path(policy.path) + ending
            scope: Scope = {"type": "http", "method": method, "path": path}
            selected = policy if _is_dispatched(method, path) else None
            assert middleware._policy_for_scope(scope) is selected


@pytest.mark.parametrize("ending", ["", "%0A"], ids=["canonical", "newline"])
@pytest.mark.parametrize("policy", _PUBLIC_LIMITS, ids=lambda policy: policy.path)
def test_public_request_limit_covers_every_path_the_router_dispatches(
    policy: PublicRequestLimitPolicy,
    ending: str,
) -> None:
    (method,) = policy.methods
    app = create_app(_ROUTES, include_operator_ui=False)
    statuses: list[int] = []

    with TestClient(app, raise_server_exceptions=False) as client:
        # The bucket refills at real time, so allow more requests than its burst.
        while 429 not in statuses and len(statuses) < 3 * policy.burst:
            response = client.request(method, f"{policy.path}{ending}?unexpected=1")
            statuses.append(response.status_code)

    assert (response.status_code, response.json()) == (429, policy.rejection_response)
    assert "retry-after" in response.headers
    assert len(statuses) > policy.burst


@pytest.mark.parametrize("ending", ["", "%0A"], ids=["canonical", "newline"])
@pytest.mark.parametrize(
    ("path", "cookie_name"),
    [
        (KEYCLOAK_LOGIN_CALLBACK_PATH, "__Host-ci_coordinator_oidc_transaction"),
        (REPOSITORY_ATTESTATION_CALLBACK_PATH, "__Host-ci_coordinator_reviewer_transaction"),
    ],
)
def test_callback_cookie_cleanup_covers_every_path_the_router_dispatches(
    path: str,
    cookie_name: str,
    ending: str,
) -> None:
    client = TestClient(_APP, base_url="https://ci.example.test")

    response = client.get(path + ending)

    assert response.status_code in {400, 401}
    cookie = SimpleCookie(response.headers["set-cookie"])[cookie_name]
    assert cookie["max-age"] == "0"
    assert cookie["path"] == "/"


@pytest.mark.parametrize("ending", ["", "\n"], ids=["canonical", "newline"])
def test_repository_access_failure_keeps_the_route_contract_on_every_dispatched_path(
    ending: str,
) -> None:
    policies = _request_admission_policies(_ROUTES)
    respond = repository_access_error_handler(policies)

    async def scenario() -> None:
        for policy in policies:
            for method in policy.methods:
                path = _concrete_path(policy.path) + ending
                request = Request({"type": "http", "method": method, "path": path, "headers": []})
                response = await respond(request, RepositoryAccessUnavailable())
                assert response.status_code == 503
                assert json.loads(bytes(response.body)) == policy.timeout_response

    asyncio.run(scenario())


def _concrete_path(template: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", template)


def _is_dispatched(method: str, path: str) -> bool:
    scope: Scope = {"type": "http", "method": method, "path": path, "headers": []}
    return any(route.matches(scope)[0] is Match.FULL for route in _APP.routes)


async def _unreachable_downstream(_: Scope, __: Receive, ___: Send) -> None:
    raise AssertionError("policy selection must not call downstream")

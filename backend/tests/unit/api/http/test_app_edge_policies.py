from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from http.cookies import SimpleCookie

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from http_edge_support import (
    every_http_route_dependency,
    middleware_settings,
    mounted_operations,
)
from jsonschema import Draft202012Validator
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
from ci_coordinator.api.http.request_admission import (
    RequestAdmissionMiddleware,
    RequestAdmissionPolicy,
)
from ci_coordinator.api.http.routers.control_plane_identity import (
    CONTROL_PLANE_SESSION_PATH,
    KEYCLOAK_LOGIN_CALLBACK_PATH,
    KEYCLOAK_LOGIN_START_PATH,
    KEYCLOAK_PUBLIC_REQUEST_LIMITS,
)
from ci_coordinator.api.http.routers.observability import (
    HEALTH_PATH,
    METRICS_PATH,
    READINESS_PATH,
    VERSIONED_HEALTH_PATH,
    VERSIONED_READINESS_PATH,
)
from ci_coordinator.api.http.routers.repository_attestations import (
    REPOSITORY_ATTESTATION_CALLBACK_PATH,
    REPOSITORY_ATTESTATION_PUBLIC_REQUEST_LIMITS,
)
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable

_ROUTES = every_http_route_dependency()
_APP = create_app(_ROUTES, request_timeout_seconds=30, include_operator_ui=False)
_PATH_ENDINGS = ("", "\n", "\r", "\n\n", "\x00", " ")
_OPERATIONS = mounted_operations(_APP)
_OPENAPI = _APP.openapi()
# JSON text which the decoder refuses for a reason other than its syntax.
_UNDECODABLE_BODIES = (
    b'{"value":' + b"9" * 4_301 + b"}",
    b"[" * 30_000 + b"]" * 30_000,
    b'{"value":"\xc3"}',
)
_PUBLIC_LIMITS = KEYCLOAK_PUBLIC_REQUEST_LIMITS + REPOSITORY_ATTESTATION_PUBLIC_REQUEST_LIMITS
# Operations whose finite bound belongs to another owner, or which do no database or provider work.
_OPERATIONS_WITHOUT_AN_EDGE_CONCURRENCY_BOUND = {
    ("GET", HEALTH_PATH),
    ("GET", VERSIONED_HEALTH_PATH),
    ("GET", METRICS_PATH),
    # The browser identity service bounds session lookups and provider exchanges itself.
    ("GET", CONTROL_PLANE_SESSION_PATH),
    # Rate-limited public browser navigation.
    ("GET", KEYCLOAK_LOGIN_START_PATH),
    ("GET", KEYCLOAK_LOGIN_CALLBACK_PATH),
    ("GET", REPOSITORY_ATTESTATION_CALLBACK_PATH),
}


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


@pytest.mark.parametrize("body", _UNDECODABLE_BODIES, ids=["digits", "nesting", "encoding"])
@pytest.mark.parametrize(
    "operation",
    [operation for operation, route in _OPERATIONS.items() if route.body_field is not None],
    ids=" ".join,
)
def test_undecodable_json_body_is_a_typed_rejection_on_every_route(
    operation: tuple[str, str], body: bytes
) -> None:
    method, path = operation
    client = TestClient(_APP, raise_server_exceptions=False)
    (limit,) = {
        policy.maximum_body_bytes
        for policy in _body_limit_policies(_ROUTES)
        if policy.path == path and method in policy.methods
    }

    response = client.request(
        method,
        _concrete_path(path),
        content=body,
        headers={"Content-Type": "application/json"},
    )

    assert response.headers["cache-control"] == "no-store"
    if len(body) > limit:
        assert response.status_code == 413
    else:
        assert (response.status_code, response.json()) in (
            (422, {"code": "invalid_request"}),
            (400, {"ok": False, "error": "invalid_request"}),
        )
    assert _contract_errors(operation, response.status_code, response.json()) == []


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


def test_every_operation_has_a_concurrency_bound_or_a_named_exception() -> None:
    bounded = {
        (method, policy.path)
        for policy in _request_admission_policies(_ROUTES)
        if policy.concurrency_limit is not None
        for method in policy.methods
    } | {
        (method, policy.path)
        for policy in _body_limit_policies(_ROUTES)
        for method in policy.methods
    }

    assert set(_OPERATIONS) - bounded == _OPERATIONS_WITHOUT_AN_EDGE_CONCURRENCY_BOUND


def test_only_public_readiness_hides_overload_behind_its_timeout_answer() -> None:
    bounded = [
        policy
        for policy in _request_admission_policies(_ROUTES)
        if policy.concurrency_limit is not None
    ]

    assert {
        policy.path for policy in bounded if policy.overload_response == policy.timeout_response
    } == {READINESS_PATH, VERSIONED_READINESS_PATH}
    assert {
        (policy.overload_response["error"], policy.timeout_response["error"])
        for policy in bounded
        if policy.path not in {READINESS_PATH, VERSIONED_READINESS_PATH}
    } == {("overloaded", "unavailable")}


@pytest.mark.parametrize("operation", _OPERATIONS, ids=" ".join)
def test_every_edge_owned_answer_matches_the_published_contract(operation: tuple[str, str]) -> None:
    admission = middleware_settings(_APP, RequestAdmissionMiddleware)
    policy = _policy_for(operation, admission["policies"])
    body_limit = _policy_for(operation, _body_limit_policies(_ROUTES))
    public_limit = _policy_for(operation, _PUBLIC_LIMITS)
    answers: list[tuple[int, Mapping[str, object]]] = []
    if operation[1] not in admission["liveness_paths"]:
        answers.append((503, asyncio.run(_access_failure(operation, admission["policies"]))))
        answers += (
            [
                (503, admission["default_timeout_response"]),
            ]
            if policy is None
            else [(503, policy.timeout_response), (503, policy.overload_response)]
        )
    if body_limit is not None:
        answers += [
            (400, body_limit.invalid_content_length_response),
            (413, body_limit.too_large_response),
            (503, body_limit.overload_response),
            (503, body_limit.timeout_response),
        ]
        rejection = None if body_limit.reject_headers is None else body_limit.reject_headers(())
        if rejection is not None:
            answers.append(rejection)
    if public_limit is not None:
        answers.append((429, public_limit.rejection_response))

    assert [
        (status, error)
        for status, body in answers
        for error in _contract_errors(operation, status, body)
    ] == []


def test_no_operation_publishes_the_error_model_of_the_framework() -> None:
    framework_models = {"HTTPValidationError", "ValidationError"}
    assert framework_models.isdisjoint(_OPENAPI["components"]["schemas"])


def _policy_for[P: (BodyLimitPolicy, PublicRequestLimitPolicy, RequestAdmissionPolicy)](
    operation: tuple[str, str], policies: tuple[P, ...]
) -> P | None:
    method, path = operation
    return next((item for item in policies if item.path == path and method in item.methods), None)


async def _access_failure(
    operation: tuple[str, str], policies: tuple[RequestAdmissionPolicy, ...]
) -> Mapping[str, object]:
    method, path = operation
    request = Request(
        {"type": "http", "method": method, "path": _concrete_path(path), "headers": []}
    )
    response = await repository_access_error_handler(policies)(
        request, RepositoryAccessUnavailable()
    )
    body: Mapping[str, object] = json.loads(bytes(response.body))
    return body


def _contract_errors(operation: tuple[str, str], status: int, body: object) -> list[str]:
    method, path = operation
    published = _OPENAPI["paths"][path][method.lower()]["responses"].get(str(status))
    if published is None:
        return ["the status is not published"]
    schema = published["content"]["application/json"]["schema"]
    contract = Draft202012Validator({**schema, "components": _OPENAPI["components"]})
    return [error.message for error in contract.iter_errors(body)]


def _concrete_path(template: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", template)


def _is_dispatched(method: str, path: str) -> bool:
    scope: Scope = {"type": "http", "method": method, "path": path, "headers": []}
    return any(route.matches(scope)[0] is Match.FULL for route in _APP.routes)


async def _unreachable_downstream(_: Scope, __: Receive, ___: Send) -> None:
    raise AssertionError("policy selection must not call downstream")

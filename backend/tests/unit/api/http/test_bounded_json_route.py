from __future__ import annotations

import json
from collections.abc import Callable
from re import Match

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from http_edge_support import every_http_route_dependency

from ci_coordinator.api.http import strict_json_route
from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.errors import request_validation_error
from ci_coordinator.api.http.routers.config_management import (
    CONFIG_ACTIVATIONS_PATH,
    CONFIG_EPOCHS_PATH,
    CONFIG_ROLLBACKS_PATH,
    CONFIG_VALIDATIONS_PATH,
    MAX_CONFIG_REGISTRATION_BODY_BYTES,
)
from ci_coordinator.api.http.routers.production_cutover import (
    PRODUCTION_ACTIVATE_PATH,
    PRODUCTION_BEGIN_PATH,
    PRODUCTION_STAGE_PATH,
)
from ci_coordinator.api.http.strict_json_route import bounded_json_route
from ci_coordinator.production_admission.limits import MAX_PRODUCTION_STAGE_BYTES

_JSON = {"Content-Type": "application/json"}
_FLOODS: dict[str, Callable[[int], bytes]] = {
    "distinct-unknown-members": lambda size: (
        ("{" + ",".join(f'"{index:06x}":0' for index in range((size - 1) // 11)) + "}")
        .ljust(size)
        .encode()
    ),
    "unterminated-plain-string": lambda size: b'{"' + b"x" * (size - 2),
    "unterminated-escaped-quotes": lambda size: b'{"' + b'\\"' * ((size - 2) // 2),
    "empty-strings": lambda size: b'""' * (size // 2),
}
_PRODUCTION_COMMAND = {
    "schemaVersion": "ci-coordinator.production-cutover-request/v1",
    "installationId": 1,
    "repositoryId": 2,
    "operationId": "operation",
    "authorityId": "production_admission_" + "a" * 32,
    "expectedRevision": 0,
    "reason": "reason",
}
_CONFIG_TARGET = {
    "installationId": 1,
    "repositoryId": 2,
    "targetEpochId": "a" * 64,
    "expectedRevision": 1,
    "operationId": "operation",
}
_LARGEST_COMMANDS: dict[str, dict[str, object]] = {
    CONFIG_VALIDATIONS_PATH: {
        "schemaVersion": "ci-config-epoch-validation/v1",
        "sourceFormat": "json",
        "source": '{"a":[1,2,3]}' * 1_000,
    },
    CONFIG_EPOCHS_PATH: {
        "schemaVersion": "ci-config-epoch-registration/v1",
        "sourceFormat": "json",
        "source": '{"a":[1,2,3]}' * 1_000,
        "operationId": "operation",
    },
    CONFIG_ACTIVATIONS_PATH: {
        **_CONFIG_TARGET,
        "schemaVersion": "ci-config-epoch-activation/v2",
        "proposalManifestId": "proposal:" + "a" * 32,
        "reviewOperationId": "review",
    },
    CONFIG_ROLLBACKS_PATH: {
        **_CONFIG_TARGET,
        "schemaVersion": "ci-config-epoch-rollback/v1",
        "reason": "reason",
    },
    PRODUCTION_STAGE_PATH: {
        **_PRODUCTION_COMMAND,
        "envelope": '{"signed":true}',
        "evidence": '{"bundle":[1,2,3]}' * 1_000,
        "providerPaths": [f".github/workflows/w{index}.yml" for index in range(64)],
    },
    PRODUCTION_BEGIN_PATH: _PRODUCTION_COMMAND,
    PRODUCTION_ACTIVATE_PATH: {**_PRODUCTION_COMMAND, "drainEnvelope": '{"signed":true}'},
}


@pytest.mark.parametrize(
    ("path", "maximum_body_bytes"),
    [
        (CONFIG_VALIDATIONS_PATH, MAX_CONFIG_REGISTRATION_BODY_BYTES),
        (CONFIG_EPOCHS_PATH, MAX_CONFIG_REGISTRATION_BODY_BYTES),
        (PRODUCTION_STAGE_PATH, MAX_PRODUCTION_STAGE_BYTES),
    ],
)
@pytest.mark.parametrize("flood", _FLOODS)
def test_largest_malformed_body_is_rejected_with_constant_validation_work(
    path: str,
    maximum_body_bytes: int,
    flood: str,
) -> None:
    body = _FLOODS[flood](maximum_body_bytes)
    assert maximum_body_bytes - 16 < len(body) <= maximum_body_bytes
    error_counts: list[int] = []
    app = create_app(every_http_route_dependency(), include_operator_ui=False)

    async def record(request: Request, error: Exception) -> JSONResponse:
        assert isinstance(error, RequestValidationError)
        error_counts.append(len(error.errors()))
        return await request_validation_error(request, error)

    app.add_exception_handler(RequestValidationError, record)

    response = TestClient(app).post(path, headers=_JSON, content=body)

    assert (response.status_code, response.json()) == (422, {"code": "invalid_request"})
    assert response.headers["cache-control"] == "no-store"
    assert len(error_counts) == 1
    assert error_counts[0] <= 1


@pytest.mark.parametrize(
    ("separators", "indent"),
    [((",", ":"), None), ((" , ", " : "), 1)],
    ids=["compact", "spaced"],
)
@pytest.mark.parametrize("path", _LARGEST_COMMANDS)
def test_largest_valid_command_reaches_authentication(
    path: str,
    separators: tuple[str, str],
    indent: int | None,
) -> None:
    app = create_app(every_http_route_dependency(), include_operator_ui=False)
    body = json.dumps(_LARGEST_COMMANDS[path], separators=separators, indent=indent)

    response = TestClient(app).post(path, headers=_JSON, content=body)

    assert (response.status_code, response.json()["error"]) == (401, "unauthenticated")


def test_element_bound_is_exact_and_precedes_native_parsing() -> None:
    client = TestClient(_probe_app(maximum_elements=9))

    assert client.post("/probe", json=[0, 0, 0, 0]).json() == 4
    assert client.post("/probe", json=[0, 0, 0, 0, 0]).status_code == 422
    assert client.post("/probe", headers=_JSON, content=b" \t\r\n[ 0 ] \n").json() == 1
    assert client.post("/probe", json=['\\",[{' * 1_000]).json() == 1


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-32-be"])
def test_element_bound_reads_the_text_that_the_native_parser_reads(encoding: str) -> None:
    client = TestClient(_probe_app(maximum_elements=9))
    # The UTF-16 bytes of U+5C41 end in a backslash, right before the closing quote.
    lookalike = '"\N{CJK UNIFIED IDEOGRAPH-5C41}"'

    admitted = client.post("/probe", headers=_JSON, content=f"[{lookalike},0]".encode(encoding))
    rejected = client.post(
        "/probe",
        headers=_JSON,
        content=f"[{lookalike}{',0' * 9}]".encode(encoding),
    )

    assert admitted.json() == 2
    assert rejected.status_code == 422


@pytest.mark.parametrize("body", [b'["' + b"x" * 100, b'["' + b'\\"' * 100, b'["\\'])
def test_unclosed_string_stops_the_scan(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    expression = strict_json_route._JSON_ELEMENT
    positions: list[int] = []

    class RecordingExpression:
        def match(self, text: str, position: int) -> Match[str] | None:
            positions.append(position)
            return expression.match(text, position)

    monkeypatch.setattr(strict_json_route, "_JSON_ELEMENT", RecordingExpression())

    response = TestClient(_probe_app(maximum_elements=64)).post(
        "/probe", headers=_JSON, content=body
    )

    assert response.status_code == 422
    assert positions == [0, 1]


def test_route_without_a_declared_body_does_not_read_one() -> None:
    client = TestClient(_probe_app(maximum_elements=1))

    response = client.request("GET", "/probe", headers=_JSON, content=b"[" * 100)

    assert (response.status_code, response.json()) == (200, "read")


def _probe_app(*, maximum_elements: int) -> FastAPI:
    router = APIRouter(route_class=bounded_json_route(maximum_elements=maximum_elements))

    @router.post("/probe")
    async def count(body: list[object]) -> int:
        return len(body)

    @router.get("/probe")
    async def read() -> str:
        return "read"

    app = FastAPI()
    app.include_router(router)
    return app

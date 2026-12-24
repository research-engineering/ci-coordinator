"""Exact caller authority of every mounted operation, through the real request guards."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal, NoReturn, cast

import pytest
from control_plane_http_support import NOW, human_principal
from fastapi.testclient import TestClient
from http_edge_support import every_http_route_dependency, mounted_operations

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.control_plane_authentication import (
    BreakGlassBearerAuthenticator,
    ControlPlaneRequestAuthenticator,
    ControlPlaneRoleAuthorizer,
)
from ci_coordinator.api.http.control_plane_security import ControlPlaneMutationGuard
from ci_coordinator.control_plane_identity import (
    CONTROL_PLANE_ROLES,
    BrowserIdentityUseCase,
    ControlPlaneRole,
    KeycloakHumanPrincipal,
    KeycloakWorkloadPrincipal,
    MachineIdentityUseCase,
)
from ci_coordinator.kernel import FixedClock

type _Caller = Literal["human", "workload"]
type _Roles = frozenset[ControlPlaneRole]

_ORIGIN = "https://ci.example.test"
_CSRF = "c" * 43
_SESSION_COOKIE = "__Host-ci_coordinator_session"
_REVIEWER_COOKIE = "__Host-ci_coordinator_reviewer_transaction"
_BREAK_GLASS = "break-glass-credential-0000000000000000000000000"
_READ: _Roles = frozenset({"read"})
_AUDIT: _Roles = frozenset({"audit"})
_CONFIGURE: _Roles = frozenset({"configure"})
_ACTIVATE: _Roles = frozenset({"activate"})
_OVERRIDE: _Roles = frozenset({"override"})
_DIGEST = "a" * 64
_AUTHORITY = "production_admission_" + "b" * 32
_REPOSITORY = "/api/v1/workbench/repositories/{installation_id}/{repository_id}"
_CONFIG = "/api/v1/config/repositories/{installation_id}/{repository_id}"
_PRODUCTION = "/api/v1/production/scopes/{installation_id}/{repository_id}"
_ECONOMICS = "/api/v2/economics/repositories/{installation_id}/{repository_id}"
_ATTEMPT = "/attempts/{workflow_run_id}/{run_attempt}"
_RETENTION_PREVIEW = "/api/v2/economics/history/retention/preview"
_WINDOW = "since=2026-09-01T00:00:00.000Z&until=2026-09-02T00:00:00.000Z"
_HEAD = "headSha=" + "a" * 40
_PATH_VALUES = {
    "installation_id": 1,
    "repository_id": 2,
    "workflow_run_id": 3,
    "run_attempt": 1,
    "epoch_id": _DIGEST,
    "report_id": _DIGEST,
    "source_id": _DIGEST,
    "authority_id": _AUTHORITY,
    "kind": "records",
}
_SCOPE = {"installationId": 1, "repositoryId": 2}
_COMMAND = {**_SCOPE, "operationId": "operation"}
_OVERRIDE_COMMAND = {**_COMMAND, "schemaVersion": "operator-override/v1", "reason": "reason"}
_PRODUCTION_COMMAND = {
    **_COMMAND,
    "schemaVersion": "ci-coordinator.production-cutover-request/v1",
    "authorityId": _AUTHORITY,
    "expectedRevision": 0,
    "reason": "reason",
}
_RETENTION = {
    **_SCOPE,
    "generation": 1,
    "configurationRevision": 1,
    "dataRevision": 1,
    "defaultRevision": 1,
    "importedThrough": "2026-09-01T00:00:00Z",
    "action": "erase_details",
    "keys": [{"workflowRunId": 1, "runAttempt": 1}],
}


@dataclass(frozen=True, slots=True)
class _Operation:
    method: str
    path: str
    roles: _Roles
    query: str = ""
    body: Mapping[str, object] | None = None
    human_only: bool = False
    emergency: bool = False

    def __str__(self) -> str:
        kind = "" if self.body is None else str(self.body.get("kind", ""))
        return f"{self.method} {self.path} {kind}".rstrip()


_CONTROL_PLANE_OPERATIONS = (
    # Inventory, workbench, discovery, and provider or production status.
    _Operation("GET", "/api/v1/workbench/installations", _READ),
    _Operation("GET", "/api/v1/workbench/installations/{installation_id}/repositories", _READ),
    _Operation("GET", _REPOSITORY, _READ),
    _Operation("GET", f"{_REPOSITORY}/governance-baselines", _READ),
    _Operation("GET", f"{_REPOSITORY}/governance-comparison", _READ),
    _Operation("GET", f"{_REPOSITORY}/governance-observation", _READ),
    _Operation("GET", f"{_REPOSITORY}/workflow-discovery", _READ),
    _Operation("GET", _PRODUCTION, _READ),
    _Operation("GET", f"{_PRODUCTION}/evidence/{{authority_id}}", _READ),
    # Evidence and statistics.
    _Operation("GET", "/api/v1/activity/security", _AUDIT, _WINDOW),
    _Operation("GET", "/api/v1/activity/security/export", _AUDIT, _WINDOW),
    _Operation(
        "GET", "/api/v1/activity/repositories/{installation_id}/{repository_id}", _AUDIT, _WINDOW
    ),
    _Operation(
        "GET",
        "/api/v1/activity/repositories/{installation_id}/{repository_id}/export",
        _AUDIT,
        _WINDOW,
    ),
    _Operation(
        "GET", "/api/v1/economics/repositories/{installation_id}/{repository_id}/attempts", _AUDIT
    ),
    _Operation(
        "GET",
        f"/api/v1/economics/repositories/{{installation_id}}/{{repository_id}}{_ATTEMPT}/jobs",
        _AUDIT,
        _HEAD,
    ),
    _Operation("GET", f"{_ECONOMICS}{_ATTEMPT}/measurements", _AUDIT, _HEAD),
    _Operation("GET", f"{_ECONOMICS}/budget-policies", _AUDIT),
    _Operation("GET", f"{_ECONOMICS}/budget-signals", _AUDIT),
    _Operation("GET", f"{_ECONOMICS}/history", _AUDIT),
    _Operation(
        "GET",
        f"{_ECONOMICS}/history/analytics",
        _AUDIT,
        "generation=1&createdFrom=2026-08-01T00:00:00Z&createdUntil=2026-08-10T00:00:00Z",
    ),
    _Operation("GET", f"{_ECONOMICS}/history/analytics/settings", _AUDIT, "generation=1"),
    _Operation("GET", f"{_ECONOMICS}/history/archive/{{kind}}", _AUDIT, "generation=1"),
    _Operation("GET", f"{_ECONOMICS}/history{_ATTEMPT}/detail", _AUDIT, "generation=1"),
    _Operation("GET", f"{_ECONOMICS}/observation", _AUDIT),
    _Operation("GET", f"{_ECONOMICS}/observation/gaps", _AUDIT),
    _Operation("GET", f"{_ECONOMICS}/observation/workflows", _AUDIT),
    _Operation(
        "GET",
        f"{_ECONOMICS}/report-comparisons",
        _AUDIT,
        f"baselineReportId={_DIGEST}&treatmentReportId={_DIGEST}",
    ),
    _Operation("GET", f"{_ECONOMICS}/reports/{{report_id}}", _AUDIT),
    _Operation(
        "GET",
        f"{_ECONOMICS}/reports/{{report_id}}/budget",
        _AUDIT,
        "counter=elapsed&maximumUs=1",
    ),
    _Operation("GET", f"{_ECONOMICS}/sources", _AUDIT),
    _Operation("GET", f"{_ECONOMICS}/sources/{{source_id}}/reports", _AUDIT),
    _Operation(
        "POST",
        "/api/v2/economics/source-discovery",
        _AUDIT,
        body={
            **_SCOPE,
            "createdFrom": "2026-09-01T00:00:00Z",
            "createdThrough": "2026-09-02T00:00:00Z",
            "pageNumber": 1,
        },
    ),
    # Configuration, including expected governance state and reviewer attestation.
    _Operation("GET", f"{_CONFIG}/status", _CONFIGURE),
    _Operation("GET", f"{_CONFIG}/epochs/{{epoch_id}}/source", _CONFIGURE),
    _Operation(
        "POST",
        "/api/v1/config/validations",
        _CONFIGURE,
        body={
            "schemaVersion": "ci-config-epoch-validation/v1",
            "sourceFormat": "json",
            "source": "{}",
        },
    ),
    _Operation(
        "POST",
        "/api/v1/config/epochs",
        _CONFIGURE,
        body={
            "schemaVersion": "ci-config-epoch-registration/v1",
            "sourceFormat": "json",
            "source": "{}",
            "operationId": "operation",
        },
    ),
    _Operation(
        "POST",
        f"{_REPOSITORY}/governance-baselines",
        _CONFIGURE,
        body={
            "operationId": "operation",
            "expectedStateDigest": _DIGEST,
            "expectedActive": None,
            "reason": "reason",
        },
    ),
    _Operation(
        "POST",
        "/api/v1/repository-attestations/github/start",
        _CONFIGURE,
        body={
            **_COMMAND,
            "schemaVersion": "ci-repository-attestation-start/v2",
            "expectedManifestId": "proposal:" + "d" * 32,
            "expectedActive": None,
        },
        human_only=True,
    ),
    _Operation(
        "GET",
        "/api/v1/repository-attestations/github/callback",
        _CONFIGURE,
        "code=code&state=" + "s" * 43,
        human_only=True,
    ),
    _Operation(
        "POST",
        "/api/v2/economics/sources",
        _CONFIGURE,
        body={**_SCOPE, "workflowRunId": 1, "runAttempt": 1},
    ),
    _Operation(
        "POST",
        "/api/v2/economics/budget-policies",
        _CONFIGURE,
        body={
            **_COMMAND,
            "policyKey": "policy",
            "expectedRevision": 0,
            "configuration": {
                "enabled": True,
                "selector": {
                    "sampleKey": "sample",
                    "producerDigest": _DIGEST,
                    "method": "waited_children/v1",
                    "runnerClassDigest": None,
                },
                "counter": "elapsed",
                "maximumUs": 1,
            },
        },
    ),
    _Operation(
        "POST",
        "/api/v2/economics/observation",
        _CONFIGURE,
        body={
            **_COMMAND,
            "expectedRevision": 0,
            "configuration": {
                "enabled": True,
                "selector": {"kind": "all", "workflowIds": None},
                "backfillDays": 0,
            },
        },
    ),
    _Operation(
        "POST",
        "/api/v2/economics/history",
        _CONFIGURE,
        body={
            **_COMMAND,
            "expectedRevision": 0,
            "configuration": {
                "enabled": True,
                "workflowIds": None,
                "detailRetention": None,
                "quota": {"attempts": 10, "jobs": 10, "gaps": 10, "canonicalBytes": 1000},
            },
            "initialCreatedFrom": "2026-08-01T00:00:00Z",
            "rescan": False,
        },
    ),
    _Operation(
        "POST",
        "/api/v2/economics/history/gaps/retry",
        _CONFIGURE,
        body={**_COMMAND, "generation": 1, "expectedRevision": 1, "gapIds": [_DIGEST]},
    ),
    _Operation("POST", _RETENTION_PREVIEW, _CONFIGURE, body=_RETENTION),
    _Operation(
        "POST",
        "/api/v2/economics/history/retention/apply",
        _CONFIGURE,
        body={"selection": _RETENTION, "reviewedDigest": _DIGEST, "operationId": "operation"},
    ),
    _Operation(
        "PUT",
        f"{_ECONOMICS}/history/analytics/settings",
        _CONFIGURE,
        body={**_COMMAND, "generation": 1, "expectedRevision": 0, "entries": []},
    ),
    _Operation(
        "POST",
        "/api/v1/production/stages",
        _CONFIGURE,
        body={
            **_PRODUCTION_COMMAND,
            "envelope": "envelope",
            "evidence": "evidence",
            "providerPaths": [".github/workflows/ci.yml"],
        },
    ),
    # Activation and rollback.
    _Operation(
        "POST",
        "/api/v1/config/activations",
        _ACTIVATE,
        body={
            **_COMMAND,
            "schemaVersion": "ci-config-epoch-activation/v2",
            "targetEpochId": _DIGEST,
            "proposalManifestId": "proposal:" + "d" * 32,
            "expectedRevision": 1,
            "reviewOperationId": "review",
        },
    ),
    _Operation(
        "POST",
        "/api/v1/config/rollbacks",
        _ACTIVATE,
        body={
            **_COMMAND,
            "schemaVersion": "ci-config-epoch-rollback/v1",
            "targetEpochId": _DIGEST,
            "expectedRevision": 1,
            "reason": "reason",
        },
    ),
    _Operation(
        "POST",
        "/api/v1/production/activations",
        _ACTIVATE,
        body={**_PRODUCTION_COMMAND, "drainEnvelope": "envelope"},
    ),
    # Validation-increasing overrides, and the one command that may decrease validation.
    _Operation("POST", "/api/v1/production/cutovers", _OVERRIDE, body=_PRODUCTION_COMMAND),
    _Operation(
        "POST",
        "/api/v1/overrides/full-ci",
        _OVERRIDE,
        body={
            **_OVERRIDE_COMMAND,
            "kind": "force_full_ci",
            "subjectId": "subject",
            "expiresAt": "2026-09-02T13:00:00Z",
        },
        emergency=True,
    ),
    _Operation(
        "POST",
        "/api/v1/overrides/full-ci",
        _OVERRIDE,
        body={**_OVERRIDE_COMMAND, "kind": "disable_omission"},
        emergency=True,
    ),
    _Operation(
        "POST",
        "/api/v1/overrides/full-ci",
        _ACTIVATE | _OVERRIDE,
        body={
            **_OVERRIDE_COMMAND,
            "kind": "enable_omission",
            "overrideId": "override_" + "e" * 32,
        },
        # Only its audited use case may refuse this command to the emergency credential.
        emergency=True,
    ),
    # Ending the caller's own browser session needs identity and request binding, not a role.
    _Operation("POST", "/api/v1/auth/keycloak/logout", frozenset(), body={}, human_only=True),
)
_OPERATIONS_WITHOUT_CONTROL_PLANE_AUTHORITY = {
    ("GET", "/healthz"),
    ("GET", "/api/v1/health"),
    ("GET", "/readyz"),
    ("GET", "/api/v1/ready"),
    # Dedicated metrics bearer.
    ("GET", "/metrics"),
    # Signed GitHub delivery.
    ("POST", "/webhooks/github"),
    # GitHub Actions OIDC.
    ("POST", "/api/v1/dynamic-ci/plan"),
    ("POST", "/api/v2/economics/reports"),
    # Browser identity protocol and session projection.
    ("GET", "/api/v1/auth/keycloak/start"),
    ("GET", "/api/v1/auth/keycloak/callback"),
    ("POST", "/api/v1/auth/keycloak/backchannel-logout"),
    ("GET", "/api/v1/auth/session"),
}
_REQUEST_BOUND_OPERATIONS = tuple(
    operation
    for operation in _CONTROL_PLANE_OPERATIONS
    # A retention preview computes a digest and changes nothing.
    if operation.method != "GET" and operation.path != _RETENTION_PREVIEW
)


@dataclass(slots=True)
class _Capability:
    """Stands for every capability behind the routes and records each attempted use."""

    uses: list[str] = field(default_factory=list)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def use(*_: object, **__: object) -> NoReturn:
            self.uses.append(name)
            raise _CapabilityReached(name)

        return use

    def __call__(self, *_: object, **__: object) -> NoReturn:
        self.uses.append("__call__")
        raise _CapabilityReached("__call__")


class _CapabilityReached(Exception):
    pass


class _HumanIdentity:
    """Browser identity whose session handle names the roles of its principal."""

    def __init__(self, capability: _Capability) -> None:
        self.logout = capability.logout

    async def authenticate(self, session_handle: str) -> KeycloakHumanPrincipal:
        return human_principal(roles=_named_roles(session_handle))

    def csrf_matches(self, _: KeycloakHumanPrincipal, candidate: str | None) -> bool:
        return candidate == _CSRF


class _WorkloadIdentity:
    """Machine identity whose bearer names the roles of its principal."""

    async def authenticate(self, token: str) -> KeycloakWorkloadPrincipal:
        return KeycloakWorkloadPrincipal(
            issuer="https://auth.example/realms/coordinator",
            authorized_party="workload",
            subject="workload",
            roles=_named_roles(token),
            issued_at=NOW - timedelta(minutes=1),
            expires_at=NOW + timedelta(minutes=4),
            authority_profile_digest="a" * 64,
        )


_CAPABILITY = _Capability()
_HUMAN = cast(BrowserIdentityUseCase, _HumanIdentity(_CAPABILITY))
_APP = create_app(
    every_http_route_dependency(
        {
            "authenticator": ControlPlaneRequestAuthenticator(
                session_cookie_name=_SESSION_COOKIE,
                human=_HUMAN,
                machine=cast(MachineIdentityUseCase, _WorkloadIdentity()),
                break_glass=BreakGlassBearerAuthenticator(
                    actor_id="break-glass:v1:operations", bearer_token=_BREAK_GLASS
                ),
            ),
            "role_admission": ControlPlaneRoleAuthorizer(FixedClock(NOW)),
            "mutation_admission": ControlPlaneMutationGuard(human=_HUMAN, public_origin=_ORIGIN),
            "identity": _HUMAN,
            "clock": FixedClock(NOW),
        },
        capability=_CAPABILITY,
    ),
    request_timeout_seconds=30,
    include_operator_ui=False,
)
_CLIENT = TestClient(_APP, base_url=_ORIGIN, raise_server_exceptions=False, follow_redirects=False)


def test_every_mounted_operation_declares_its_caller_authority() -> None:
    declared = {(operation.method, operation.path) for operation in _CONTROL_PLANE_OPERATIONS}

    assert declared.isdisjoint(_OPERATIONS_WITHOUT_CONTROL_PLANE_AUTHORITY)
    assert declared | _OPERATIONS_WITHOUT_CONTROL_PLANE_AUTHORITY == set(mounted_operations(_APP))


@pytest.mark.parametrize("caller", ["human", "workload"])
@pytest.mark.parametrize("operation", _CONTROL_PLANE_OPERATIONS, ids=str)
def test_only_the_declared_roles_reach_an_operation(operation: _Operation, caller: _Caller) -> None:
    exact = operation.roles
    single_roles: list[_Roles] = [frozenset({role}) for role in sorted(CONTROL_PLANE_ROLES)]

    for roles in (*single_roles, exact):
        admitted = exact <= roles and not (operation.human_only and caller == "workload")

        status, reached = _send(operation, _credentials(caller, roles))

        assert reached is admitted, sorted(roles)
        if not admitted:
            assert status in ({403} if not exact <= roles else {400, 401, 403}), sorted(roles)


@pytest.mark.parametrize("operation", _REQUEST_BOUND_OPERATIONS, ids=str)
def test_browser_mutation_requires_its_exact_origin_and_csrf_token(operation: _Operation) -> None:
    admitted = _credentials("human", operation.roles)
    without_origin = {name: value for name, value in admitted.items() if name != "Origin"}
    without_token = {name: value for name, value in admitted.items() if name != "X-CSRF-Token"}

    for headers in (
        without_token,
        {**admitted, "X-CSRF-Token": "d" * 43},
        without_origin,
        {**admitted, "Origin": "https://ci.example.test.invalid"},
        {**admitted, "Origin": "null"},
    ):
        assert _send(operation, headers) == (403, False)
    assert _send(operation, admitted) == (500, True)


@pytest.mark.parametrize("operation", _REQUEST_BOUND_OPERATIONS, ids=str)
def test_workload_mutation_rejects_a_browser_origin(operation: _Operation) -> None:
    headers = {**_credentials("workload", operation.roles), "Origin": _ORIGIN}

    _, reached = _send(operation, headers)

    assert not reached


@pytest.mark.parametrize("operation", _CONTROL_PLANE_OPERATIONS, ids=str)
def test_break_glass_reaches_only_the_override_use_case(operation: _Operation) -> None:
    _, reached = _send(operation, {"Authorization": f"Bearer {_BREAK_GLASS}"})

    assert reached is operation.emergency


def _credentials(caller: _Caller, roles: _Roles) -> dict[str, str]:
    names = ".".join(sorted(roles))
    if caller == "workload":
        return {"Authorization": f"Bearer workload-identity-access-token-000.{names}"}
    return {
        "Cookie": f"{_SESSION_COOKIE}=session.{names}; {_REVIEWER_COOKIE}=transaction",
        "Origin": _ORIGIN,
        "X-CSRF-Token": _CSRF,
    }


def _named_roles(credential: str) -> _Roles:
    return frozenset(role for role in CONTROL_PLANE_ROLES if role in credential.split("."))


def _send(operation: _Operation, headers: Mapping[str, str]) -> tuple[int, bool]:
    """Return the status and whether the request reached a capability behind its guards."""
    _CAPABILITY.uses.clear()
    response = _CLIENT.request(
        operation.method,
        operation.path.format_map(_PATH_VALUES),
        params=operation.query,
        headers=headers,
        json=operation.body,
    )
    return response.status_code, bool(_CAPABILITY.uses)

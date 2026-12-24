from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

from ci_coordinator.api.http.control_plane_authentication import (
    BreakGlassBearerAuthenticator,
    ControlPlaneAdmissionDependencies,
    ControlPlaneRequestAuthenticator,
    control_plane_admission,
    cookie_values,
)
from ci_coordinator.api.http.control_plane_security import (
    ControlPlaneMutationGuard,
    mutation_request_is_admitted,
)
from ci_coordinator.api.http.dependencies import (
    AuthenticationDependencyUnavailable,
    InvalidCredential,
)
from ci_coordinator.control_plane_identity import (
    BreakGlassPrincipal,
    BrowserIdentityUseCase,
    IdentityRejected,
    IdentityUnavailable,
    KeycloakHumanPrincipal,
    KeycloakWorkloadPrincipal,
    MachineIdentityUseCase,
)

_ISSUER = "https://auth.example.test/realms/coordinator"
_PROFILE = "a" * 64
_NOW = datetime(2026, 9, 2, 12, tzinfo=UTC)
_SESSION = "A" * 43
_COOKIE = "__Host-ci_coordinator_session"


def test_admission_factory_preserves_metadata_only_router_construction() -> None:
    admit = control_plane_admission(
        cast(ControlPlaneAdmissionDependencies, object()),
        error=lambda status, code: JSONResponse({"code": code}, status_code=status),
    )

    assert callable(admit)


@dataclass(slots=True)
class _HumanAuthenticator:
    result: KeycloakHumanPrincipal | IdentityRejected | IdentityUnavailable

    async def authenticate(
        self,
        _session_handle: str | None,
    ) -> KeycloakHumanPrincipal | IdentityRejected | IdentityUnavailable:
        return self.result

    def csrf_matches(self, principal: KeycloakHumanPrincipal, candidate: str | None) -> bool:
        return principal.session_handle == _SESSION and candidate == "csrf"


@dataclass(slots=True)
class _MachineAuthenticator:
    result: KeycloakWorkloadPrincipal | IdentityRejected | IdentityUnavailable
    calls: list[str | None] = field(default_factory=list)

    async def authenticate(
        self,
        token: str | None,
    ) -> KeycloakWorkloadPrincipal | IdentityRejected | IdentityUnavailable:
        self.calls.append(token)
        return self.result


def test_authenticator_preserves_disjoint_credential_planes() -> None:
    human = _HumanAuthenticator(_human())
    machine = _MachineAuthenticator(_workload())
    authenticator = _authenticator(human=human, machine=machine)

    session_result = asyncio.run(
        authenticator.authenticate(_request((b"cookie", f"{_COOKIE}={_SESSION}".encode())))
    )
    machine_result = asyncio.run(
        authenticator.authenticate(_request((b"authorization", b"Bearer " + b"m" * 32)))
    )
    break_glass_result = asyncio.run(
        authenticator.authenticate(_request((b"authorization", b"Bearer " + b"b" * 32)))
    )

    assert isinstance(session_result, KeycloakHumanPrincipal)
    assert isinstance(machine_result, KeycloakWorkloadPrincipal)
    assert break_glass_result == BreakGlassPrincipal("dev1")
    assert machine.calls == ["m" * 32]


@pytest.mark.parametrize(
    "headers",
    [
        (
            (b"authorization", b"Bearer " + b"b" * 32),
            (b"cookie", f"{_COOKIE}={_SESSION}".encode()),
        ),
        ((b"cookie", f"{_COOKIE}={_SESSION}; {_COOKIE}={_SESSION}".encode()),),
        (
            (b"authorization", b"Bearer token-a"),
            (b"authorization", b"Bearer token-b"),
        ),
        ((b"authorization", b"Basic credentials"),),
        ((b"authorization", b"Bearer \xff"),),
        (),
    ],
    ids=("dual", "duplicate-session", "duplicate-bearer", "wrong-scheme", "non-ascii", "absent"),
)
def test_authenticator_rejects_ambiguous_or_malformed_credentials(
    headers: tuple[tuple[bytes, bytes], ...],
) -> None:
    result = asyncio.run(
        _authenticator(
            human=_HumanAuthenticator(_human()),
            machine=_MachineAuthenticator(_workload()),
        ).authenticate(_request(*headers))
    )

    assert isinstance(result, InvalidCredential)


@pytest.mark.parametrize(
    "name",
    [
        _COOKIE,
        "__Host-ci_coordinator_oidc_transaction",
        "__Host-ci_coordinator_reviewer_transaction",
    ],
)
@pytest.mark.parametrize(
    "prefix",
    [b"\x85", b"\xa0", b" \xa0", b"\xa0 ", b"\x1c", b"\x1f", b"\x0b", b"\x0c"],
    ids=lambda prefix: prefix.hex(),
)
def test_cookie_name_with_a_foreign_leading_byte_is_not_the_exact_name(
    name: str,
    prefix: bytes,
) -> None:
    exact = name.encode("ascii")

    assert cookie_values(_request((b"cookie", prefix + exact + b"=foreign")), name) == ()
    assert cookie_values(
        _request((b"cookie", exact + b"=issued; " + prefix + exact + b"=foreign")),
        name,
    ) == ("issued",)


@pytest.mark.parametrize("separator", [b"; ", b";", b";\t", b" ; "], ids=lambda value: value.hex())
def test_cookie_members_keep_optional_space_and_tab_separation(separator: bytes) -> None:
    exact = _COOKIE.encode("ascii")

    assert cookie_values(
        _request((b"cookie", b"a=b" + separator + exact + b"=one")),
        _COOKIE,
    ) == ("one",)
    assert cookie_values(
        _request((b"cookie", exact + b"=one" + separator + exact + b"=two")),
        _COOKIE,
    ) == ("one", "two")


def test_authenticator_keeps_the_exact_session_beside_a_foreign_cookie_name() -> None:
    session = f"{_COOKIE}={_SESSION}".encode()
    foreign = b"\xa0" + _COOKIE.encode() + b"=" + b"B" * 43
    authenticator = _authenticator(
        human=_HumanAuthenticator(_human()),
        machine=_MachineAuthenticator(_workload()),
    )

    issued = asyncio.run(
        authenticator.authenticate(_request((b"cookie", session + b"; " + foreign)))
    )
    anonymous = asyncio.run(authenticator.authenticate(_request((b"cookie", foreign))))

    assert isinstance(issued, KeycloakHumanPrincipal)
    assert isinstance(anonymous, InvalidCredential)


@pytest.mark.parametrize("plane", ["human", "machine"])
def test_authenticator_preserves_dependency_unavailability(plane: str) -> None:
    human_result = IdentityUnavailable("session_store_unavailable")
    machine_result = IdentityUnavailable("machine_verifier_unavailable")
    request = (
        _request((b"cookie", f"{_COOKIE}={_SESSION}".encode()))
        if plane == "human"
        else _request((b"authorization", b"Bearer " + b"m" * 32))
    )

    result = asyncio.run(
        _authenticator(
            human=_HumanAuthenticator(human_result),
            machine=_MachineAuthenticator(machine_result),
        ).authenticate(request)
    )

    assert isinstance(result, AuthenticationDependencyUnavailable)


@pytest.mark.parametrize("plane", ["human", "machine"])
def test_authenticator_projects_capacity_rejection_as_retryable_unavailability(plane: str) -> None:
    request = (
        _request((b"cookie", f"{_COOKIE}={_SESSION}".encode()))
        if plane == "human"
        else _request((b"authorization", b"Bearer " + b"m" * 32))
    )

    result = asyncio.run(
        _authenticator(
            human=_HumanAuthenticator(IdentityRejected("overloaded")),
            machine=_MachineAuthenticator(IdentityRejected("overloaded")),
        ).authenticate(request)
    )

    assert isinstance(result, AuthenticationDependencyUnavailable)


def test_break_glass_language_is_disjoint_from_compact_jwt_serialization() -> None:
    with pytest.raises(ValueError, match="break-glass bearer"):
        BreakGlassBearerAuthenticator(
            actor_id="break-glass:v1:dev1",
            bearer_token=f"{'a' * 32}.{'b' * 32}.{'c' * 32}",
        )


def test_mutation_integrity_is_credential_plane_specific() -> None:
    human = _HumanAuthenticator(_human())
    human_request = _request(
        (b"content-type", b"application/json"),
        (b"origin", b"https://ci.example.test"),
        (b"x-csrf-token", b"csrf"),
    )
    machine_request = _request(
        (b"content-type", b"application/json"),
        (b"authorization", b"Bearer " + b"m" * 32),
    )

    assert mutation_request_is_admitted(
        human_request,
        principal=_human(),
        human=cast(BrowserIdentityUseCase, human),
        public_origin="https://ci.example.test",
    )
    assert mutation_request_is_admitted(
        machine_request,
        principal=_workload(),
        human=cast(BrowserIdentityUseCase, human),
        public_origin="https://ci.example.test",
    )
    assert not mutation_request_is_admitted(
        _request(
            (b"content-type", b"application/json"),
            (b"origin", b"https://ci.example.test"),
        ),
        principal=_workload(),
        human=cast(BrowserIdentityUseCase, human),
        public_origin="https://ci.example.test",
    )


@pytest.mark.parametrize(
    ("origins", "admitted"),
    [
        ((b"https://ci.example.test",), True),
        ((), False),
        ((b"https://other.example.test",), False),
        ((b"http://ci.example.test",), False),
        ((b"https://ci.example.test:8443",), False),
        ((b"https://ci.example.test/",), False),
        ((b"null",), False),
        ((b"https://ci.example.test", b"https://ci.example.test"), False),
    ],
    ids=("exact", "missing", "host", "scheme", "port", "path", "opaque", "duplicate"),
)
def test_browser_mutation_requires_the_one_exact_origin(
    origins: tuple[bytes, ...], admitted: bool
) -> None:
    guard = ControlPlaneMutationGuard(
        human=cast(BrowserIdentityUseCase, _HumanAuthenticator(_human())),
        public_origin="https://ci.example.test",
    )
    request = _request(
        (b"content-type", b"application/json"),
        (b"x-csrf-token", b"csrf"),
        *((b"origin", origin) for origin in origins),
    )

    assert guard.admits(request, _human()) is admitted


def _authenticator(
    *,
    human: _HumanAuthenticator,
    machine: _MachineAuthenticator,
) -> ControlPlaneRequestAuthenticator:
    return ControlPlaneRequestAuthenticator(
        session_cookie_name=_COOKIE,
        human=cast(BrowserIdentityUseCase, human),
        machine=cast(MachineIdentityUseCase, machine),
        break_glass=BreakGlassBearerAuthenticator(
            actor_id="break-glass:v1:dev1",
            bearer_token="b" * 32,
        ),
    )


def _human() -> KeycloakHumanPrincipal:
    return KeycloakHumanPrincipal(
        issuer=_ISSUER,
        subject="human-subject",
        keycloak_session_id="session-id",
        roles=frozenset({"read", "configure"}),
        session_handle=_SESSION,
        expires_at=_NOW + timedelta(minutes=5),
        authority_profile_digest=_PROFILE,
    )


def _workload() -> KeycloakWorkloadPrincipal:
    return KeycloakWorkloadPrincipal(
        issuer=_ISSUER,
        authorized_party="review-bot",
        subject="service-account-review-bot",
        roles=frozenset({"read"}),
        issued_at=_NOW,
        expires_at=_NOW + timedelta(minutes=1),
        authority_profile_digest=_PROFILE,
    )


def _request(*headers: tuple[bytes, bytes]) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": headers,
            "client": None,
            "server": ("testserver", 443),
        }
    )

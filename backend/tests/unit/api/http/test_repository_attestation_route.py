from __future__ import annotations

from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import cast
from urllib.parse import parse_qs, urlsplit

import pytest
from control_plane_http_support import (
    StaticControlPlaneAuthenticator,
    StaticMutationAdmission,
    StaticRoleAdmission,
    human_principal,
)
from fastapi.testclient import TestClient
from repository_activation_support import review_record

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.dependencies import (
    AuthenticationDependencyUnavailable,
    HttpRouteDependencies,
    InvalidCredential,
    RepositoryAttestationRouteDependencies,
)
from ci_coordinator.api.http.routers.repository_attestations import (
    REPOSITORY_ATTESTATION_CALLBACK_PATH,
    REPOSITORY_ATTESTATION_START_PATH,
)
from ci_coordinator.app.proposal_review import ProposalReviewOutcome, ProposalReviewState
from ci_coordinator.app.repository_attestation import (
    RepositoryAttestationCallbackOutcome,
    RepositoryAttestationStartOutcome,
    RepositoryAttestationUseCase,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.control_plane_identity import KeycloakHumanPrincipal
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable
from ci_coordinator.proposal_review import ProposalReviewCommand

_PUBLIC_ORIGIN = "https://ci.example.test"
_TRANSACTION_COOKIE = "__Host-ci_coordinator_reviewer_transaction"
_PRINCIPAL = human_principal()
_BODY = {
    "schemaVersion": "ci-repository-attestation-start/v2",
    "installationId": 1,
    "repositoryId": 2,
    "operationId": "review-1",
    "expectedManifestId": "proposal:" + "a" * 32,
    "expectedActive": None,
}


@dataclass
class _AttestationService:
    start_result: RepositoryAttestationStartOutcome = field(
        default_factory=lambda: RepositoryAttestationStartOutcome(
            "ready",
            authorization_url="https://github.com/login/oauth/authorize?state=opaque",
            transaction_cookie="sealed-review",
        )
    )
    callback_result: RepositoryAttestationCallbackOutcome = field(
        default_factory=lambda: RepositoryAttestationCallbackOutcome(
            "completed",
            review=ProposalReviewOutcome(
                "accepted",
                record=review_record(),
                epoch_created=True,
            ),
        )
    )
    callback_failure: Exception | None = None
    calls: list[tuple[object, ...]] = field(default_factory=list)
    legacy_modes: list[bool] = field(default_factory=list)

    async def start(
        self,
        *,
        principal: KeycloakHumanPrincipal,
        command: ProposalReviewCommand,
        legacy_replay_only: bool = False,
    ) -> RepositoryAttestationStartOutcome:
        self.legacy_modes.append(legacy_replay_only)
        self.calls.append(("start", principal, command))
        return self.start_result

    async def complete(
        self,
        *,
        principal: KeycloakHumanPrincipal,
        transaction_cookie: str | None,
        state: str | None,
        code: str,
    ) -> RepositoryAttestationCallbackOutcome:
        self.calls.append(("complete", principal, transaction_cookie, state, code))
        if self.callback_failure is not None:
            raise self.callback_failure
        return self.callback_result

    async def abandon(
        self,
        *,
        principal: KeycloakHumanPrincipal,
        transaction_cookie: str,
        state: str,
    ) -> None:
        self.calls.append(("abandon", principal, transaction_cookie, state))


_ABANDONED = ("abandon", _PRINCIPAL, "sealed-review", "s" * 43)


def test_start_binds_exact_actor_scope_proposal_and_active_pointer() -> None:
    service = _AttestationService()
    client = _client(service)
    body = {
        **_BODY,
        "expectedActive": {"epochId": "b" * 64, "revision": 7},
    }

    response = client.post(
        REPOSITORY_ATTESTATION_START_PATH,
        json=body,
        headers=_mutation_headers(),
    )

    assert (response.status_code, response.json()) == (
        200,
        {
            "ok": True,
            "authorizationUrl": "https://github.com/login/oauth/authorize?state=opaque",
        },
    )
    _, raw_principal, raw_command = service.calls[0]
    principal = cast(KeycloakHumanPrincipal, raw_principal)
    command = cast(ProposalReviewCommand, raw_command)
    assert principal is _PRINCIPAL
    assert command == ProposalReviewCommand(
        scope=RepositoryScope(1, 2),
        operation_id="review-1",
        expected_manifest_id="proposal:" + "a" * 32,
        expected_active=command.expected_active,
        actor=_PRINCIPAL.actor_id,
    )
    assert command.expected_active is not None
    assert (command.expected_active.epoch_id, command.expected_active.revision) == ("b" * 64, 7)
    assert response.headers["cache-control"] == "no-store"
    assert all(
        marker in response.headers["set-cookie"]
        for marker in (
            f"{_TRANSACTION_COOKIE}=sealed-review",
            "HttpOnly",
            "Max-Age=300",
            "Path=/",
            "SameSite=lax",
            "Secure",
        )
    )


@pytest.mark.parametrize(
    ("state", "status_code"),
    [
        ("already_reviewed", 409),
        ("legacy_new_operation_unsupported", 409),
        ("baseline_conflict", 409),
        ("blocked", 409),
        ("forbidden", 403),
        ("operation_conflict", 409),
        ("overloaded", 503),
        ("stale", 409),
        ("unavailable", 503),
    ],
)
def test_start_preserves_complete_outcome_algebra(state: str, status_code: int) -> None:
    service = _AttestationService(
        start_result=RepositoryAttestationStartOutcome(state)  # type: ignore[arg-type]
    )

    response = _client(service).post(
        REPOSITORY_ATTESTATION_START_PATH,
        json=_BODY,
        headers=_mutation_headers(),
    )

    assert (response.status_code, response.json()) == (
        status_code,
        {"ok": False, "error": state},
    )
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("version", [None, "ci-repository-attestation-start/v1", "unknown"])
def test_unknown_start_version_never_falls_back_to_legacy(version: object) -> None:
    service = _AttestationService()
    response = _client(service).post(
        REPOSITORY_ATTESTATION_START_PATH,
        json={**_BODY, "schemaVersion": version},
        headers=_mutation_headers(),
    )
    assert response.status_code == 422
    assert service.calls == []


def test_literal_legacy_start_is_explicitly_replay_only() -> None:
    service = _AttestationService(
        start_result=RepositoryAttestationStartOutcome("legacy_new_operation_unsupported")
    )
    response = _client(service).post(
        REPOSITORY_ATTESTATION_START_PATH,
        json={
            "installationId": 1,
            "repositoryId": 2,
            "operationId": "review-legacy",
            "expectedManifestId": "proposal:" + "a" * 32,
            "expectedActive": None,
        },
        headers=_mutation_headers(),
    )
    assert response.status_code == 409
    assert response.json() == {"ok": False, "error": "legacy_new_operation_unsupported"}
    assert service.legacy_modes == [True]


@pytest.mark.parametrize(
    ("authentication", "status_code", "error"),
    [
        (InvalidCredential(), 401, "unauthenticated"),
        (AuthenticationDependencyUnavailable(), 503, "unavailable"),
    ],
    ids=("invalid", "unavailable"),
)
def test_start_rejects_authentication_failure_before_effect(
    authentication: InvalidCredential | AuthenticationDependencyUnavailable,
    status_code: int,
    error: str,
) -> None:
    service = _AttestationService()
    response = _client(service, authentication=authentication).post(
        REPOSITORY_ATTESTATION_START_PATH,
        json=_BODY,
        headers=_mutation_headers(),
    )

    assert (response.status_code, response.json()) == (
        status_code,
        {"ok": False, "error": error},
    )
    assert service.calls == []


def test_start_rejects_integrity_and_noncanonical_body_before_effect() -> None:
    service = _AttestationService()
    client = _client(service, mutation_admitted=False)

    integrity = client.post(
        REPOSITORY_ATTESTATION_START_PATH,
        json=_BODY,
        headers=_mutation_headers(),
    )
    unknown = client.post(
        REPOSITORY_ATTESTATION_START_PATH,
        json={**_BODY, "actor": "spoofed"},
        headers=_mutation_headers(),
    )
    oversized_scalar = client.post(
        REPOSITORY_ATTESTATION_START_PATH,
        json={**_BODY, "operationId": "e" * 257},
        headers=_mutation_headers(),
    )

    assert (integrity.status_code, integrity.json()) == (
        403,
        {"ok": False, "error": "forbidden"},
    )
    assert unknown.status_code == 422
    assert oversized_scalar.status_code == 422
    assert service.calls == []


def test_callback_projects_retained_review_identity_and_clears_transaction() -> None:
    service = _AttestationService()
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params={"code": "provider-code", "state": "s" * 43},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    query = parse_qs(location.query)
    retained = service.callback_result.review
    assert retained is not None and retained.record is not None
    assert location.path == "/workbench"
    assert query == {
        "installationId": ["1"],
        "repositoryId": ["2"],
        "limit": ["10"],
        "repositoryAttestation": ["reviewed"],
        "proposalManifestId": [retained.record.command.expected_manifest_id],
        "reviewOperationId": [retained.record.command.operation_id],
    }
    assert service.calls[-1] == (
        "complete",
        _PRINCIPAL,
        "sealed-review",
        "s" * 43,
        "provider-code",
    )
    assert response.headers["cache-control"] == "no-store"
    assert "Max-Age=0" in response.headers["set-cookie"]


@pytest.mark.parametrize("secure", [False, True])
def test_reviewer_cookie_set_and_delete_preserve_the_same_exact_scope(secure: bool) -> None:
    service = _AttestationService()
    client = _client(service, secure_cookies=secure)
    name = _TRANSACTION_COOKIE if secure else "ci_coordinator_dev_reviewer_transaction"
    path = "/" if secure else REPOSITORY_ATTESTATION_CALLBACK_PATH
    started = client.post(
        REPOSITORY_ATTESTATION_START_PATH, json=_BODY, headers=_mutation_headers()
    )
    issued = SimpleCookie()
    issued.load(started.headers["set-cookie"])
    assert set(issued) == {name}
    value = issued[name]
    assert (value["path"], bool(value["secure"]), bool(value["httponly"])) == (
        path,
        secure,
        True,
    )
    assert (value["domain"], value["samesite"], value["max-age"]) == ("", "lax", "300")

    completed = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params={"code": "provider-code", "state": "s" * 43},
        follow_redirects=False,
    )
    assert completed.status_code == 303
    assert len(completed.headers.get_list("set-cookie")) == 1
    deleted = SimpleCookie()
    deleted.load(completed.headers["set-cookie"])
    assert set(deleted) == {name}
    assert deleted[name]["max-age"] == "0"
    for attribute in ("path", "domain", "secure", "httponly", "samesite"):
        assert deleted[name][attribute] == value[attribute]


@pytest.mark.parametrize(
    ("cookie", "status_code"),
    [
        ("__Secure-ci_coordinator_reviewer_transaction=sealed-review", 400),
        ("__Host-ci_coordinator_reviewer_transaction=sealed-review", 303),
        (
            "__Secure-ci_coordinator_reviewer_transaction=legacy; "
            "__Host-ci_coordinator_reviewer_transaction=sealed-review",
            303,
        ),
        (
            "__Host-ci_coordinator_reviewer_transaction=sealed-review; "
            "__Host-ci_coordinator_reviewer_transaction=sealed-review",
            400,
        ),
        ("ci_coordinator_dev_reviewer_transaction=sealed-review", 400),
    ],
)
def test_reviewer_callback_reads_only_one_current_cookie(cookie: str, status_code: int) -> None:
    service = _AttestationService()
    response = _client(service).get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params={"code": "provider-code", "state": "s" * 43},
        headers={"Cookie": cookie},
        follow_redirects=False,
    )

    assert response.status_code == status_code
    assert service.calls == (
        [("complete", _PRINCIPAL, "sealed-review", "s" * 43, "provider-code")]
        if status_code == 303
        else []
    )
    assert len(response.headers.get_list("set-cookie")) == 1
    deleted = SimpleCookie()
    deleted.load(response.headers["set-cookie"])
    assert set(deleted) == {_TRANSACTION_COOKIE}
    assert deleted[_TRANSACTION_COOKIE]["path"] == "/"
    assert deleted[_TRANSACTION_COOKIE]["max-age"] == "0"


@pytest.mark.parametrize(
    ("callback", "status_code", "error"),
    [
        (RepositoryAttestationCallbackOutcome("invalid"), 400, "invalid_callback"),
        (RepositoryAttestationCallbackOutcome("reviewer_forbidden"), 400, "reviewer_forbidden"),
        (RepositoryAttestationCallbackOutcome("replayed"), 409, "replayed"),
        (RepositoryAttestationCallbackOutcome("unavailable"), 503, "unavailable"),
        (
            RepositoryAttestationCallbackOutcome(
                "completed",
                review=ProposalReviewOutcome("forbidden"),
            ),
            403,
            "forbidden",
        ),
        (
            RepositoryAttestationCallbackOutcome(
                "completed",
                review=ProposalReviewOutcome("diff_limit"),
            ),
            422,
            "diff_limit",
        ),
    ],
    ids=(
        "invalid",
        "reviewer-forbidden",
        "replayed",
        "unavailable",
        "review-forbidden",
        "diff-limit",
    ),
)
def test_callback_preserves_failure_algebra_and_always_clears_transaction(
    callback: RepositoryAttestationCallbackOutcome,
    status_code: int,
    error: str,
) -> None:
    service = _AttestationService(callback_result=callback)
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params={"code": "provider-code", "state": "s" * 43},
        follow_redirects=False,
    )

    assert (response.status_code, response.json()) == (
        status_code,
        {"ok": False, "error": error},
    )
    assert response.headers["cache-control"] == "no-store"
    assert "Max-Age=0" in response.headers["set-cookie"]


def test_callback_clears_transaction_cookie_on_redacted_internal_error() -> None:
    service = _AttestationService(callback_failure=RuntimeError("unexpected callback defect"))
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params={"code": "provider-code", "state": "s" * 43},
        follow_redirects=False,
    )

    assert (response.status_code, response.json()) == (500, {"code": "internal_error"})
    assert response.headers["cache-control"] == "no-store"
    assert f"{_TRANSACTION_COOKIE}=" in response.headers["set-cookie"]
    assert "Max-Age=0" in response.headers["set-cookie"]


def test_callback_clears_transaction_cookie_when_correlation_initialization_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _AttestationService()

    def fail_to_create_correlation_id(_: int) -> str:
        raise OSError("entropy unavailable")

    monkeypatch.setattr(
        "ci_coordinator.api.http.correlation.secrets.token_hex",
        fail_to_create_correlation_id,
    )
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params={"code": "provider-code", "state": "s" * 43},
        follow_redirects=False,
    )

    assert (response.status_code, response.json()) == (500, {"code": "internal_error"})
    assert "x-correlation-id" not in response.headers
    assert f"{_TRANSACTION_COOKIE}=" in response.headers["set-cookie"]
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert service.calls == []


def test_callback_rejects_duplicate_query_or_missing_transaction_before_effect() -> None:
    service = _AttestationService()
    client = _client(service)

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH + "?code=one&code=two&state=" + "s" * 43,
        follow_redirects=False,
    )

    assert (response.status_code, response.json()) == (
        400,
        {"ok": False, "error": "invalid_callback"},
    )
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert service.calls == []


@pytest.mark.parametrize(
    "query",
    [
        f"error=access_denied&error_description=cancelled&state={'s' * 43}",
        f"error=access_denied&state={'s' * 43}&iss=https%3A%2F%2Fgithub.com%2Flogin%2Foauth",
        f"code=one&code=two&state={'s' * 43}",
    ],
    ids=["cancelled", "cancelled-with-issuer", "duplicate"],
)
@pytest.mark.parametrize("cookies", [1, 2])
def test_callback_without_a_usable_code_abandons_only_its_own_transaction(
    query: str, cookies: int
) -> None:
    service = _AttestationService()

    response = _client(service).get(
        f"{REPOSITORY_ATTESTATION_CALLBACK_PATH}?{query}",
        headers={"Cookie": "; ".join([f"{_TRANSACTION_COOKIE}=sealed-review"] * cookies)},
        follow_redirects=False,
    )

    assert (response.status_code, response.json()) == (
        400,
        {"ok": False, "error": "invalid_callback"},
    )
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert service.calls == ([_ABANDONED] if cookies == 1 else [])


@pytest.mark.parametrize(
    "query",
    [
        "",
        "error=access_denied",
        f"error=access_denied&state={'s' * 43}&state={'t' * 43}",
        f"error=access_denied&state={'s' * 43}&iss=https%3A%2F%2Fgithub.example",
    ],
    ids=["empty", "without-state", "two-states", "foreign-issuer"],
)
def test_callback_that_names_no_attempt_of_this_provider_abandons_nothing(query: str) -> None:
    service = _AttestationService()
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(f"{REPOSITORY_ATTESTATION_CALLBACK_PATH}?{query}", follow_redirects=False)

    assert (response.status_code, response.json()) == (
        400,
        {"ok": False, "error": "invalid_callback"},
    )
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert service.calls == []


_CALLBACK_FIELDS = (("code", "provider-code"), ("state", "s" * 43))
_GITHUB_ISSUER = "https://github.com/login/oauth"


@pytest.mark.parametrize(
    "fields",
    [
        _CALLBACK_FIELDS,
        (*_CALLBACK_FIELDS, ("iss", _GITHUB_ISSUER)),
        (("iss", _GITHUB_ISSUER), *_CALLBACK_FIELDS),
    ],
    ids=("without-issuer", "issuer-last", "issuer-first"),
)
def test_callback_admits_an_absent_or_exact_github_issuer(
    fields: tuple[tuple[str, str], ...],
) -> None:
    service = _AttestationService()
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH, params=fields, follow_redirects=False
    )

    assert response.status_code == 303
    assert service.calls == [("complete", _PRINCIPAL, "sealed-review", "s" * 43, "provider-code")]


@pytest.mark.parametrize(
    ("extra", "abandoned"),
    [
        ((("iss", ""),), False),
        ((("iss", "https://github.com"),), False),
        ((("iss", _GITHUB_ISSUER + "/"),), False),
        ((("iss", "https://github.example/login/oauth"),), False),
        ((("iss", _GITHUB_ISSUER), ("iss", _GITHUB_ISSUER)), False),
        ((("iss", _GITHUB_ISSUER), ("session_state", "opaque")), True),
        ((("session_state", "opaque"),), True),
    ],
    ids=("empty", "origin", "trailing-slash", "foreign", "repeated", "with-unknown", "unknown"),
)
def test_callback_rejects_another_issuer_or_unknown_field_before_exchange(
    extra: tuple[tuple[str, str], ...], abandoned: bool
) -> None:
    service = _AttestationService()
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params=(*_CALLBACK_FIELDS, *extra),
        follow_redirects=False,
    )

    assert (response.status_code, response.json()) == (
        400,
        {"ok": False, "error": "invalid_callback"},
    )
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert service.calls == ([_ABANDONED] if abandoned else [])


@pytest.mark.parametrize("missing", ["code", "state"])
def test_callback_issuer_never_replaces_a_required_field(missing: str) -> None:
    service = _AttestationService()
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")
    fields = [field for field in _CALLBACK_FIELDS if field[0] != missing]

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params=(*fields, ("iss", _GITHUB_ISSUER)),
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert service.calls == ([_ABANDONED] if missing == "code" else [])


_NAVIGATION = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
_CONSOLE_LINK = '<a href="/workbench">Open the console</a>'
_SIGN_IN_LINK = '<a href="/api/v1/auth/keycloak/start">Sign in again</a>'


@pytest.mark.parametrize(
    ("callback", "status_code", "title", "link"),
    [
        (
            RepositoryAttestationCallbackOutcome("invalid"),
            400,
            "GitHub verification was not completed",
            _CONSOLE_LINK,
        ),
        (
            RepositoryAttestationCallbackOutcome("reviewer_forbidden"),
            400,
            "GitHub did not confirm repository permission",
            _CONSOLE_LINK,
        ),
        (
            RepositoryAttestationCallbackOutcome("replayed"),
            409,
            "This verification can no longer be used",
            _CONSOLE_LINK,
        ),
        (
            RepositoryAttestationCallbackOutcome("unavailable"),
            503,
            "The service is temporarily unavailable",
            _CONSOLE_LINK,
        ),
        *(
            (
                RepositoryAttestationCallbackOutcome(
                    "completed", review=ProposalReviewOutcome(cast(ProposalReviewState, state))
                ),
                status_code,
                title,
                link,
            )
            for state, status_code, title, link in (
                ("forbidden", 403, "Access is not permitted", _SIGN_IN_LINK),
                ("blocked", 409, "The proposal can no longer be reviewed", _CONSOLE_LINK),
                ("stale", 409, "The proposal has changed", _CONSOLE_LINK),
                ("baseline_conflict", 409, "The active configuration has changed", _CONSOLE_LINK),
                (
                    "epoch_conflict",
                    409,
                    "The proposed configuration conflicts with a retained one",
                    _CONSOLE_LINK,
                ),
                (
                    "operation_conflict",
                    409,
                    "This verification conflicts with a retained review",
                    _CONSOLE_LINK,
                ),
                (
                    "diff_limit",
                    422,
                    "The configuration change is too large to review",
                    _CONSOLE_LINK,
                ),
                ("overloaded", 503, "The service is busy", _CONSOLE_LINK),
            )
        ),
    ],
)
def test_callback_navigation_failure_names_the_reason_and_a_way_back(
    callback: RepositoryAttestationCallbackOutcome,
    status_code: int,
    title: str,
    link: str,
) -> None:
    client = _client(_AttestationService(callback_result=callback))
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params=_CALLBACK_FIELDS,
        headers=_NAVIGATION,
        follow_redirects=False,
    )

    assert response.status_code == status_code
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert f"<h1>{title}</h1>" in response.text
    assert response.text.count("<a ") == 1
    assert link in response.text
    assert "Max-Age=0" in response.headers["set-cookie"]


@pytest.mark.parametrize(
    ("authentication", "status_code", "title", "link"),
    [
        (InvalidCredential(), 401, "Your console session has ended", _SIGN_IN_LINK),
        (
            AuthenticationDependencyUnavailable(),
            503,
            "The service is temporarily unavailable",
            _CONSOLE_LINK,
        ),
        (
            human_principal(roles=frozenset({"read"})),
            403,
            "Access is not permitted",
            _SIGN_IN_LINK,
        ),
    ],
    ids=("session-ended", "session-store", "no-configure-role"),
)
def test_callback_navigation_reports_admission_failure_as_a_page(
    authentication: KeycloakHumanPrincipal
    | InvalidCredential
    | AuthenticationDependencyUnavailable,
    status_code: int,
    title: str,
    link: str,
) -> None:
    service = _AttestationService()
    response = _client(service, authentication=authentication).get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params=_CALLBACK_FIELDS,
        headers=_NAVIGATION,
        follow_redirects=False,
    )

    assert response.status_code == status_code
    assert f"<h1>{title}</h1>" in response.text
    assert link in response.text
    assert ("www-authenticate" in response.headers) is (status_code == 401)
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert service.calls == []


@pytest.mark.parametrize(
    ("failure", "status_code", "title"),
    [
        (RepositoryAccessUnavailable(), 503, "The service is temporarily unavailable"),
        (RuntimeError("private defect detail"), 500, "Something went wrong"),
    ],
    ids=("scope-provider", "defect"),
)
def test_callback_navigation_projects_middleware_failures(
    failure: Exception, status_code: int, title: str
) -> None:
    client = _client(_AttestationService(callback_failure=failure))
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params=_CALLBACK_FIELDS,
        headers=_NAVIGATION,
        follow_redirects=False,
    )

    assert response.status_code == status_code
    assert f"<h1>{title}</h1>" in response.text
    assert _CONSOLE_LINK in response.text
    assert "private defect detail" not in response.text
    assert "Max-Age=0" in response.headers["set-cookie"]


def test_callback_navigation_cancelled_at_github_is_not_a_permission_failure() -> None:
    service = _AttestationService()
    client = _client(service)
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params={
            "error": "access_denied",
            "error_description": "<b>provider text</b>",
            "state": "s" * 43,
        },
        headers=_NAVIGATION,
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "<h1>GitHub verification was not completed</h1>" in response.text
    assert "provider text" not in response.text
    assert _CONSOLE_LINK in response.text
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert service.calls == [_ABANDONED]


def test_callback_navigation_success_still_redirects_to_the_workbench() -> None:
    client = _client(_AttestationService())
    client.cookies.set(_TRANSACTION_COOKIE, "sealed-review")

    response = client.get(
        REPOSITORY_ATTESTATION_CALLBACK_PATH,
        params=_CALLBACK_FIELDS,
        headers=_NAVIGATION,
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/workbench?")
    assert response.content == b""


def _client(
    service: _AttestationService,
    *,
    authentication: KeycloakHumanPrincipal
    | InvalidCredential
    | AuthenticationDependencyUnavailable = (_PRINCIPAL),
    mutation_admitted: bool = True,
    secure_cookies: bool = True,
) -> TestClient:
    dependencies = RepositoryAttestationRouteDependencies(
        authenticator=StaticControlPlaneAuthenticator(authentication),
        role_admission=StaticRoleAdmission(),
        mutation_admission=StaticMutationAdmission(mutation_admitted),
        service=cast(RepositoryAttestationUseCase, service),
        transaction_cookie_name=(
            _TRANSACTION_COOKIE if secure_cookies else "ci_coordinator_dev_reviewer_transaction"
        ),
        secure_cookies=secure_cookies,
    )
    return TestClient(
        create_app(HttpRouteDependencies(repository_attestation=dependencies)),
        base_url=_PUBLIC_ORIGIN if secure_cookies else "http://localhost:8080",
    )


def _mutation_headers() -> dict[str, str]:
    return {
        "Origin": _PUBLIC_ORIGIN,
        "X-CSRF-Token": "c" * 43,
    }

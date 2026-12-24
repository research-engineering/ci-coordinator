"""Inert dependencies that mount every HTTP route family of the composed application."""

from __future__ import annotations

from dataclasses import fields
from typing import Any, get_args, get_type_hints

from control_plane_http_support import StaticControlPlaneAuthenticator, StaticRoleAdmission

from ci_coordinator.api.http.dependencies import HttpRouteDependencies, InvalidCredential
from ci_coordinator.observability import RuntimeMetrics

_SETTINGS: dict[str, object] = {
    "authenticator": StaticControlPlaneAuthenticator(InvalidCredential()),
    "role_admission": StaticRoleAdmission(),
    "issuer": "https://auth.example.test/realms/coordinator",
    "public_origin": "https://ci.example.test",
    "session_cookie_name": "__Host-ci_coordinator_session",
    "secure_cookies": True,
}
_TRANSACTION_COOKIES = {
    "control_plane_identity": "__Host-ci_coordinator_oidc_transaction",
    "repository_attestation": "__Host-ci_coordinator_reviewer_transaction",
}


def every_http_route_dependency() -> HttpRouteDependencies:
    """Mount every declared family; a new family is included without editing its callers."""
    families: dict[str, Any] = {}
    for family, annotation in get_type_hints(HttpRouteDependencies).items():
        dependency_type = next(item for item in get_args(annotation) if item is not type(None))
        families[family] = dependency_type(
            **{
                item.name: _TRANSACTION_COOKIES[family]
                if item.name == "transaction_cookie_name"
                else RuntimeMetrics()
                if item.name == "metrics"
                else _SETTINGS.get(item.name)
                for item in fields(dependency_type)
            }
        )
    return HttpRouteDependencies(**families)

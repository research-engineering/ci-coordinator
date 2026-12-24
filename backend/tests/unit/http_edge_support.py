"""Inert dependencies that mount every HTTP route family of the composed application."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import MISSING, fields
from typing import Any, get_args, get_type_hints

from control_plane_http_support import StaticControlPlaneAuthenticator, StaticRoleAdmission
from fastapi import FastAPI
from fastapi.routing import APIRoute

from ci_coordinator.api.http.dependencies import HttpRouteDependencies, InvalidCredential
from ci_coordinator.observability import HttpRequestObservationMiddleware, RuntimeMetrics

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


def every_http_route_dependency(
    settings: Mapping[str, object] | None = None,
    *,
    capability: object = None,
) -> HttpRouteDependencies:
    """Mount every declared family; a new family is included without editing its callers.

    `settings` replaces inert values by field name; `capability` stands for every other
    required dependency.
    """
    values = {**_SETTINGS, **(settings or {})}
    families: dict[str, Any] = {}
    for family, annotation in get_type_hints(HttpRouteDependencies).items():
        dependency_type = next(item for item in get_args(annotation) if item is not type(None))
        families[family] = dependency_type(
            **{
                item.name: _TRANSACTION_COOKIES[family]
                if item.name == "transaction_cookie_name"
                else RuntimeMetrics()
                if item.name == "metrics"
                else values.get(item.name, capability if item.default is MISSING else None)
                for item in fields(dependency_type)
            }
        )
    return HttpRouteDependencies(**families)


def middleware_settings(app: FastAPI, middleware: object) -> dict[str, Any]:
    """Return the arguments with which the application composed one middleware."""
    (settings,) = (item.kwargs for item in app.user_middleware if item.cls is middleware)
    return settings


def mounted_operations(app: FastAPI) -> dict[tuple[str, str], APIRoute]:
    """Index every mounted method and path; `app.routes` holds only opaque router entries."""
    routes = middleware_settings(app, HttpRequestObservationMiddleware)["admitted_routes"]
    operations = {
        (method, route.path): route
        for route in routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    }
    if len(operations) != len(routes):
        raise RuntimeError("every mounted route must be one distinct API operation")
    return operations

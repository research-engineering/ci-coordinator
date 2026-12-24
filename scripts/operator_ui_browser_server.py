"""Browser transport fixture; API mocks, not identity or provider qualification."""

from __future__ import annotations

import json
import socket
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import uvicorn

from ci_coordinator.api.http.app import create_app
from ci_coordinator.api.http.control_plane_authentication import ControlPlaneRoleAuthorizer
from ci_coordinator.api.http.control_plane_security import ControlPlaneMutationGuard
from ci_coordinator.api.http.dependencies import (
    ControlPlaneIdentityRouteDependencies,
    HttpRouteDependencies,
    ObservabilityRouteDependencies,
)
from ci_coordinator.control_plane_identity import (
    BackChannelLogoutTokenVerifier,
    BrowserIdentityUseCase,
    DisplayMetadata,
    IdentityRejected,
    IdentityUnavailable,
    KeycloakHumanPrincipal,
)
from ci_coordinator.kernel import SystemClock
from ci_coordinator.observability import ReadinessStatus, RuntimeMetrics

_ISSUER = "https://identity.invalid/realms/operators"
_LIVE_SESSION = "s" * 43


async def _ready() -> ReadinessStatus:
    return ReadinessStatus(True, ())


class _ProviderOutage:
    """Admit one retained session while the identity provider cannot start a login."""

    def start_login(self) -> IdentityUnavailable:
        return IdentityUnavailable("identity_provider_unavailable")

    async def authenticate(
        self, session_handle: str | None
    ) -> KeycloakHumanPrincipal | IdentityRejected:
        if session_handle != _LIVE_SESSION:
            return IdentityRejected("unauthenticated")
        return KeycloakHumanPrincipal(
            issuer=_ISSUER,
            subject="browser-operator",
            keycloak_session_id="browser-session",
            roles=frozenset({"read"}),
            session_handle=_LIVE_SESSION,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            authority_profile_digest="a" * 64,
            display=DisplayMetadata("operator", "Browser Operator"),
        )


def _provider_outage(origin: str) -> ControlPlaneIdentityRouteDependencies:
    return ControlPlaneIdentityRouteDependencies(
        identity=cast(BrowserIdentityUseCase, _ProviderOutage()),
        back_channel_logout_tokens=cast(BackChannelLogoutTokenVerifier, object()),
        mutation_admission=ControlPlaneMutationGuard(human=None, public_origin=None),
        role_admission=ControlPlaneRoleAuthorizer(clock=SystemClock()),
        issuer=_ISSUER,
        public_origin=origin,
        session_cookie_name="ci_coordinator_dev_session",
        transaction_cookie_name="ci_coordinator_dev_oidc_transaction",
        secure_cookies=False,
    )


class _BrowserServer(uvicorn.Server):
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started or sockets is None:
            raise RuntimeError("operator browser transport did not start")
        print(json.dumps({"origin": f"http://127.0.0.1:{sockets[0].getsockname()[1]}"}), flush=True)


def main() -> None:
    provider_outage = sys.argv[1:] == ["--identity-provider-outage"]
    if sys.argv[1:] and not provider_outage:
        raise SystemExit("unsupported operator browser transport mode")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(
            HttpRouteDependencies(
                observability=ObservabilityRouteDependencies(
                    readiness=_ready, metrics=RuntimeMetrics()
                ),
                control_plane_identity=_provider_outage(origin) if provider_outage else None,
            ),
            operator_ui_directory=Path(__file__).resolve().parents[1] / "frontend" / "dist",
        )
        _BrowserServer(
            uvicorn.Config(app, log_level="error", access_log=False, timeout_graceful_shutdown=3)
        ).run(sockets=[listener])


if __name__ == "__main__":
    main()

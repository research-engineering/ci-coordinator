from __future__ import annotations

import asyncio
import hmac
import json
import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Any, cast

import jwt
import pytest
from alembic import command
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient, ConnectError, MockTransport, Request, Response
from integrations.keycloak import _support as identity_fixture
from jwt.algorithms import RSAAlgorithm
from production_admission_support import (
    ARTIFACT_DIGEST,
    PRODUCTION_KEY_ID,
    RELEASE_IDENTITY,
    ROLLOUT_PROFILE_ID,
    SOURCE_COMMIT,
    make_production_admission_fixture,
)
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

import ci_coordinator.persistence.readiness as readiness_module
from ci_coordinator.api.http.control_plane_authentication import (
    BreakGlassBearerAuthenticator,
    ControlPlaneRequestAuthenticator,
    ControlPlaneRoleAuthorizer,
)
from ci_coordinator.api.http.control_plane_security import ControlPlaneMutationGuard
from ci_coordinator.audit_replay import (
    AuditAppendAppended,
    AuditEventInput,
    AuditEventRecord,
    prepare_audit_event,
)
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.control_plane_identity import (
    BrowserIdentityService,
    ControlPlaneIdentityCrypto,
    IdentityRejected,
    KeycloakWorkloadPrincipal,
)
from ci_coordinator.identity_admission import ActionsOidcJwkSet
from ci_coordinator.integrations.github.provider_inventory import GitHubProviderInventory
from ci_coordinator.integrations.github.repository_membership import GitHubRepositoryAccess
from ci_coordinator.integrations.keycloak import KeycloakIntegration
from ci_coordinator.kernel import SystemClock
from ci_coordinator.observability import StructuredEventLogger
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable
from ci_coordinator.persistence import (
    DatabaseReadinessProbe,
    PostgresUnitOfWork,
)
from ci_coordinator.persistence.compatibility_contracts import (
    CapabilityDeclaration,
    build_declaration,
)
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.compatibility_repository import load_current_compatibility
from ci_coordinator.persistence.connection import create_postgres_engine
from ci_coordinator.persistence.migration_protocol import apply_forward_declaration
from ci_coordinator.persistence.schema import (
    production_admission_authorities,
    production_admission_scope_bindings,
    production_scope_states,
    production_staged_grants,
)
from ci_coordinator.persistence.schema_capabilities import (
    PROPOSAL_REVIEW_REGISTRATION_V3,
    connected_runtime_requirements,
)
from ci_coordinator.production_admission import ProductionScopeSubject
from ci_coordinator.provider_inventory import (
    InstallationSummary,
    ProviderInstallationPage,
    ProviderRepositoryPage,
    RepositorySummary,
)
from ci_coordinator.runtime import composition as runtime_composition
from ci_coordinator.runtime import (
    control_plane_composition,
    identity_preparation,
)
from ci_coordinator.runtime.application import (
    RuntimeApplication,
    RuntimeCompositionRejection,
    compose_runtime_application,
)
from ci_coordinator.runtime.control_plane_composition import ControlPlaneRuntimeDependencies
from ci_coordinator.runtime.maintenance_round import BoundedMaintenanceOperation
from ci_coordinator.runtime.readiness import RuntimeReadiness
from ci_coordinator.runtime.reconciliation_service import InitialReconciliationError
from ci_coordinator.runtime_settings import (
    BuildIdentity,
    EnforcingRuntimeSettings,
    NonEnforcingRuntimeSettings,
    admit_runtime_settings,
)
from ci_coordinator.runtime_settings.control_plane_identity import (
    CONTROL_PLANE_API_CLIENT_ID,
    CONTROL_PLANE_BROWSER_CLIENT_ID,
)

from .conftest import RUNTIME_PASSWORD, RUNTIME_ROLE, _provision_runtime_principal, alembic_config

pytestmark = pytest.mark.persistence

EXAMPLE_KEYCLOAK_ISSUER = "https://auth.example.test/realms/coordinator"
GITHUB_REVIEWER_CLIENT_ID = "Iv1SyntheticClient01"

_WORKFLOW_REF = "example/ci/.github/workflows/dynamic-ci.yml@refs/heads/master"
_JOB_WORKFLOW_REF = "example/ci/.github/workflows/reusable-ci.yml@refs/heads/master"
_MACHINE_TOKEN = "a" * 32


@pytest.mark.parametrize("cut", ["survivor", "stop", "deadline"])
def test_composed_workbench_and_readyz_share_managed_connection_lifetime(
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)
    monkeypatch.setattr(
        runtime_composition,
        "compose_control_plane_runtime_dependencies",
        lambda **_: _control_plane_dependencies(),
    )
    app, resources = runtime_composition.compose_non_enforcing_dependencies(
        _settings(runtime_postgres_database_url, control_plane_identity=True)
    )
    readiness = cast(RuntimeReadiness, resources._readiness)
    database = cast(DatabaseReadinessProbe, readiness._database_probe)
    assert database.audit_batch_size == 1
    original_close, original_dispose = AsyncConnection.close, AsyncEngine.dispose
    original_check = DatabaseReadinessProbe.check

    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        joined = asyncio.Event()
        events: list[str] = []
        closes = 0
        checks = 0

        async def check(probe: DatabaseReadinessProbe) -> object:
            nonlocal checks
            if probe is database and probe._active:
                checks += 1
                if checks == 2:
                    joined.set()
            return await original_check(probe)

        async def close(connection: AsyncConnection) -> None:
            nonlocal closes
            if asyncio.current_task() is database._connection_finalizer:
                closes += 1
                entered.set()
                await release.wait()
                await original_close(connection)
                assert connection.closed
                events.append("readiness-checkin")
            else:
                await original_close(connection)

        async def dispose(engine: AsyncEngine, close: bool = True) -> None:
            if engine is resources.engine:
                events.append("dispose")
            await original_dispose(engine, close=close)

        monkeypatch.setattr(AsyncConnection, "close", close)
        monkeypatch.setattr(AsyncEngine, "dispose", dispose)
        monkeypatch.setattr(DatabaseReadinessProbe, "check", check)
        assert (await database.check()).reason == "readiness_stopped"
        with (
            pytest.raises(RuntimeError, match="exceeded its deadline")
            if cut == "deadline"
            else nullcontext()
        ):
            async with (
                resources.lifespan(app),
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="https://example.test"
                ) as client,
            ):
                workbench = asyncio.create_task(
                    client.get(
                        "/api/v1/workbench/repositories/1001/2002",
                        headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
                    )
                )
                try:
                    async with asyncio.timeout(10):
                        await entered.wait()
                        worker = database._inflight
                        assert worker is not None and not worker.done()
                        if cut == "survivor":
                            ready = asyncio.create_task(client.get("/readyz"))
                            await joined.wait()
                            assert database._inflight is worker
                            workbench.cancel()
                            with pytest.raises(asyncio.CancelledError):
                                await workbench
                            release.set()
                            response = await ready
                            assert response.status_code == 200
                            assert response.json() == {"ok": True, "status": "ready"}
                            assert response.headers["cache-control"] == "no-store"
                            assert closes == 1
                            snapshot = await client.get(
                                "/api/v1/workbench/repositories/1001/2002",
                                headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
                            )
                            assert snapshot.status_code == 200
                            replay = snapshot.json()["replay"]
                            assert replay["status"] == "valid"
                            assert replay["verifiedRevision"] >= replay["snapshotRevision"]
                        else:
                            if cut == "deadline":
                                resources.shutdown_timeout_seconds = 0.05
                            closing = asyncio.create_task(resources.aclose())
                            await asyncio.sleep(0)
                            assert (await database.check()).reason == "readiness_stopped"
                            response = await client.get("/readyz")
                            assert response.status_code == 503
                            assert response.headers["cache-control"] == "no-store"
                            if cut == "deadline":
                                with pytest.raises(RuntimeError, match="exceeded its deadline"):
                                    await closing
                                assert resources.cleanup_pending
                            else:
                                assert not closing.done()
                            assert not worker.done() and events == [] and closes == 1
                            release.set()
                            await asyncio.gather(workbench, return_exceptions=True)
                            if cut == "stop":
                                await closing
                                assert events == ["readiness-checkin", "dispose"]
                            else:
                                cleanup = resources._cleanup_task
                                if cleanup is not None:
                                    await asyncio.gather(cleanup, return_exceptions=True)
                                assert events == ["readiness-checkin"]
                                with pytest.raises(RuntimeError, match="exceeded its deadline"):
                                    await resources.aclose()
                finally:
                    release.set()
                    await asyncio.gather(workbench, return_exceptions=True)
        if cut == "deadline":
            if resources.background is not None:
                assert await resources.background.stop()
            for resource in resources.additional_resources:
                await resource.aclose()
            await resources.github.aclose()
            await resources.jwks.aclose()
            await original_dispose(resources.engine)

    asyncio.run(scenario())


def test_composed_readiness_follows_ordinary_traffic_and_recovers_after_restart(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)
    settings = _settings(runtime_postgres_database_url)

    async def poll(client: AsyncClient, limit: int) -> list[int]:
        statuses: list[int] = []
        while len(statuses) < limit and 200 not in statuses:
            statuses.append((await client.get("/readyz")).status_code)
        return statuses

    async def ordinary_traffic() -> None:
        async with (
            resources.lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="https://example.test"
            ) as client,
        ):
            assert await poll(client, 1) == [200]
            await _append_audit_events(resources.engine, "burst", 31)
            assert await poll(client, 1) == [200]
            await _append_audit_events(resources.engine, "retained", 969)

    async def restart() -> None:
        admin = create_postgres_engine(postgres_database_url)
        try:
            async with (
                resources.lifespan(app),
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="https://example.test"
                ) as client,
            ):
                assert (await poll(client, 16))[-1] == 200
                await _append_audit_events(resources.engine, "changed", 3)
                async with admin.begin() as connection:
                    changed = await connection.execute(
                        text(
                            "UPDATE ci_coordinator.audit_events SET payload_hash = :hash "
                            "WHERE sequence = "
                            "(SELECT revision - 1 FROM ci_coordinator.audit_ledger_head)"
                        ),
                        {"hash": bytes(32)},
                    )
                    assert changed.rowcount == 1
                assert await poll(client, 3) == [503] * 3
        finally:
            await admin.dispose()

    for scenario in (ordinary_traffic, restart):
        app, resources = runtime_composition.compose_non_enforcing_dependencies(settings)
        asyncio.run(scenario())


def test_first_reconciliation_round_neither_starts_nor_awaits_the_ledger_catch_up(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)
    waves: list[str] = []
    start_wave = readiness_module.DatabaseReadinessProbe._start_wave

    def observed_start(
        probe: readiness_module.DatabaseReadinessProbe,
    ) -> asyncio.Task[tuple[readiness_module.DatabaseReadiness, AuditEventRecord | None]]:
        waves.append("wave")
        return start_wave(probe)

    monkeypatch.setattr(readiness_module.DatabaseReadinessProbe, "_start_wave", observed_start)

    async def scenario() -> None:
        app, resources = await asyncio.to_thread(
            runtime_composition.compose_non_enforcing_dependencies,
            _settings(runtime_postgres_database_url),
        )
        await _append_audit_events(resources.engine, "retained", 40)
        admin = create_postgres_engine(postgres_database_url)
        async with admin.begin() as connection:
            await connection.execute(
                text("UPDATE ci_coordinator.audit_events SET payload_hash = :hash"),
                {"hash": bytes(32)},
            )
        await admin.dispose()
        async with (
            resources.lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="https://example.test"
            ) as client,
        ):
            # Startup is complete: the first round succeeded beside a damaged, unverified ledger.
            assert waves == []
            started = await _metrics_until(client, lambda _: True, seconds=0)
            assert (started[_HEALTHY], started[_FAILED_ROUNDS]) == (1, 0)
            assert started[_SUCCEEDED_ROUNDS] == 1
            assert (await client.get("/readyz")).status_code == 503
            assert waves

    asyncio.run(scenario())


def test_composed_readyz_follows_the_capabilities_declared_by_the_database(
    unmigrated_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)
    monkeypatch.setattr(
        runtime_composition,
        "compose_control_plane_runtime_dependencies",
        lambda **_: _control_plane_dependencies(),
    )
    settings = _settings(
        make_url(unmigrated_database_url)
        .set(username=RUNTIME_ROLE, password=RUNTIME_PASSWORD)
        .render_as_string(hide_password=False),
        control_plane_identity=True,
    )

    def readyz() -> int:
        app, resources = runtime_composition.compose_non_enforcing_dependencies(settings)

        async def request() -> int:
            async with (
                resources.lifespan(app),
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="https://example.test"
                ) as client,
            ):
                return (await client.get("/readyz")).status_code

        return asyncio.run(request())

    # A database behind the head lacks the reconciliation capability, so even startup refuses it.
    for revision in ("20260915_0014", "20260926_0017"):
        command.upgrade(alembic_config(unmigrated_database_url), revision)
        _provision_runtime_principal(unmigrated_database_url)
        with pytest.raises(InitialReconciliationError):
            readyz()
    command.upgrade(alembic_config(unmigrated_database_url), "head")
    _provision_runtime_principal(unmigrated_database_url)
    assert readyz() == 200

    _declare_successor(
        unmigrated_database_url,
        "20991231_9998",
        added=(CapabilityDeclaration("test-additional/v1", "0" * 64),),
    )
    assert readyz() == 200

    _declare_successor(
        unmigrated_database_url,
        "20991231_9999",
        removed=(PROPOSAL_REVIEW_REGISTRATION_V3.declaration(),),
    )
    assert readyz() == 503


def test_composed_workbench_keeps_a_verified_ledger_when_another_capability_is_missing(
    runtime_postgres_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)
    monkeypatch.setattr(
        runtime_composition,
        "compose_control_plane_runtime_dependencies",
        lambda **_: _control_plane_dependencies(),
    )
    missing = CapabilityDeclaration("test-unavailable/v1", "0" * 64)
    monkeypatch.setattr(
        runtime_composition,
        "connected_runtime_requirements",
        lambda profile, **options: (*connected_runtime_requirements(profile, **options), missing),
    )
    app, resources = runtime_composition.compose_non_enforcing_dependencies(
        _settings(runtime_postgres_database_url, control_plane_identity=True)
    )

    async def scenario() -> None:
        async with (
            resources.lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="https://example.test"
            ) as client,
        ):
            await _append_audit_events(resources.engine, "retained", 2)
            for _ in range(2):
                readiness = await client.get("/readyz")
                assert readiness.status_code == 503
                assert readiness.json() == {"ok": False, "status": "not_ready"}
                snapshot = await client.get(
                    "/api/v1/workbench/repositories/1001/2002",
                    headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
                )
                assert snapshot.status_code == 200
                replay = snapshot.json()["replay"]
                assert (replay["status"], replay["verifiedRevision"]) == ("valid", 2)

    asyncio.run(scenario())


def test_composed_ledger_corruption_has_its_own_private_signal(
    postgres_database_url: str,
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)
    monkeypatch.setattr(readiness_module, "READINESS_CATCH_UP_SECONDS", 0.0)
    settings = _settings(runtime_postgres_database_url)

    async def observe(expected: str) -> tuple[list[tuple[str, str]], dict[str, float], object]:
        """Return changed reasons, result counters and the first public response body."""
        output = StringIO()
        logger = logging.Logger("composed-readiness-test")
        logger.addHandler(logging.StreamHandler(output))
        monkeypatch.setattr(
            runtime_composition,
            "runtime_event_logger",
            lambda observe: StructuredEventLogger(logger, observe_failure=observe),
        )
        app, resources = await asyncio.to_thread(
            runtime_composition.compose_non_enforcing_dependencies, settings
        )

        def changes() -> list[tuple[str, str]]:
            events = [json.loads(line) for line in output.getvalue().splitlines()]
            return [
                (event["reason"], event["level"])
                for event in events
                if event["event"] == "database_readiness_changed"
            ]

        async with (
            resources.lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="https://example.test"
            ) as client,
        ):
            first = await client.get("/readyz")
            assert first.status_code == 503
            for _ in range(3_000):
                if expected in dict(changes()):
                    break
                await asyncio.sleep(0.01)
            exposition = await client.get(
                "/metrics", headers={"authorization": f"Bearer {'m' * 32}"}
            )
            counted = {
                line.split('"')[1]: float(line.rsplit(" ", 1)[1])
                for line in exposition.text.splitlines()
                if line.startswith("ci_coordinator_database_readiness_results_total{")
            }
        return changes(), counted, first.json()

    async def scenario() -> None:
        admin = create_postgres_engine(postgres_database_url)
        try:
            writer = create_postgres_engine(runtime_postgres_database_url)
            await _append_audit_events(writer, "retained", 5)
            await writer.dispose()
            healthy, healthy_counts, healthy_body = await observe("ready")
            async with admin.begin() as connection:
                await connection.execute(
                    text(
                        "UPDATE ci_coordinator.audit_events SET payload_hash = :hash "
                        "WHERE sequence = 4"
                    ),
                    {"hash": bytes(32)},
                )
            corrupted, corrupted_counts, corrupted_body = await observe("audit_chain_invalid")
        finally:
            await admin.dispose()
        assert healthy == [("audit_verification_in_progress", "INFO"), ("ready", "INFO")]
        assert (healthy_counts["ready"], healthy_counts["audit_chain_invalid"]) == (1, 0)
        assert corrupted == [
            ("audit_verification_in_progress", "INFO"),
            ("audit_chain_invalid", "ERROR"),
        ]
        assert (corrupted_counts["ready"], corrupted_counts["audit_chain_invalid"]) == (0, 1)
        assert healthy_body == corrupted_body == {"ok": False, "status": "not_ready"}

    asyncio.run(scenario())


@pytest.mark.parametrize("defect", [False, True], ids=["unavailable", "defect"])
def test_composed_runtime_serves_ci_while_only_sign_in_waits_for_the_identity_provider(
    runtime_postgres_database_url: str, monkeypatch: pytest.MonkeyPatch, defect: bool
) -> None:
    output = StringIO()
    logger = logging.Logger("composed-identity-test")
    logger.addHandler(logging.StreamHandler(output))
    clock = identity_fixture.ManualMonotonicClock()
    available = False
    oidc_key = rsa.generate_private_key(65537, 2048)

    def realm(request: Request) -> Response:
        if not available:
            raise ConnectError("private-realm-address", request=request)
        if str(request.url) == identity_fixture.DISCOVERY_URL:
            return identity_fixture.response(body=identity_fixture.discovery_document())
        return identity_fixture.response(
            body=identity_fixture.json_bytes({"keys": [identity_fixture.public_jwk()]})
        )

    def keycloak(**options: Any) -> KeycloakIntegration:
        options.update(clock=clock, transport=MockTransport(realm))
        return KeycloakIntegration(**options)

    async def fail(_: KeycloakIntegration) -> None:
        raise RuntimeError("private-realm-address")

    monkeypatch.setattr(control_plane_composition, "KeycloakIntegration", keycloak)
    monkeypatch.setattr(identity_preparation, "FAILED_REFRESH_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(
        runtime_composition,
        "GitHubActionsJwksProvider",
        lambda _, **__: _AvailableJwksProvider(_key_set(oidc_key)),
    )
    monkeypatch.setattr(
        runtime_composition,
        "runtime_event_logger",
        lambda observe: StructuredEventLogger(logger, observe_failure=observe),
    )
    if defect:
        monkeypatch.setattr(KeycloakIntegration, "prepare", fail)
    app, resources = runtime_composition.compose_non_enforcing_dependencies(
        _settings(runtime_postgres_database_url, control_plane_identity=True)
    )
    ping = json.dumps({"zen": "keep it simple", "hook_id": 7, "hook": {"id": 7}}).encode()
    plan = _plan_request_body()

    def failures() -> list[tuple[str, str]]:
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        return [
            (row["stage"], row["exceptionType"])
            for row in rows
            if row["event"] == "unexpected_failure"
        ]

    async def scenario() -> None:
        nonlocal available
        async with (
            resources.lifespan(app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="https://example.test"
            ) as client,
        ):
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.get("/readyz")).status_code == 200
            webhook = await client.post(
                "/webhooks/github",
                content=ping,
                headers={
                    "content-type": "application/json",
                    "x-github-delivery": "identity-outage-1",
                    "x-github-event": "ping",
                    "x-hub-signature-256": "sha256="
                    + hmac.new(b"w" * 32, ping, sha256).hexdigest(),
                },
            )
            assert webhook.status_code == 200
            issued = await client.post(
                "/api/v1/dynamic-ci/plan",
                json=plan,
                headers={"authorization": f"Bearer {_token(oidc_key, plan)}"},
            )
            assert issued.status_code == 200
            assert (await client.get("/api/v1/auth/keycloak/start")).status_code == 503

            available = True
            clock.value = 30
            async with asyncio.timeout(10):
                while (  # noqa: ASYNC110 - The cached realm has no event; the timeout bounds polling.
                    sign_in := await client.get("/api/v1/auth/keycloak/start")
                ).status_code == 503:
                    await asyncio.sleep(0.25)
            assert sign_in.status_code == 302
            assert sign_in.headers["location"].startswith(identity_fixture.AUTHORIZATION_ENDPOINT)

    if defect:
        with pytest.raises(RuntimeError):
            asyncio.run(scenario())
        assert failures() == [("resource_prepare", "RuntimeError")]
    else:
        asyncio.run(scenario())
        assert set(failures()) == {("identity_provider_prepare", "KeycloakUnavailable")}
    assert not resources.is_open
    assert "private-realm-address" not in output.getvalue()


class _DatabaseProxy:
    """Forward database connections and disturb the established ones on demand."""

    def __init__(self, database_url: str) -> None:
        self._target = make_url(database_url)
        self._port = 0
        self._server: asyncio.Server | None = None
        self._links: set[asyncio.Task[object]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._flowing = asyncio.Event()

    async def start(self) -> str:
        self._flowing = asyncio.Event()
        self._flowing.set()
        self._server = await asyncio.start_server(self._forward, "127.0.0.1", self._port)
        self._port = self._server.sockets[0].getsockname()[1]
        return self._target.set(host="127.0.0.1", port=self._port).render_as_string(
            hide_password=False
        )

    def freeze_established(self) -> int:
        """Keep every open socket acknowledged but move no more bytes on it."""
        self._flowing.clear()
        self._flowing = asyncio.Event()
        self._flowing.set()
        return len(self._links)

    async def interrupt(self) -> None:
        """Reset every open connection and refuse new ones until the next start."""
        if self._server is not None:
            self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        for link in self._links:
            link.cancel()
        await asyncio.gather(*self._links, return_exceptions=True)

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        link = asyncio.current_task()
        assert link is not None
        flowing = self._flowing
        host, port = self._target.host, self._target.port
        self._links.add(link)
        self._writers.add(writer)
        try:
            server_reader, server_writer = await asyncio.open_connection(host, port)
            self._writers.add(server_writer)
            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(_pump(reader, server_writer, flowing))
                    group.create_task(_pump(server_reader, writer, flowing))
            finally:
                server_writer.transport.abort()
                self._writers.discard(server_writer)
        except* OSError:
            pass
        finally:
            writer.transport.abort()
            self._writers.discard(writer)
            self._links.discard(link)


async def _pump(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, flowing: asyncio.Event
) -> None:
    while data := await reader.read(65_536):
        await flowing.wait()
        writer.write(data)
        await writer.drain()
    writer.close()


async def _metrics_until(
    client: AsyncClient, reached: Callable[[dict[str, float]], bool], *, seconds: float
) -> dict[str, float]:
    """Read only the metrics endpoint until the state is reached or its bound ends."""
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        response = await client.get("/metrics", headers={"authorization": f"Bearer {'m' * 32}"})
        samples = {
            name: float(value)
            for name, _, value in (
                line.rpartition(" ")
                for line in response.text.splitlines()
                if not line.startswith("#")
            )
        }
        if reached(samples) or asyncio.get_running_loop().time() >= deadline:
            return samples
        await asyncio.sleep(0.05)


_HEALTHY = "ci_coordinator_reconciliation_background_healthy"
_FAILED_ROUNDS = 'ci_coordinator_reconciliation_rounds_total{result="failed"}'
_SUCCEEDED_ROUNDS = 'ci_coordinator_reconciliation_rounds_total{result="succeeded"}'


def test_composed_reconciliation_health_follows_database_loss_without_readiness_requests(
    runtime_postgres_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)

    async def scenario() -> None:
        proxy = _DatabaseProxy(runtime_postgres_database_url)
        settings = replace(_settings(await proxy.start()), reconciliation_interval_seconds=1)
        app, resources = await asyncio.to_thread(
            runtime_composition.compose_non_enforcing_dependencies, settings
        )
        try:
            async with (
                resources.lifespan(app),
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="https://example.test"
                ) as client,
            ):
                assert (await client.get("/readyz")).status_code == 200
                before = await _metrics_until(client, lambda _: True, seconds=0)
                assert (before[_HEALTHY], before["ci_coordinator_ready"]) == (1, 1)

                await proxy.interrupt()
                lost = await _metrics_until(client, lambda now: now[_HEALTHY] == 0, seconds=15)
                assert lost[_HEALTHY] == 0 and lost[_FAILED_ROUNDS] >= 1
                # The overall gauge describes the last readiness request, so a monitor must poll.
                assert lost["ci_coordinator_ready"] == 1

                await proxy.start()
                restored = await _metrics_until(client, lambda now: now[_HEALTHY] == 1, seconds=15)
                assert restored[_HEALTHY] == 1
        finally:
            await proxy.interrupt()

    asyncio.run(scenario())


def test_composed_reconciliation_recovers_from_connections_that_stop_answering(
    runtime_postgres_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    jwks = _AvailableJwksProvider(_key_set(rsa.generate_private_key(65537, 2048)))
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", lambda _, **__: jwks)
    # The bound must stay well above an ordinary transaction, which shares one event loop with the
    # maintenance: on a busy machine that already takes more than one second.
    bound = 4
    monkeypatch.setattr(runtime_composition, "ROUND_TRANSACTION_TIMEOUT_SECONDS", bound)
    # A round also awaits its maintenance, whose own bounds are up to four minutes.
    monkeypatch.setattr(
        runtime_composition,
        "BoundedMaintenanceOperation",
        lambda name, _deadline, operation: BoundedMaintenanceOperation(name, bound, operation),
    )

    async def scenario() -> None:
        proxy = _DatabaseProxy(runtime_postgres_database_url)
        settings = replace(_settings(await proxy.start()), reconciliation_interval_seconds=1)
        app, resources = await asyncio.to_thread(
            runtime_composition.compose_non_enforcing_dependencies, settings
        )
        try:
            async with (
                resources.lifespan(app),
                AsyncClient(
                    transport=ASGITransport(app=app), base_url="https://example.test"
                ) as client,
            ):
                running = await _metrics_until(
                    client, lambda now: now[_SUCCEEDED_ROUNDS] >= 3, seconds=20
                )
                assert (running[_HEALTHY], running[_FAILED_ROUNDS]) == (1, 0)

                assert proxy.freeze_established() > 0
                silent = await _metrics_until(client, lambda now: now[_HEALTHY] == 0, seconds=30)
                assert silent[_HEALTHY] == 0 and silent[_FAILED_ROUNDS] >= 1
                recovered = await _metrics_until(client, lambda now: now[_HEALTHY] == 1, seconds=60)
                assert recovered[_HEALTHY] == 1
                assert recovered[_SUCCEEDED_ROUNDS] > silent[_SUCCEEDED_ROUNDS]
                await proxy.interrupt()
        finally:
            await proxy.interrupt()

    asyncio.run(scenario())


def _declare_successor(
    database_url: str,
    revision_id: str,
    *,
    added: tuple[CapabilityDeclaration, ...] = (),
    removed: tuple[CapabilityDeclaration, ...] = (),
) -> None:
    profile = load_bundled_profile()
    engine = create_postgres_engine(database_url)

    async def declare() -> None:
        async with engine.begin() as connection:
            current = (await load_current_compatibility(connection, profile)).declaration
            assert set(removed) <= set(current.capabilities)
            successor = build_declaration(
                profile,
                generation=current.generation + 1,
                revision_id=revision_id,
                parent_revision_id=current.revision_id,
                transition_kind="expand" if added else "contract",
                capabilities=(
                    *(item for item in current.capabilities if item not in removed),
                    *added,
                ),
            )
            await connection.run_sync(
                lambda migration: apply_forward_declaration(
                    migration,
                    profile,
                    previous_revision_id=current.revision_id,
                    proposed=successor,
                    attest_resulting_capabilities=lambda _: None,
                )
            )
            await connection.execute(
                text("UPDATE public.alembic_version SET version_num = :revision"),
                {"revision": successor.revision_id},
            )
        await engine.dispose()

    asyncio.run(declare())


async def _append_audit_events(engine: AsyncEngine, prefix: str, count: int) -> None:
    async with PostgresUnitOfWork(engine) as unit_of_work:
        for index in range(count):
            appended = await unit_of_work.audit_events.append(
                prepare_audit_event(
                    AuditEventInput(
                        idempotency_key=f"{prefix}-{index}",
                        subject_type="dynamic-ci-plan",
                        subject_id="plan",
                        event_type="plan.persisted",
                        created_at="2026-07-11T12:00:00.000Z",
                        actor="test-suite",
                        payload={"value": index},
                    )
                )
            )
            assert isinstance(appended, AuditAppendAppended)
        await unit_of_work.commit()


class _AvailableJwksProvider:
    def __init__(self, key_set: ActionsOidcJwkSet) -> None:
        self._key_set = key_set

    async def get_key_set(self, _: str) -> ActionsOidcJwkSet:
        return self._key_set

    async def probe(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


class _MachineIdentity:
    async def authenticate(
        self,
        token: str | None,
    ) -> KeycloakWorkloadPrincipal | IdentityRejected:
        if token != _MACHINE_TOKEN:
            return IdentityRejected("invalid_machine_token")
        now = datetime.now(UTC)
        return KeycloakWorkloadPrincipal(
            issuer=EXAMPLE_KEYCLOAK_ISSUER,
            authorized_party="runtime-integration-test",
            subject="service-account-runtime-integration-test",
            roles=frozenset({"activate", "configure", "read"}),
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(minutes=5),
            authority_profile_digest="f" * 64,
        )


class _PreparedIdentityProvider:
    async def prepare(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize("inventory_only,app_scope", [(False, False), (True, False), (True, True)])
def test_complete_runtime_issues_durable_fallback_and_enforces_config_scope(
    runtime_postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    inventory_only: bool,
    app_scope: bool,
) -> None:
    oidc_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwks = _AvailableJwksProvider(_key_set(oidc_private_key))

    def available_jwks_provider(_: object, **__: object) -> _AvailableJwksProvider:
        return jwks

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "GitHubActionsJwksProvider",
        available_jwks_provider,
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "compose_control_plane_runtime_dependencies",
        lambda **_: _control_plane_dependencies(),
    )
    installation_pages: list[tuple[int, int]] = []

    async def installations(
        _self: GitHubProviderInventory, *, page: int, per_page: int
    ) -> ProviderInstallationPage:
        installation_pages.append((page, per_page))
        return ProviderInstallationPage(
            page,
            per_page,
            False,
            (InstallationSummary(1001, 3003, "example", "Organization", "selected", "active"),),
        )

    monkeypatch.setattr(GitHubProviderInventory, "list_installations", installations)
    repository_pages: list[tuple[int, int, int]] = []

    async def installation(_self: object, installation_id: int) -> InstallationSummary:
        assert installation_id == 1001
        return InstallationSummary(1001, 3003, "example", "Organization", "selected", "active")

    async def repositories(
        _self: object, installation_id: int, *, page: int, per_page: int
    ) -> ProviderRepositoryPage:
        repository_pages.append((installation_id, page, per_page))
        return ProviderRepositoryPage(
            page,
            per_page,
            3,
            False,
            tuple(
                RepositorySummary(
                    scope=RepositoryScope(1001, identity),
                    node_id=f"R_{identity}",
                    owner_id=3003,
                    owner_login="example",
                    name=f"repo-{identity}",
                    full_name=f"example/repo-{identity}",
                    visibility="private",
                    default_branch="master",
                    archived=False,
                    disabled=identity == 2004,
                    fork=False,
                )
                for identity in (2002, 2003, 2004)
            ),
        )

    monkeypatch.setattr(GitHubProviderInventory, "get_installation", installation)
    monkeypatch.setattr(GitHubProviderInventory, "list_repositories", repositories)
    settings = _settings(
        runtime_postgres_database_url,
        control_plane_identity=True,
        inventory_only=inventory_only,
    )
    assert bool(settings.control_plane_scope_allowlist) is not inventory_only
    membership_calls: list[RepositoryScope] = []
    membership_available = True

    async def membership(_self: object, scope: RepositoryScope) -> bool:
        membership_calls.append(scope)
        if not membership_available:
            raise RepositoryAccessUnavailable
        return True

    monkeypatch.setattr(GitHubRepositoryAccess, "allows_repository", membership)
    if app_scope:
        settings = replace(settings, control_plane_scope_mode="app")
    runtime = compose_runtime_application(settings)
    assert isinstance(runtime, RuntimeApplication)

    request_body = _plan_request_body()
    token = _token(oidc_private_key, request_body)
    with TestClient(runtime.app) as client:
        readiness = client.get("/readyz")
        if inventory_only:
            denied = client.get(
                "/api/v1/workbench/installations",
                headers={"authorization": f"Bearer {'o' * 32}"},
            )
            assert denied.status_code == 403
            assert installation_pages == []
            catalog = client.get(
                "/api/v1/workbench/installations",
                headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
            )
            assert catalog.status_code == 200
            assert [item["installationId"] for item in catalog.json()["installations"]] == [1001]
            assert installation_pages == [(1, 30)]
            repository_catalog = client.get(
                "/api/v1/workbench/installations/1001/repositories",
                headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
            )
            assert repository_catalog.status_code == 200
            assert [
                (item["scope"]["repositoryId"], item["workbenchAuthorized"])
                for item in repository_catalog.json()["repositories"]
            ] == [(2002, app_scope), (2003, app_scope), (2004, False)]
            assert repository_pages == [(1001, 1, 100)]
            assert membership_calls == []
        first = client.post(
            "/api/v1/dynamic-ci/plan",
            json=request_body,
            headers={"authorization": f"Bearer {token}"},
        )
        replay = client.post(
            "/api/v1/dynamic-ci/plan",
            json=request_body,
            headers={"authorization": f"Bearer {token}"},
        )
        registration_request = {
            "schemaVersion": "ci-config-epoch-registration/v1",
            "sourceFormat": "json",
            "source": _policy_source(),
            "operationId": "runtime-composition-registration",
        }
        membership_available = False
        validation = client.post(
            "/api/v1/config/validations",
            json={
                "schemaVersion": "ci-config-epoch-validation/v1",
                "sourceFormat": "json",
                "source": _policy_source(),
            },
            headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
        )
        assert membership_calls == []
        if app_scope:
            unavailable_registration = client.post(
                "/api/v1/config/epochs",
                json=registration_request,
                headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
            )
            assert unavailable_registration.status_code == 503
            assert membership_calls == [RepositoryScope(1001, 2002)]
        membership_available = True
        registration = client.post(
            "/api/v1/config/epochs",
            json=registration_request,
            headers={"authorization": f"Bearer {_MACHINE_TOKEN}"},
        )
        assert "/api/v1/production/stages" not in runtime.app.openapi()["paths"]

    assert (readiness.status_code, readiness.json()["status"]) == (200, "ready")
    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json() == first.json()
    payload = first.json()["payload"]
    assert payload["verifiedPlanId"] is None
    assert payload["fallbackReason"] == "verified_plan_unavailable"
    assert payload["execution"] == {
        "mode": "full-ci",
        "reason": "verified_plan_unavailable",
    }
    assert payload["authenticatedRun"]["workflowRef"] == _WORKFLOW_REF
    assert payload["authenticatedRun"]["jobWorkflowRef"] == _JOB_WORKFLOW_REF
    assert bool(membership_calls) is app_scope
    if inventory_only and not app_scope:
        assert validation.status_code == 403
        assert registration.status_code == 403
        return
    assert validation.status_code == 200
    assert registration.status_code == 201
    registration_body = registration.json()
    assert type(registration_body["epochId"]) is str
    assert len(registration_body["epochId"]) == 64
    assert registration.json() == {
        "schemaVersion": "ci-config-epoch-registration-result/v1",
        "ok": True,
        "epochId": registration_body["epochId"],
        "duplicate": False,
    }


def _control_plane_dependencies() -> ControlPlaneRuntimeDependencies:
    clock = SystemClock()
    return ControlPlaneRuntimeDependencies(
        authenticator=ControlPlaneRequestAuthenticator(
            session_cookie_name=None,
            human=None,
            machine=_MachineIdentity(),
            break_glass=BreakGlassBearerAuthenticator(
                actor_id="break-glass:v1:release-engineer",
                bearer_token="o" * 32,
            ),
        ),
        role_admission=ControlPlaneRoleAuthorizer(clock),
        mutation_admission=ControlPlaneMutationGuard(human=None, public_origin=None),
        browser_identity=cast(BrowserIdentityService, object()),
        identity_crypto=ControlPlaneIdentityCrypto(b"c" * 32),
        keycloak=cast(KeycloakIntegration, _PreparedIdentityProvider()),
    )


@pytest.mark.parametrize("control_plane_identity", [False, True])
def test_enforcing_runtime_registers_authority_without_staging_or_activating_it(
    runtime_postgres_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control_plane_identity: bool,
) -> None:
    now = datetime.now(UTC)
    subject = ProductionScopeSubject(
        scope=RepositoryScope(1001, 2002),
        config_epoch_id="1" * 64,
        compiled_policy_hash="2" * 64,
        policy_hash="3" * 64,
        catalog_hash="4" * 64,
        target_registry_hash="5" * 64,
        workflow_refs=(_WORKFLOW_REF,),
        job_workflow_refs=(_JOB_WORKFLOW_REF,),
    )
    admission = make_production_admission_fixture(
        subject,
        now=now,
        minimum_remaining_seconds=80,
    )
    receipt_path = tmp_path / "production-admission.json"
    receipt_path.write_bytes(admission.content)
    oidc_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwks = _AvailableJwksProvider(_key_set(oidc_private_key))

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "GitHubActionsJwksProvider",
        lambda _, **__: jwks,
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "load_bundled_build_identity",
        lambda: BuildIdentity(RELEASE_IDENTITY, SOURCE_COMMIT, True),
    )
    if control_plane_identity:
        # noinspection PyUnresolvedReferences
        monkeypatch.setattr(
            runtime_composition,
            "compose_control_plane_runtime_dependencies",
            lambda **_: _control_plane_dependencies(),
        )
    settings = _enforcing_settings(
        runtime_postgres_database_url,
        receipt_path=receipt_path,
        public_key_pem=admission.public_key_pem,
        control_plane_identity=control_plane_identity,
    )

    async def retain_events() -> None:
        engine = create_postgres_engine(runtime_postgres_database_url)
        try:
            await _append_audit_events(engine, "retained", 150)
        finally:
            await engine.dispose()

    original_load = readiness_module.load_audit_records_after
    pages: list[int] = []

    async def load(
        connection: AsyncConnection, sequence: int, *, through_sequence: int, limit: int
    ) -> tuple[AuditEventRecord, ...]:
        records = await original_load(
            connection, sequence, through_sequence=through_sequence, limit=limit
        )
        pages.append(len(records))
        return records

    asyncio.run(retain_events())
    # The page size is under test, so one wave may take as long as a slow runner needs.
    monkeypatch.setattr(readiness_module, "READINESS_CATCH_UP_SECONDS", 60.0)
    monkeypatch.setattr(readiness_module, "load_audit_records_after", load)
    runtime = compose_runtime_application(settings)

    assert isinstance(runtime, RuntimeApplication)
    with TestClient(runtime.app) as client:
        readiness = client.get("/readyz")
        stored = asyncio.run(
            _stored_production_admission(
                runtime_postgres_database_url,
                admission.grant.authority_id,
            )
        )
        paths = runtime.app.openapi()["paths"]
        assert ("/api/v1/production/stages" in paths) is control_plane_identity
        if control_plane_identity:
            response = client.get("/api/v1/production/scopes/1001/2002")
            assert response.status_code == 401

    assert (readiness.status_code, readiness.json()["status"]) == (200, "ready")
    assert pages[:2] == [64, 64] and max(pages) == 64 and sum(pages) >= 150
    registration = admission.grant.registration
    assert stored[:2] == (
        (
            registration.authority_id,
            registration.key_id,
            registration.public_key_spki_der,
            registration.envelope_canonical_json,
            registration.issued_at,
            registration.expires_at,
        ),
        (
            (
                registration.authority_id,
                subject.scope.installation_id,
                subject.scope.repository_id,
                registration.scope_bindings[0].admission_subject_digest,
                subject.config_epoch_id,
                subject.target_registry_hash,
            ),
        ),
    )
    assert stored[2] == (0, 0)


def test_invalid_production_receipt_is_rejected_before_resources_are_allocated(
    runtime_postgres_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    subject = ProductionScopeSubject(
        scope=RepositoryScope(1001, 2002),
        config_epoch_id="1" * 64,
        compiled_policy_hash="2" * 64,
        policy_hash="3" * 64,
        catalog_hash="4" * 64,
        target_registry_hash="5" * 64,
        workflow_refs=(_WORKFLOW_REF,),
        job_workflow_refs=(_JOB_WORKFLOW_REF,),
    )
    admission = make_production_admission_fixture(subject, now=now)
    receipt_path = tmp_path / "tampered-production-admission.json"
    receipt_path.write_bytes(admission.content.replace(b'"signature":"', b'"signature":"A', 1))

    def unexpected_allocation(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("resource allocated before production admission completed")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_composition,
        "load_bundled_build_identity",
        lambda: BuildIdentity(RELEASE_IDENTITY, SOURCE_COMMIT, True),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "create_postgres_engine", unexpected_allocation)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubAppTransportFactory", unexpected_allocation)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_composition, "GitHubActionsJwksProvider", unexpected_allocation)
    settings = _enforcing_settings(
        runtime_postgres_database_url,
        receipt_path=receipt_path,
        public_key_pem=admission.public_key_pem,
    )

    assert compose_runtime_application(settings) == RuntimeCompositionRejection(
        "production_admission_unavailable",
        ("production_admission",),
    )


def _settings(
    database_dsn: str,
    *,
    control_plane_identity: bool = False,
    inventory_only: bool = False,
) -> NonEnforcingRuntimeSettings:
    mapping = _settings_mapping(database_dsn)
    if control_plane_identity:
        mapping.update(_identity_mapping())
    if inventory_only:
        mapping.pop("CI_COORDINATOR_CONTROL_PLANE_SCOPE_ALLOWLIST")
        mapping["CI_COORDINATOR_CONTROL_PLANE_INVENTORY_MODE"] = "app"
    admitted = admit_runtime_settings(mapping)
    assert isinstance(admitted, NonEnforcingRuntimeSettings)
    return admitted


def _enforcing_settings(
    database_dsn: str,
    *,
    receipt_path: Path,
    public_key_pem: bytes,
    control_plane_identity: bool = False,
) -> EnforcingRuntimeSettings:
    mapping = _settings_mapping(database_dsn)
    if control_plane_identity:
        mapping.update(_identity_mapping())
    mapping.update(
        {
            "CI_COORDINATOR_RUNTIME_MODE": "enforcing",
            "CI_COORDINATOR_PRODUCTION_ADMISSION_RECEIPT_PATH": str(receipt_path),
            "CI_COORDINATOR_PRODUCTION_ADMISSION_KEY_ID": PRODUCTION_KEY_ID,
            "CI_COORDINATOR_PRODUCTION_ADMISSION_PUBLIC_KEY_PEM": public_key_pem.decode("ascii"),
            "CI_COORDINATOR_DEPLOYED_ARTIFACT_DIGEST": ARTIFACT_DIGEST,
            "CI_COORDINATOR_ENVIRONMENT_ID": "production",
            "CI_COORDINATOR_ENFORCEMENT_SCOPE_ALLOWLIST": "1001:2002",
        }
    )
    admitted = admit_runtime_settings(mapping)
    assert isinstance(admitted, EnforcingRuntimeSettings)
    return admitted


def _identity_mapping() -> dict[str, str]:
    return {
        "CI_COORDINATOR_CONTROL_PLANE_AUTH_MODE": "keycloak",
        "CI_COORDINATOR_KEYCLOAK_ISSUER": EXAMPLE_KEYCLOAK_ISSUER,
        "CI_COORDINATOR_KEYCLOAK_BROWSER_CLIENT_ID": CONTROL_PLANE_BROWSER_CLIENT_ID,
        "CI_COORDINATOR_KEYCLOAK_BROWSER_CLIENT_SECRET": "k" * 32,
        "CI_COORDINATOR_KEYCLOAK_API_CLIENT_ID": CONTROL_PLANE_API_CLIENT_ID,
        "CI_COORDINATOR_PUBLIC_ORIGIN": "https://coordinator.example.test",
        "CI_COORDINATOR_CONTROL_PLANE_SESSION_KEY": "A" * 43,
        "CI_COORDINATOR_CONTROL_PLANE_SESSION_MAXIMUM_SECONDS": "900",
        "CI_COORDINATOR_KEYCLOAK_WORKLOAD_CLIENT_ALLOWLIST": "runtime-integration-test",
        "CI_COORDINATOR_GITHUB_APP_CLIENT_ID": GITHUB_REVIEWER_CLIENT_ID,
        "CI_COORDINATOR_GITHUB_APP_CLIENT_SECRET": "r" * 32,
    }


def _settings_mapping(database_dsn: str) -> dict[str, str]:
    github_key = _private_key_pem(rsa.generate_private_key(65537, 2048))
    signing_key = _private_key_pem(ed25519.Ed25519PrivateKey.generate())
    return {
        "CI_COORDINATOR_RUNTIME_MODE": "non_enforcing",
        "CI_COORDINATOR_BIND_HOST": "127.0.0.1",
        "CI_COORDINATOR_BIND_PORT": "8080",
        "CI_COORDINATOR_SHUTDOWN_TIMEOUT_SECONDS": "30",
        "CI_COORDINATOR_REQUEST_TIMEOUT_SECONDS": "20",
        "CI_COORDINATOR_MAXIMUM_RETAINED_BODY_BYTES": "33554432",
        "CI_COORDINATOR_DATABASE_POOL_SIZE": "16",
        "CI_COORDINATOR_DATABASE_POOL_TIMEOUT_SECONDS": "5",
        "CI_COORDINATOR_PLAN_TTL_SECONDS": "60",
        "CI_COORDINATOR_RECONCILIATION_INTERVAL_SECONDS": "30",
        "CI_COORDINATOR_RECONCILIATION_STARTUP_TIMEOUT_SECONDS": "30",
        "CI_COORDINATOR_RECONCILIATION_SCAN_LIMIT": "100",
        "CI_COORDINATOR_SHADOW_ROLLOUT_PROFILE_ID": ROLLOUT_PROFILE_ID,
        "CI_COORDINATOR_DATABASE_DSN": database_dsn,
        "CI_COORDINATOR_WEBHOOK_SECRET": "w" * 32,
        "CI_COORDINATOR_GITHUB_APP_ID": "1234",
        "CI_COORDINATOR_GITHUB_PRIVATE_KEY": github_key,
        "CI_COORDINATOR_PLAN_SIGNING_KEY_ID": "plan-key",
        "CI_COORDINATOR_PLAN_SIGNING_PRIVATE_KEY": signing_key,
        "CI_COORDINATOR_OIDC_AUDIENCE": "ci-coordinator",
        "CI_COORDINATOR_OIDC_ALLOWED_WORKFLOW_REFS": _WORKFLOW_REF,
        "CI_COORDINATOR_OIDC_ALLOWED_JOB_WORKFLOW_REFS": _JOB_WORKFLOW_REF,
        "CI_COORDINATOR_BREAK_GLASS_ACTOR_ID": "break-glass:v1:release-engineer",
        "CI_COORDINATOR_BREAK_GLASS_BEARER_TOKEN": "o" * 32,
        "CI_COORDINATOR_METRICS_BEARER_TOKEN": "m" * 32,
        "CI_COORDINATOR_CONTROL_PLANE_SCOPE_ALLOWLIST": "1001:2002",
    }


async def _stored_production_admission(
    database_dsn: str,
    authority_id: str,
) -> tuple[tuple[object, ...], tuple[tuple[object, ...], ...], tuple[int, int]]:
    engine = create_postgres_engine(database_dsn)
    try:
        async with engine.connect() as connection:
            authority = (
                await connection.execute(
                    select(
                        production_admission_authorities.c.authority_id,
                        production_admission_authorities.c.key_id,
                        production_admission_authorities.c.public_key_spki_der,
                        production_admission_authorities.c.envelope_canonical_json,
                        production_admission_authorities.c.issued_at,
                        production_admission_authorities.c.expires_at,
                    ).where(production_admission_authorities.c.authority_id == authority_id)
                )
            ).one()
            bindings = tuple(
                tuple(row)
                for row in await connection.execute(
                    select(
                        production_admission_scope_bindings.c.authority_id,
                        production_admission_scope_bindings.c.installation_id,
                        production_admission_scope_bindings.c.repository_id,
                        production_admission_scope_bindings.c.admission_subject_digest,
                        production_admission_scope_bindings.c.config_epoch_id,
                        production_admission_scope_bindings.c.target_registry_hash,
                    )
                    .where(production_admission_scope_bindings.c.authority_id == authority_id)
                    .order_by(
                        production_admission_scope_bindings.c.installation_id,
                        production_admission_scope_bindings.c.repository_id,
                    )
                )
            )
            return (
                (
                    authority.authority_id,
                    authority.key_id,
                    bytes(authority.public_key_spki_der),
                    bytes(authority.envelope_canonical_json),
                    authority.issued_at,
                    authority.expires_at,
                ),
                bindings,
                (
                    (
                        await connection.scalar(
                            select(func.count()).select_from(production_scope_states)
                        )
                    )
                    or 0,
                    (
                        await connection.scalar(
                            select(func.count()).select_from(production_staged_grants)
                        )
                    )
                    or 0,
                ),
            )
    finally:
        await engine.dispose()


def _plan_request_body() -> dict[str, object]:
    return {
        "schemaVersion": "dynamic-ci-plan-request/v2",
        "requestId": "runtime-request-1",
        "installationId": 1001,
        "repositoryId": 2002,
        "owner": "example",
        "repository": "ci",
        "eventName": "pull_request",
        "ref": "refs/pull/42/merge",
        "baseSha": "a" * 40,
        "headSha": "b" * 40,
        "executionSha": "c" * 40,
        "workflowRunId": 7001,
        "runAttempt": 1,
        "pullRequestNumber": 42,
        "mergeGroupHeadRef": None,
    }


def _token(private_key: rsa.RSAPrivateKey, request: dict[str, object]) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "iss": "https://token.actions.githubusercontent.com",
            "aud": "ci-coordinator",
            "exp": int((now + timedelta(minutes=5)).timestamp()),
            "nbf": int((now - timedelta(minutes=1)).timestamp()),
            "repository": f"{request['owner']}/{request['repository']}",
            "repository_id": str(request["repositoryId"]),
            "ref": request["ref"],
            "run_id": str(request["workflowRunId"]),
            "run_attempt": str(request["runAttempt"]),
            "event_name": request["eventName"],
            "sha": request["executionSha"],
            "workflow_ref": _WORKFLOW_REF,
            "workflow_sha": "b" * 40,
            "job_workflow_ref": _JOB_WORKFLOW_REF,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )


def _key_set(private_key: rsa.RSAPrivateKey) -> ActionsOidcJwkSet:
    public = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    assert type(public) is dict
    return ActionsOidcJwkSet(({**public, "kid": "test-key", "use": "sig", "alg": "RS256"},))


def _private_key_pem(key: rsa.RSAPrivateKey | ed25519.Ed25519PrivateKey) -> str:
    return key.private_bytes(
        Encoding.PEM,
        PrivateFormat.PKCS8,
        NoEncryption(),
    ).decode("ascii")


def _policy_source() -> str:
    return json.dumps(
        {
            "schemaVersion": "ci-repository-policy/v1",
            "repository": {
                "installationId": 1001,
                "repositoryId": 2002,
                "owner": "example",
                "name": "ci",
                "defaultBranch": "master",
                "rules": [
                    {
                        "name": "master",
                        "on": {"event": "push", "branches": ["master"]},
                        "mode": "observe",
                        "expectedSignals": [
                            {
                                "kind": "workflow",
                                "name": "CI",
                                "workflowFile": "ci.yml",
                                "source": "native",
                                "requiredConclusion": "success",
                                "required": True,
                            }
                        ],
                    }
                ],
                "dynamicCi": None,
            },
        },
        separators=(",", ":"),
    )

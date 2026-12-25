"""Startup that continues while the identity provider is unavailable."""

from __future__ import annotations

import asyncio
from typing import Final

from ci_coordinator.control_plane_identity import KeycloakUnavailable
from ci_coordinator.integrations.keycloak import FAILED_REFRESH_RETRY_SECONDS
from ci_coordinator.observability import RuntimeDiagnosticObserver
from ci_coordinator.runtime.resources import RuntimeAsyncResource

IDENTITY_STARTUP_WAIT_SECONDS: Final = 5


class IdentityProviderPreparation:
    """Prepare the provider that only sign-in needs without making it a condition of startup.

    An unavailable provider is recorded and prepared again in the background. Any other
    startup failure still refuses the start.
    """

    def __init__(
        self, provider: RuntimeAsyncResource, diagnostics: RuntimeDiagnosticObserver
    ) -> None:
        self._provider = provider
        self._diagnostics = diagnostics
        self._retry_task: asyncio.Task[None] | None = None

    async def prepare(self) -> None:
        deadline = asyncio.timeout(IDENTITY_STARTUP_WAIT_SECONDS)
        try:
            async with deadline:
                await self._provider.prepare()
            return
        except KeycloakUnavailable as error:
            self._observe(error)
            delay = FAILED_REFRESH_RETRY_SECONDS
        except TimeoutError:
            if not deadline.expired():
                raise
            delay = 0  # The provider still loads its documents, and the retry joins that load.
        self._retry_task = asyncio.create_task(self._retry(delay), name="identity-preparation")

    async def aclose(self) -> None:
        if self._retry_task is not None:
            self._retry_task.cancel()
            await asyncio.wait({self._retry_task})
        await self._provider.aclose()

    async def _retry(self, delay: float) -> None:
        while True:
            await asyncio.sleep(delay)
            try:
                await self._provider.prepare()
                return
            except Exception as error:
                self._observe(error)
                delay = FAILED_REFRESH_RETRY_SECONDS

    def _observe(self, error: Exception) -> None:
        self._diagnostics.unexpected_failure("identity_provider_prepare", error)

"""Uvicorn server whose unfinished startup yields to a termination signal."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from types import FrameType

import uvicorn


class RuntimeServer(uvicorn.Server):
    """Withdraw application startup on a signal instead of finishing it and opening the listener.

    Uvicorn only records a signal that arrives before its main loop. A withdrawn startup drains
    through the lifespan, and Uvicorn then re-raises the signal exactly as after a normal stop.
    """

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        withdraw_startup: Callable[[], None] | None,
    ) -> None:
        super().__init__(config)
        self._withdraw_startup = withdraw_startup
        self._startup_loop: asyncio.AbstractEventLoop | None = None

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        self._startup_loop = asyncio.get_running_loop()
        try:
            if not self.should_exit:
                await super().startup(sockets=sockets)
        except SystemExit:
            if not self.should_exit:
                raise
        finally:
            self._startup_loop = None

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        super().handle_exit(sig, frame)
        if self._startup_loop is not None and self._withdraw_startup is not None:
            self._startup_loop.call_soon_threadsafe(self._withdraw_startup)

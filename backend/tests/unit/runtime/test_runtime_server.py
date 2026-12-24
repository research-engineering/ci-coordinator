from __future__ import annotations

import asyncio
import os
import signal
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import cast

import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine
from uvicorn.config import STARTUP_FAILURE

from ci_coordinator.integrations import GitHubActionsJwksProvider
from ci_coordinator.integrations.github import GitHubAppTransportFactory
from ci_coordinator.runtime.resources import RuntimeResources
from ci_coordinator.runtime.server import RuntimeServer


class _Closeable:
    def __init__(self, events: list[str], name: str) -> None:
        self._events = events
        self._name = name

    async def aclose(self) -> None:
        self._events.append(self._name)

    async def dispose(self) -> None:
        self._events.append(self._name)


class _FirstRound:
    """Signal the process when the first round starts, then finish only when released."""

    def __init__(self, events: list[str], *, signalled: bool, failure: Exception | None) -> None:
        self._events = events
        self._signalled = signalled
        self._failure = failure

    async def start(self) -> None:
        self._events.append("first-round")
        if self._failure is not None:
            raise self._failure
        if self._signalled:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.Event().wait()

    async def stop(self) -> bool:
        self._events.append("background-stop")
        return True


class _SignallingReadiness:
    """Signal the process after the startup outcome is published, before Uvicorn binds."""

    def __init__(self, events: list[str]) -> None:
        self._events = events

    def activate(self) -> None:
        self._events.append("published")
        os.kill(os.getpid(), signal.SIGTERM)

    def stop(self) -> None:
        self._events.append("readiness-stop")

    async def drain(self) -> None:
        self._events.append("readiness-drain")


@pytest.fixture
def received_signals() -> Iterator[list[int]]:
    """Observe the signal that Uvicorn re-raises after its own handlers are gone."""
    received: list[int] = []
    previous = signal.signal(signal.SIGTERM, lambda number, _frame: received.append(number))
    try:
        yield received
    finally:
        signal.signal(signal.SIGTERM, previous)


def _server(
    events: list[str], *, signalled: bool = False, failure: Exception | None = None
) -> tuple[RuntimeServer, RuntimeResources]:
    resources = RuntimeResources(
        cast(AsyncEngine, _Closeable(events, "engine")),
        cast(GitHubAppTransportFactory, _Closeable(events, "github")),
        cast(GitHubActionsJwksProvider, _Closeable(events, "jwks")),
        _FirstRound(events, signalled=signalled, failure=failure),
        shutdown_timeout_seconds=5,
    )
    config = uvicorn.Config(
        FastAPI(lifespan=resources.lifespan),
        access_log=False,
        log_config=None,
        timeout_graceful_shutdown=1,
    )
    return RuntimeServer(config, withdraw_startup=resources.withdraw_startup), resources


def _serve(server: RuntimeServer, *, stop_when_started: bool = False) -> None:
    async def scenario() -> None:
        async with asyncio.timeout(10):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                serving = asyncio.create_task(server.serve(sockets=[listener]))
                while stop_when_started and not server.started:  # noqa: ASYNC110 - Uvicorn has no startup event; the outer timeout bounds polling.
                    await asyncio.sleep(0.01)
                if stop_when_started:
                    os.kill(os.getpid(), signal.SIGTERM)
                await serving

    asyncio.run(scenario())


_DRAINED = ["background-stop", "github", "jwks", "engine"]


def test_signal_during_the_first_round_withdraws_startup_without_a_listener(
    received_signals: list[int],
) -> None:
    events: list[str] = []
    server, resources = _server(events, signalled=True)

    _serve(server)

    assert events == ["first-round", *_DRAINED]
    assert not resources.is_open
    assert not server.started and not hasattr(server, "servers")
    assert received_signals == [signal.SIGTERM]


def test_signal_before_the_lifespan_never_starts_the_application(
    received_signals: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    server, _resources = _server(events)
    load = server.config.load

    def load_and_signal() -> None:
        load()
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(server.config, "load", load_and_signal)

    _serve(server)

    assert events == []
    assert not server.started and not hasattr(server, "servers")
    assert received_signals == [signal.SIGTERM]


def test_signal_after_the_published_startup_still_opens_no_listener(
    received_signals: list[int],
) -> None:
    events: list[str] = []
    server, resources = _server(events)
    resources.bind_readiness(_SignallingReadiness(events))

    _serve(server)

    assert events == [
        "first-round",
        "published",
        "readiness-stop",
        "readiness-drain",
        *_DRAINED,
    ]
    assert not resources.is_open
    assert not server.started and not hasattr(server, "servers")
    assert received_signals == [signal.SIGTERM]


def test_signal_during_a_startup_without_withdrawal_drains_it_without_a_listener(
    received_signals: list[int],
) -> None:
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        os.kill(os.getpid(), signal.SIGTERM)
        events.append("started")
        yield
        events.append("drained")

    config = uvicorn.Config(FastAPI(lifespan=lifespan), access_log=False, log_config=None)
    server = RuntimeServer(config, withdraw_startup=None)

    _serve(server)

    assert events == ["started", "drained"]
    assert not server.started and not hasattr(server, "servers")
    assert received_signals == [signal.SIGTERM]


def test_signal_after_startup_keeps_the_graceful_stop(received_signals: list[int]) -> None:
    events: list[str] = []
    server, resources = _server(events)

    _serve(server, stop_when_started=True)

    assert events == ["first-round", *_DRAINED]
    assert server.started
    assert not resources.is_open
    assert received_signals == [signal.SIGTERM]


def test_failed_startup_without_a_signal_keeps_its_exit_status(
    received_signals: list[int],
) -> None:
    events: list[str] = []
    server, _resources = _server(events, failure=RuntimeError("first round failed"))

    with pytest.raises(SystemExit) as stopped:
        _serve(server)

    assert stopped.value.code == STARTUP_FAILURE
    assert events == ["first-round", *_DRAINED]
    assert received_signals == []


def test_startup_withdrawn_before_its_task_exists_is_still_refused() -> None:
    async def scenario() -> None:
        events: list[str] = []
        _, resources = _server(events)
        resources.withdraw_startup()
        with pytest.raises(RuntimeError, match="startup was interrupted"):
            async with resources.lifespan(FastAPI()):
                raise AssertionError("withdrawn startup was published")
        assert events == ["github", "jwks", "engine"]
        assert not resources.is_open

    asyncio.run(scenario())

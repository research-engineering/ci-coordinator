from __future__ import annotations

import signal
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from ci_coordinator.runtime import __main__ as runtime_main
from ci_coordinator.runtime import application as runtime_application
from ci_coordinator.runtime.environment import load_runtime_settings_from_environment
from ci_coordinator.runtime.server import RuntimeServer
from ci_coordinator.runtime_settings import (
    DisabledRuntimeSettings,
    UnsupportedPythonRuntime,
)
from ci_coordinator.runtime_settings.contracts import RuntimeSettingsRejection


def test_environment_loading_delegates_to_pure_admission() -> None:
    result = load_runtime_settings_from_environment(
        {
            "CI_COORDINATOR_RUNTIME_MODE": "disabled",
            "CI_COORDINATOR_BIND_HOST": "127.0.0.1",
            "CI_COORDINATOR_BIND_PORT": "8080",
            "CI_COORDINATOR_SHUTDOWN_TIMEOUT_SECONDS": "30",
        }
    )

    assert isinstance(result, DisabledRuntimeSettings)
    assert result.mode == "disabled"


def test_executable_preserves_the_admission_failure_code(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_main,
        "load_runtime_settings_from_environment",
        lambda: RuntimeSettingsRejection("missing_required_setting", "CI_COORDINATOR_BIND_PORT"),
    )
    monkeypatch.setattr(
        runtime_application,
        "compose_runtime_application",
        lambda _: pytest.fail("composition must not run after settings rejection"),
    )

    assert runtime_main.main() == 2

    assert capsys.readouterr().err == (
        '{"code":"missing_required_setting","field":"CI_COORDINATOR_BIND_PORT"}\n'
    )


def test_executable_preserves_composition_rejection_before_server_start(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_main, "admit_python_runtime", lambda: None)
    monkeypatch.setattr(runtime_main, "load_runtime_settings_from_environment", object)
    monkeypatch.setattr(
        runtime_application,
        "compose_runtime_application",
        lambda _: runtime_application.RuntimeCompositionRejection(
            "runtime_dependencies_unavailable", ("runtime_configuration",)
        ),
    )
    monkeypatch.setattr(RuntimeServer, "run", lambda _: pytest.fail("server must not start"))

    assert runtime_main.main() == 2
    assert capsys.readouterr().err == (
        '{"code":"runtime_dependencies_unavailable",'
        '"unavailableDependencies":["runtime_configuration"]}\n'
    )


def test_executable_rejects_an_unsupported_interpreter_before_loading_settings(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_main,
        "admit_python_runtime",
        lambda: UnsupportedPythonRuntime("PyPy", "3.13.15", "CPython", ("3.13.15",)),
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_main,
        "load_runtime_settings_from_environment",
        lambda: pytest.fail("settings must not load on an unsupported interpreter"),
    )

    assert runtime_main.main() == 2

    assert capsys.readouterr().err == (
        '{"code":"unsupported_python_runtime","actualImplementation":"PyPy",'
        '"actualVersion":"3.13.15","actualBuildVariant":"gil-enabled",'
        '"supportedImplementation":"CPython","supportedVersions":["3.13.15"],'
        '"supportedBuildVariant":"gil-enabled"}\n'
    )


def test_executable_uses_one_hardened_bounded_server_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = object()

    def withdraw_startup() -> None:
        raise AssertionError("no signal was delivered")

    servers: list[RuntimeServer] = []
    order: list[str] = []

    def run(server: RuntimeServer) -> None:
        order.append("run")
        servers.append(server)

    projection = SimpleNamespace(
        bind_host="127.0.0.1",
        bind_port=8080,
        shutdown_timeout_seconds=30,
    )
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_main, "admit_python_runtime", lambda: None)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runtime_main, "load_runtime_settings_from_environment", object)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        runtime_application,
        "compose_runtime_application",
        lambda _: SimpleNamespace(app=app, settings=projection, withdraw_startup=withdraw_startup),
    )
    monkeypatch.setattr(RuntimeServer, "run", run)
    monkeypatch.setattr(
        runtime_main, "configure_runtime_server_logging", lambda: order.append("logging")
    )

    assert runtime_main.main() == 0
    assert order == ["logging", "run"]

    (server,) = servers
    assert server.config.app is app
    assert server._withdraw_startup is withdraw_startup
    expected = {
        "host": "127.0.0.1",
        "port": 8080,
        "access_log": False,
        "log_config": None,
        "proxy_headers": False,
        "forwarded_allow_ips": "",
        "limit_concurrency": runtime_main.UVICORN_MAX_CONCURRENT_REQUESTS,
        "timeout_graceful_shutdown": 15,
    }
    assert {name: getattr(server.config, name) for name in expected} == expected


@pytest.fixture
def returned_signals() -> Iterator[list[int]]:
    """Record a returned SIGTERM instead of ending pytest; keep Python's own SIGINT behaviour."""
    returned: list[int] = []
    previous = {
        signal.SIGTERM: signal.signal(signal.SIGTERM, lambda number, _: returned.append(number)),
        signal.SIGINT: signal.signal(signal.SIGINT, signal.default_int_handler),
    }
    try:
        yield returned
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@pytest.mark.parametrize("phase", ["startup", "serving"])
@pytest.mark.parametrize(
    ("number", "expected"),
    [(signal.SIGTERM, [signal.SIGTERM]), (signal.SIGINT, [])],
    ids=["terminate", "interrupt"],
)
def test_executable_returns_a_termination_to_the_process_and_absorbs_an_interrupt(
    phase: str,
    number: signal.Signals,
    expected: list[int],
    returned_signals: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    serve = RuntimeServer.main_loop

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if phase == "startup":
            signal.raise_signal(number)
        events.append("started")
        yield
        events.append("drained")

    async def main_loop(server: RuntimeServer) -> None:
        events.append("serving")
        signal.raise_signal(number)
        await serve(server)

    projection = SimpleNamespace(bind_host="127.0.0.1", bind_port=0, shutdown_timeout_seconds=5)
    monkeypatch.setattr(runtime_main, "admit_python_runtime", lambda: None)
    monkeypatch.setattr(runtime_main, "load_runtime_settings_from_environment", object)
    monkeypatch.setattr(runtime_main, "configure_runtime_server_logging", lambda: None)
    monkeypatch.setattr(
        runtime_application,
        "compose_runtime_application",
        lambda _: SimpleNamespace(
            app=FastAPI(lifespan=lifespan), settings=projection, withdraw_startup=None
        ),
    )
    monkeypatch.setattr(RuntimeServer, "main_loop", main_loop)

    try:
        status = runtime_main.main()
    except KeyboardInterrupt:
        pytest.fail("the interrupt escaped the executable")

    assert status == 0
    assert returned_signals == expected
    assert events == ["started", *(["serving"] if phase == "serving" else []), "drained"]

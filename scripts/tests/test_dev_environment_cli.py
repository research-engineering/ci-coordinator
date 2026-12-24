from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from scripts.dev_environment import cli, task
from scripts.dev_environment.cli import run
from scripts.dev_environment.compose import ComposeProject
from scripts.dev_environment.diagnostics import Diagnostic, Remedy
from scripts.dev_environment.identity import derive_instance_identity
from scripts.dev_environment.lifecycle import (
    InstanceMutationLease,
    instance_operation_lock,
    operation_paths,
)
from scripts.dev_environment.private_files import PrivateLockBusy
from scripts.dev_environment.secrets import admit_instance_state, ensure_instance_state
from scripts.dev_environment.watch_session import owned_watch_session
from scripts.tests.test_dev_environment_lifecycle import PRIVATE_OUTPUT, StandInDocker


def test_main_forwards_the_explicit_ci_coordinator_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    def capture_run(argv: object, **kwargs: object) -> int:
        observed["argv"] = argv
        observed.update(kwargs)
        return 0

    monkeypatch.setenv(
        "CI_COORDINATOR_OUTBOUND_PROXY_URL",
        "http://proxy.example.test:3128",
    )
    monkeypatch.setattr(cli, "run", capture_run)

    assert cli.main(["status"]) == 0
    assert observed["argv"] == ["status"]
    assert observed["environment"] is os.environ


def test_prepare_persists_the_explicit_outbound_proxy_from_the_public_cli_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_home = tmp_path.parent / f"{tmp_path.name}-user-state"
    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(ComposeProject, "validate", lambda _self: None)

    status = run(
        ["prepare"],
        repo_root=tmp_path,
        stdout=stdout,
        stderr=stderr,
        state_home=state_home,
        environment={"CI_COORDINATOR_OUTBOUND_PROXY_URL": "http://proxy.example.test:3128/"},
    )

    identity = derive_instance_identity(tmp_path, state_home=state_home)
    assert status == 0
    assert stderr.getvalue() == ""
    assert admit_instance_state(identity)["CI_COORDINATOR_OUTBOUND_PROXY_URL"] == (
        "http://proxy.example.test:3128"
    )


def test_missing_state_failure_is_stable_and_secret_free(tmp_path: Path) -> None:
    stdout = io.StringIO()
    stderr = io.StringIO()

    status = run(
        ["down"],
        repo_root=tmp_path,
        stdout=stdout,
        stderr=stderr,
        state_home=tmp_path.parent / f"{tmp_path.name}-user-state",
    )

    assert status == 2
    assert stdout.getvalue() == ""
    failure = json.loads(stderr.getvalue())
    assert failure["code"] == "development_environment_unavailable"
    assert failure["diagnostic"]["reason"] == "missing_state"


def test_invalid_state_failure_does_not_emit_existing_secret(tmp_path: Path) -> None:
    state_home = tmp_path.parent / f"{tmp_path.name}-user-state"
    identity = derive_instance_identity(tmp_path, state_home=state_home)
    ensure_instance_state(identity)
    token = (identity.secrets_directory / "break-glass-bearer-token").read_text(encoding="utf-8")
    identity.metadata_path.write_text("{}\n", encoding="utf-8")
    identity.metadata_path.chmod(0o600)
    stdout = io.StringIO()
    stderr = io.StringIO()

    status = run(
        ["status"],
        repo_root=tmp_path,
        stdout=stdout,
        stderr=stderr,
        state_home=state_home,
    )

    assert status == 2
    assert token not in stdout.getvalue()
    assert token not in stderr.getvalue()


@pytest.mark.parametrize("failure,expected", [("attach", 2), ("interrupt", 130), ("none", 0)])
def test_debug_session_restores_ordinary_mode_after_each_handled_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, expected: int
) -> None:
    from scripts.dev_environment.compose import ComposeError, LocalEndpoints
    from scripts.dev_environment.debug import DebugEndpoint

    state_home = tmp_path.parent / f"{tmp_path.name}-state"
    identity = derive_instance_identity(tmp_path, state_home=state_home)
    ensure_instance_state(identity)
    events: list[str] = []

    class Debugger:
        def __init__(self, project: object, *, operation_lease: InstanceMutationLease) -> None:
            assert operation_lease.root_digest == identity.root_digest
            assert len(operation_lease.inherited_fds) == 1
            os.fstat(operation_lease.inherited_fds[0])

        def start(self) -> DebugEndpoint:
            events.append("start")
            return DebugEndpoint(
                "127.0.0.1",
                45678,
                "a" * 64,
                "awaiting_debugger",
                {"connect": {"host": "127.0.0.1", "port": 45678}},
            )

        def wait_ready(self, *, timeout_seconds: float) -> DebugEndpoint:
            assert timeout_seconds == 3
            if failure == "attach":
                raise ComposeError("sensitive adapter output")
            if failure == "interrupt":
                raise KeyboardInterrupt
            return DebugEndpoint("127.0.0.1", 45678, "a" * 64, "ready", {})

        def restore(self) -> LocalEndpoints:
            events.append("restore")
            return LocalEndpoints(
                "http://127.0.0.1:1", "http://127.0.0.1:2", "postgresql://127.0.0.1:3"
            )

    class SessionWait:
        def wait(self, timeout: float) -> None:
            assert timeout == 4
            events.append("session")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(cli, "BackendDebugger", Debugger)
    monkeypatch.setattr("scripts.dev_environment.cli.threading.Event", SessionWait)
    out, error = io.StringIO(), io.StringIO()
    assert (
        run(
            ["debug-backend", "--attach-timeout", "3", "--session-timeout", "4"],
            repo_root=tmp_path,
            state_home=state_home,
            stdout=out,
            stderr=error,
        )
        == expected
    )
    assert events[0] == "start" and events[-1] == "restore"
    messages = [json.loads(line) for line in out.getvalue().splitlines()]
    assert messages[0]["state"] == "awaiting_debugger"
    assert messages[-1]["state"] == "restored"
    assert "sensitive adapter output" not in out.getvalue() + error.getvalue()


def test_foreign_metadata_reports_ownership_without_echoing_its_contents(tmp_path: Path) -> None:
    state_home = tmp_path.parent / f"{tmp_path.name}-state"
    identity = derive_instance_identity(tmp_path, state_home=state_home)
    ensure_instance_state(identity)
    metadata = json.loads(identity.metadata_path.read_text())
    metadata["repositoryRoot"] = "/foreign/private-customer-root"
    identity.metadata_path.write_text(json.dumps(metadata))
    identity.metadata_path.chmod(0o600)
    out, error = io.StringIO(), io.StringIO()
    assert run(["status"], repo_root=tmp_path, state_home=state_home, stdout=out, stderr=error) == 2
    assert out.getvalue() == ""
    assert json.loads(error.getvalue())["diagnostic"]["reason"] == "foreign_state"
    assert "private-customer-root" not in error.getvalue()


def _task_failure(root: Path, state_home: Path, operation: str) -> tuple[str, str, str]:
    reports = []
    for output_format in ("json", "human"):
        out, error = io.StringIO(), io.StringIO()
        arguments = [f"dev:{operation}", "--format", output_format]
        status = task.run(
            arguments, repo_root=root, state_home=state_home, stdout=out, stderr=error
        )
        assert status == 2
        reports.append(error.getvalue())
    diagnostic = json.loads(reports[0])["diagnostic"]
    return diagnostic["reason"], diagnostic["remedy"], reports[1]


def _failure(root: Path, state_home: Path, operation: str) -> tuple[str, str, str]:
    reports = []
    for output_format in ("json", "human"):
        out, error = io.StringIO(), io.StringIO()
        arguments = [operation, "--format", output_format]
        assert run(arguments, repo_root=root, state_home=state_home, stdout=out, stderr=error) == 2
        reports.append(error.getvalue())
    diagnostic = json.loads(reports[0])["diagnostic"]
    return diagnostic["reason"], diagnostic["remedy"], reports[1]


@pytest.mark.parametrize("report", [_failure, _task_failure], ids=["command", "task"])
def test_an_unusable_state_home_names_the_setting_that_selects_it(
    tmp_path: Path, report: Callable[[Path, Path, str], tuple[str, str, str]]
) -> None:
    reason, remedy, human = report(tmp_path, tmp_path / ".private", "up")

    assert (reason, remedy) == ("invalid_argument", "choose_state_home")
    assert "CI_COORDINATOR_DEV_STATE_HOME" in human
    assert str(tmp_path) not in human
    assert list(tmp_path.iterdir()) == []


def test_a_busy_instance_offers_to_stop_a_watch_only_when_one_exists(tmp_path: Path) -> None:
    root, state_home = tmp_path / "worktree", tmp_path / "state"
    root.mkdir()
    identity = derive_instance_identity(root, state_home=state_home)
    ensure_instance_state(identity)

    with instance_operation_lock(identity):
        reason, remedy, human = _failure(root, state_home, "down")
        assert (reason, remedy) == ("operation_busy", "wait_for_operation")
        assert "--stop-watch" not in human
    with owned_watch_session(identity):
        reason, remedy, human = _failure(root, state_home, "down")
        assert (reason, remedy) == ("operation_busy", "stop_watch")
        assert "--stop-watch" in human


@pytest.mark.parametrize(
    "reported,kept",
    [(remedy.value, remedy.value) for remedy in Remedy] + [("unknown", "stop_watch")],
)
def test_a_forwarded_failure_keeps_only_a_known_remedy(reported: str, kept: str) -> None:
    value = {"reason": "operation_busy", "remedy": reported}

    diagnostic = Diagnostic.from_projection(value, "dev:down", "operation")

    assert diagnostic.projection()["remedy"] == kept


def test_an_unsafe_lock_file_is_invalid_state_and_not_an_argument_error(tmp_path: Path) -> None:
    root, state_home = tmp_path / "worktree", tmp_path / "state"
    root.mkdir()
    identity = derive_instance_identity(root, state_home=state_home)
    ensure_instance_state(identity)
    with instance_operation_lock(identity):
        pass
    operation_paths(identity).mutation.chmod(0o644)

    reason, remedy, _human = _failure(root, state_home, "down")

    assert (reason, remedy) == ("invalid_state", "inspect_state")
    # A busy private lock is also a private-file error, but the instance is sound.
    assert cli._reason(PrivateLockBusy("busy")) == "operation_busy"


@pytest.mark.parametrize(
    "operation,plan,reason,command,status",
    [
        (
            "up",
            {"fail": {"compose build": 17}},
            "provider_command_failed",
            "Docker Compose build",
            17,
        ),
        ("up", {"fail": {"compose up": 1}}, "provider_command_failed", "Docker Compose up", 1),
        (
            "up",
            {"fail": {"compose config": 15}},
            "provider_command_failed",
            "Docker Compose config",
            15,
        ),
        ("down", {"fail": {"network": 4}}, "provider_command_failed", "Docker network", 4),
        (
            "status",
            {"fail": {"compose ps": 15}},
            "provider_command_failed",
            "Docker Compose ps",
            15,
        ),
        ("open", {"stopped": True}, "service_unavailable", None, None),
        ("smoke", {"stopped": True}, "service_unavailable", None, None),
        ("up", {"daemon": False}, "provider_unavailable", None, None),
        ("status", {"daemon": False}, "provider_unavailable", None, None),
        ("up", None, "provider_unavailable", None, None),
    ],
    ids=[
        "failed-build",
        "failed-start",
        "invalid-model",
        "failed-query",
        "failed-status",
        "open-stopped-stack",
        "smoke-stopped-stack",
        "stopped-daemon",
        "status-stopped-daemon",
        "missing-docker",
    ],
)
def test_a_failed_provider_step_is_distinct_from_an_unavailable_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    plan: dict[str, Any] | None,
    reason: str,
    command: str | None,
    status: int | None,
) -> None:
    root = tmp_path / "worktree"
    root.mkdir()
    identity = derive_instance_identity(root, state_home=tmp_path / "state")
    ensure_instance_state(identity)
    docker = StandInDocker(tmp_path / "tools", identity)
    if plan is None:
        monkeypatch.setenv("PATH", str(tmp_path / "missing"))
    else:
        docker.plan(**plan)
        monkeypatch.setenv("PATH", str(docker.directory))

    def report(output_format: str) -> str:
        out, error = io.StringIO(), io.StringIO()
        arguments = [operation, "--format", output_format]
        assert (
            run(arguments, repo_root=root, state_home=tmp_path / "state", stdout=out, stderr=error)
            == 2
        )
        assert PRIVATE_OUTPUT not in out.getvalue() + error.getvalue()
        return error.getvalue()

    diagnostic = json.loads(report("json"))["diagnostic"]
    assert diagnostic["reason"] == reason
    assert diagnostic["operation"] == operation
    assert diagnostic["retryable"] is (reason != "provider_command_failed")
    human = report("human")
    if command is None:
        assert "failedCommand" not in diagnostic
        assert human.startswith(f"{operation}: {reason}\n")
    else:
        assert diagnostic["failedCommand"] == {"name": command, "exitStatus": status}
        assert human.startswith(f"{operation}: {reason} ({command}, exit status {status})\n")
        assert "Docker daemon" not in human

from __future__ import annotations

import io
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest
from scripts.dev_environment import cli
from scripts.dev_environment.compose import (
    CommandResult,
    ComposeError,
    ComposeProject,
    ServiceStatus,
)
from scripts.dev_environment.diagnostics import FailedCommand, Reason
from scripts.dev_environment.identity import InstanceIdentity, derive_instance_identity
from scripts.dev_environment.lifecycle import instance_operation_lock
from scripts.dev_environment.observation import observe
from scripts.dev_environment.secrets import ensure_instance_state


class ObservationProject(ComposeProject):
    def __init__(
        self,
        identity: InstanceIdentity,
        *,
        changing: bool = False,
        unavailable: bool = False,
        stopped: bool = False,
        unhealthy: bool = False,
        endpoint_failure: Reason | None = None,
    ) -> None:
        self.identity = identity
        self.changing = changing
        self.unavailable = unavailable
        self.stopped = stopped
        self.unhealthy = unhealthy
        self.endpoint_failure = endpoint_failure
        self.calls = 0
        self.budgets = 0

    @contextmanager
    def observation_budget(self, seconds: float = 30) -> Iterator[None]:
        self.budgets += 1
        yield

    def diagnostic_status(self) -> tuple[ServiceStatus, ...]:
        self.calls += 1
        if self.unavailable:
            raise ComposeError("sensitive-provider-output", reason=Reason.PROVIDER_UNAVAILABLE)
        return tuple(
            ServiceStatus(
                name,
                "exited" if self.stopped and name == "backend" else "running",
                "unhealthy" if self.unhealthy else "healthy",
                1 if self.stopped else 0,
                "a" * 64,
            )
            for name in ("backend", "frontend", "postgres")
        )

    def observation_signature(self, statuses: object) -> tuple[tuple[object, ...], ...]:
        return ((self.calls if self.changing else 1,),)

    def endpoint(self, service: str) -> str:
        if service == "backend" and self.endpoint_failure is not None:
            raise ComposeError("sensitive-provider-output", reason=self.endpoint_failure)
        return {
            "backend": "http://127.0.0.1:41001",
            "frontend": "http://127.0.0.1:41002",
            "postgres": "postgresql://127.0.0.1:41003",
        }[service]


@pytest.fixture
def identity(tmp_path: Path) -> InstanceIdentity:
    return derive_instance_identity(tmp_path, state_home=tmp_path.parent / f"{tmp_path.name}-state")


def test_complete_unhealthy_observation_does_not_claim_readiness(
    identity: InstanceIdentity,
) -> None:
    result = observe(identity, ObservationProject(identity, unhealthy=True))
    payload = json.loads(json.dumps(result.payload))
    assert result.reason is None
    assert payload["state"] == "observed"
    assert payload["observation"]["completeness"] == "complete"
    assert payload["services"][0]["health"] == "unhealthy"


def test_stopped_service_retains_other_endpoints_and_exit_code(
    identity: InstanceIdentity,
) -> None:
    project = ObservationProject(identity, stopped=True)
    result = observe(identity, project)
    payload = json.loads(json.dumps(result.payload))
    assert result.reason == Reason.PARTIAL_OBSERVATION
    assert "api" not in payload["endpoints"]
    assert payload["endpoints"]["ui"] == "http://127.0.0.1:41002"
    assert payload["services"][0]["exitCode"] == 1
    assert project.calls == 2


def test_changing_observation_retries_once_under_one_budget(
    identity: InstanceIdentity,
) -> None:
    project = ObservationProject(identity, changing=True)
    result = observe(identity, project)
    payload = json.loads(json.dumps(result.payload))
    assert result.reason == Reason.STALE_OBSERVATION
    assert payload["observation"]["consistency"] == "changing"
    assert project.calls == 4
    assert project.budgets == 1


def test_partial_port_failure_retains_status_without_provider_output(
    identity: InstanceIdentity,
) -> None:
    result = observe(
        identity, ObservationProject(identity, endpoint_failure=Reason.PROVIDER_TIMEOUT)
    )
    payload = json.loads(json.dumps(result.payload))
    assert result.reason == Reason.PARTIAL_OBSERVATION
    assert payload["services"]
    assert "sensitive-provider-output" not in json.dumps(result.payload)
    assert payload["observation"]["reasons"] == [
        {"service": "backend", "reason": "provider_timeout"}
    ]


def test_foreign_ownership_does_not_become_a_partial_success(
    identity: InstanceIdentity,
) -> None:
    with pytest.raises(ComposeError) as caught:
        observe(
            identity,
            ObservationProject(identity, endpoint_failure=Reason.FOREIGN_STATE),
        )
    assert caught.value.reason == Reason.FOREIGN_STATE


_CONTAINERS = {
    "backend": ("a" * 64, "running", 0),
    "frontend": ("b" * 64, "running", 0),
    "migrate": ("c" * 64, "exited", 3),
    "postgres": ("d" * 64, "running", 0),
}
_PORTS = {"backend": 41001, "frontend": 41002, "postgres": 41003}
type Containers = Mapping[str, tuple[str, str, int]]
type Fault = Callable[[str, int], str | None]


class DockerRunner:
    """Answer provider commands; a fault sees the operation and the service lists read so far.

    Each service list comes from the next element of `lists`; the last one repeats.
    """

    def __init__(
        self, identity: InstanceIdentity, fault: Fault, lists: Sequence[Containers] = (_CONTAINERS,)
    ) -> None:
        self.identity = identity
        self.fault = fault
        self.containers = lists
        self.lists = 0

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: float | None,
    ) -> CommandResult:
        args = tuple(argv)
        operation = (
            "resources"
            if "--filter" in args
            else "running"
            if "--quiet" in args
            else next(name for name in ("version", "inspect", "port", "ps") if name in args)
        )
        self.lists += operation == "ps"
        fault = self.fault(operation, self.lists)
        if fault == "timeout":
            raise ComposeError("provider timed out", reason=Reason.PROVIDER_TIMEOUT)
        if fault == "failed":
            return CommandResult(1, "private-provider-output")
        if operation == "inspect":
            root = "f" * 64 if fault == "foreign" else self.identity.root_digest
            return CommandResult(0, f"{self.identity.project_name}|{root}|2026-09-08T12:00:00Z\n")
        if operation == "port":
            return CommandResult(0, f"127.0.0.1:{_PORTS[args[-2]]}\n")
        if operation == "ps":
            records = [
                {
                    "ID": container_id,
                    "Service": service,
                    "State": state,
                    "Health": "",
                    "ExitCode": exit_code,
                }
                for service, (container_id, state, exit_code) in self.containers[
                    min(self.lists, len(self.containers)) - 1
                ].items()
            ]
            return CommandResult(0, json.dumps(records))
        return CommandResult(0)


def _docker_project(
    identity: InstanceIdentity, fault: Fault, lists: Sequence[Containers] = (_CONTAINERS,)
) -> tuple[ComposeProject, DockerRunner]:
    runner = DockerRunner(identity, fault, lists)
    environment = {"CI_COORDINATOR_DEV_ROOT_DIGEST": identity.root_digest}
    return ComposeProject(identity, environment, runner=runner), runner


@pytest.mark.parametrize(
    "fault,consistency,reason,lists",
    [
        (lambda _operation, _lists: None, "stable", None, 2),
        (
            lambda operation, lists: "failed" if (operation, lists) == ("inspect", 1) else None,
            "stable",
            None,
            3,
        ),
        (
            lambda operation, lists: "failed" if (operation, lists) == ("inspect", 2) else None,
            "stable",
            None,
            4,
        ),
        (
            lambda operation, _lists: "failed" if operation == "inspect" else None,
            "changing",
            Reason.STALE_OBSERVATION,
            2,
        ),
        (
            lambda operation, lists: (
                "failed" if operation == "inspect" and lists % 2 == 0 else None
            ),
            "changing",
            Reason.STALE_OBSERVATION,
            4,
        ),
        (
            lambda _operation, lists: "failed" if lists >= 2 else None,
            "changing",
            Reason.PROVIDER_UNAVAILABLE,
            2,
        ),
        (
            lambda _operation, lists: "timeout" if lists >= 2 else None,
            "changing",
            Reason.PROVIDER_TIMEOUT,
            2,
        ),
    ],
    ids=[
        "steady",
        "container-replaced-before-endpoints",
        "container-replaced-after-endpoints",
        "containers-keep-changing-before-endpoints",
        "containers-keep-changing-after-endpoints",
        "daemon-stops",
        "provider-times-out",
    ],
)
def test_provider_interruption_retains_the_services_already_observed(
    identity: InstanceIdentity,
    fault: Fault,
    consistency: str,
    reason: Reason | None,
    lists: int,
) -> None:
    project, runner = _docker_project(identity, fault)
    result = observe(identity, project)
    payload = json.loads(json.dumps(result.payload))

    assert result.reason == reason
    assert payload["state"] == "observed"
    assert {item["service"]: item["exitCode"] for item in payload["services"]} == {
        "backend": 0,
        "frontend": 0,
        "migrate": 3,
        "postgres": 0,
    }
    assert payload["endpoints"] == {
        "api": "http://127.0.0.1:41001",
        "ui": "http://127.0.0.1:41002",
        "postgres": "postgresql://127.0.0.1:41003",
    }
    assert payload["observation"]["consistency"] == consistency
    assert payload["observation"]["reasons"] == (
        [] if reason is None else [{"reason": reason.value}]
    )
    assert "private-provider-output" not in json.dumps(payload)
    assert runner.lists == lists


_MIGRATING: Containers = {**_CONTAINERS, "migrate": ("c" * 64, "running", 0)}
_ENDPOINTS = {
    "api": "http://127.0.0.1:41001",
    "ui": "http://127.0.0.1:41002",
    "postgres": "postgresql://127.0.0.1:41003",
}


@pytest.mark.parametrize(
    "containers,fault,endpoints,reasons",
    [
        (
            [
                {name: _MIGRATING[name] for name in ("migrate", "postgres")},
                {name: _CONTAINERS[name] for name in ("backend", "migrate", "postgres")},
            ],
            lambda operation, _lists: "failed" if operation == "inspect" else None,
            {"api", "postgres"},
            [
                {"service": "frontend", "reason": "service_unavailable"},
                {"reason": "stale_observation"},
            ],
        ),
        (
            [_MIGRATING, _CONTAINERS, _MIGRATING, _CONTAINERS],
            lambda _operation, _lists: None,
            {"api", "ui", "postgres"},
            [{"reason": "stale_observation"}],
        ),
        (
            [_MIGRATING, _CONTAINERS],
            lambda operation, lists: "failed" if lists >= 2 and operation != "ps" else None,
            {"api", "ui", "postgres"},
            [{"reason": "provider_unavailable"}],
        ),
        (
            [
                _MIGRATING,
                _MIGRATING,
                {
                    **_CONTAINERS,
                    "backend": ("e" * 64, "running", 0),
                    "frontend": ("b" * 64, "exited", 137),
                },
            ],
            lambda operation, lists: (
                "failed"
                if (operation, lists) == ("inspect", 2) or (lists >= 3 and operation != "ps")
                else None
            ),
            {"postgres"},
            [
                {"service": "backend", "reason": "provider_command_failed"},
                {"service": "frontend", "reason": "service_unavailable"},
                {"reason": "provider_unavailable"},
            ],
        ),
        (
            [_MIGRATING, _MIGRATING, _CONTAINERS],
            lambda operation, lists: (
                "failed"
                if (operation == "inspect" and lists in {2, 4})
                or (operation == "port" and lists >= 3)
                else None
            ),
            set(),
            [
                {"service": "backend", "reason": "service_unavailable"},
                {"service": "frontend", "reason": "service_unavailable"},
                {"service": "postgres", "reason": "service_unavailable"},
                {"reason": "stale_observation"},
            ],
        ),
    ],
    ids=[
        "second-pass-interrupted-before-endpoints",
        "changed-at-the-last-read",
        "daemon-stops-after-a-newer-list",
        "daemon-stops-after-replacement",
        "services-stop-after-the-newest-list",
    ],
)
def test_unsettled_observation_reports_the_newest_service_list(
    identity: InstanceIdentity,
    containers: Sequence[Containers],
    fault: Fault,
    endpoints: set[str],
    reasons: list[dict[str, str]],
) -> None:
    project, _runner = _docker_project(identity, fault, containers)
    payload = json.loads(json.dumps(observe(identity, project).payload))

    assert {item["service"]: (item["state"], item["exitCode"]) for item in payload["services"]} == {
        service: (state, exit_code)
        for service, (_container_id, state, exit_code) in containers[-1].items()
    }
    assert payload["endpoints"] == {name: _ENDPOINTS[name] for name in endpoints}
    assert payload["observation"]["consistency"] == "changing"
    assert payload["observation"]["reasons"] == reasons


def test_stable_observation_does_not_borrow_an_endpoint_from_a_changed_pass(
    identity: InstanceIdentity,
) -> None:
    project, _runner = _docker_project(
        identity,
        lambda operation, lists: "timeout" if (operation, lists) == ("port", 3) else None,
        [_MIGRATING, _CONTAINERS],
    )
    result = observe(identity, project)
    payload = json.loads(json.dumps(result.payload))

    assert result.reason == Reason.PARTIAL_OBSERVATION
    assert payload["observation"]["consistency"] == "stable"
    assert payload["endpoints"] == {}
    assert payload["observation"]["reasons"] == [
        {"service": service, "reason": "provider_timeout"}
        for service in ("backend", "frontend", "postgres")
    ]


@pytest.mark.parametrize(
    "fault,reason,failed_command",
    [
        (lambda _operation, _lists: "failed", Reason.PROVIDER_UNAVAILABLE, None),
        (
            lambda operation, _lists: "failed" if operation == "ps" else None,
            Reason.PROVIDER_COMMAND_FAILED,
            FailedCommand("Docker Compose ps", 1),
        ),
    ],
    ids=["daemon-stopped", "command-failed"],
)
def test_provider_failure_before_any_service_list_is_unavailable(
    identity: InstanceIdentity,
    fault: Fault,
    reason: Reason,
    failed_command: FailedCommand | None,
) -> None:
    project, _runner = _docker_project(identity, fault)
    result = observe(identity, project)

    assert (result.reason, result.failed_command) == (reason, failed_command)
    assert result.payload["state"] == "unavailable"
    assert result.payload["services"] == [] and result.payload["endpoints"] == {}


def test_foreign_container_in_the_final_pass_does_not_retain_a_partial_observation(
    identity: InstanceIdentity,
) -> None:
    project, _runner = _docker_project(
        identity,
        lambda operation, lists: "foreign" if (operation, lists) == ("inspect", 2) else None,
    )
    with pytest.raises(ComposeError) as caught:
        observe(identity, project)
    assert caught.value.reason == Reason.FOREIGN_STATE


def test_status_is_available_while_an_owned_mutation_lock_is_held(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensure_instance_state(identity)
    project = ObservationProject(identity)
    monkeypatch.setattr(cli, "_project", lambda *_args, **_kwargs: project)
    out, error = io.StringIO(), io.StringIO()
    with instance_operation_lock(identity):
        result = cli.run(
            ["status"],
            repo_root=identity.repo_root,
            state_home=identity.state_home,
            stdout=out,
            stderr=error,
        )
    assert result == 0
    assert json.loads(out.getvalue())["observation"]["consistency"] == "stable"
    assert error.getvalue() == ""


@pytest.mark.parametrize(
    "unavailable,expected",
    [(False, "partial_observation"), (True, "provider_unavailable")],
)
def test_status_partial_projection_and_diagnostic_are_on_separate_streams(
    identity: InstanceIdentity,
    monkeypatch: pytest.MonkeyPatch,
    unavailable: bool,
    expected: str,
) -> None:
    project = ObservationProject(identity, unavailable=unavailable, stopped=True)
    monkeypatch.setattr(cli, "_project", lambda *_args, **_kwargs: project)
    out, error = io.StringIO(), io.StringIO()
    result = cli.run(
        ["status"],
        repo_root=identity.repo_root,
        state_home=identity.state_home,
        stdout=out,
        stderr=error,
    )
    assert result == 2
    assert json.loads(out.getvalue())["rootDigest"] == identity.root_digest
    assert json.loads(error.getvalue())["diagnostic"]["reason"] == expected
    assert "sensitive-provider-output" not in out.getvalue() + error.getvalue()


def test_missing_status_has_identity_without_creating_state(
    identity: InstanceIdentity,
) -> None:
    out, error = io.StringIO(), io.StringIO()
    result = cli.run(
        ["status", "--format", "json"],
        repo_root=identity.repo_root,
        state_home=identity.state_home,
        stdout=out,
        stderr=error,
    )
    assert result == 2
    assert json.loads(out.getvalue())["state"] == "missing"
    assert json.loads(error.getvalue())["diagnostic"]["reason"] == "missing_state"
    assert not identity.state_directory.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["logs", "--tail", "10001"],
        ["logs", "--tail", "-1"],
        ["logs", "--service", "secret-value"],
        ["down", "--follow"],
        ["status", "--stop-watch"],
    ],
)
def test_invalid_selection_fails_before_provider_or_instance_admission(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    def reject(*_args: object, **_kwargs: object) -> None:
        pytest.fail("invalid arguments reached provider admission")

    monkeypatch.setattr(cli, "_project", reject)
    out, error = io.StringIO(), io.StringIO()
    result = cli.run(
        arguments,
        repo_root=identity.repo_root,
        state_home=identity.state_home,
        stdout=out,
        stderr=error,
    )
    assert result == 2
    assert json.loads(error.getvalue())["diagnostic"]["reason"] == "invalid_argument"
    assert "secret-value" not in error.getvalue()
    assert not identity.state_directory.exists()

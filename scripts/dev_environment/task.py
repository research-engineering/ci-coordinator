from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import asdict
from pathlib import Path
from typing import TextIO, cast

from scripts.bounded_process import (
    CommandFailureKind,
    InteractiveResult,
    run_interactive,
    spawn,
)
from scripts.dev_environment.diagnostics import (
    Diagnostic,
    OutputFormat,
    Reason,
    Remedy,
    write_diagnostic,
    write_json,
)
from scripts.dev_environment.environment import (
    MANAGED_PROCESS_ARGUMENT,
    DependencyScope,
    EnvironmentError,
    admit_dependencies,
    current_managed_process,
    dependency_lease,
    managed_dependency_context,
    managed_process_invocation,
    managed_task_process_scope,
    prepare_dependencies,
)
from scripts.dev_environment.identity import (
    InstanceIdentity,
    StateHomeError,
    derive_instance_identity,
)
from scripts.dev_environment.lifecycle import (
    OperationBlocked,
    OperationBusy,
    TerminationRequest,
    sigterm_guard,
)
from scripts.dev_environment.watch_session import CancelResult, cancel_watch
from scripts.diagram_process import DiagramCancellation, cancellation_signals
from scripts.quality_plan import (
    MANAGED_DEPENDENCY_ARGUMENT,
    QualityPlanUsageError,
    select_quality_plan,
)

_INSTALL_SCOPES: dict[str, tuple[DependencyScope, ...]] = {
    "install": ("backend", "frontend"),
    "install:backend": ("backend",),
    "install:frontend": ("frontend",),
}
_INSTANCE_OPERATIONS = frozenset(
    {"prepare", "up", "status", "smoke", "logs", "watch", "down", "reset", "open", "debug-backend"}
)
_BROWSER_SCRIPTS = frozenset(
    {"dev:demo", "browser:prepare", "browser:ui", "browser:debug", "browser:record"}
)
_PLAYWRIGHT = ("--filter", "@ci-coordinator/operator-ui", "exec", "playwright")
_QUALITY_TASKS = frozenset({"check", "check:portable"})
_API_TASKS = frozenset({"test:api", "test:api:deep"})
_KNOWN_TASKS = (
    frozenset(_INSTALL_SCOPES)
    | _BROWSER_SCRIPTS
    | _QUALITY_TASKS
    | _API_TASKS
    | {"browser:install", "dev:doctor", "toolchain:check"}
    | {f"dev:{operation}" for operation in _INSTANCE_OPERATIONS}
)


def run(
    argv: Sequence[str],
    *,
    repo_root: Path,
    stdout: TextIO,
    stderr: TextIO,
    state_home: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> int:
    output_format: OutputFormat = "json"
    task_name = "task"
    cancellation: CancelResult | None = None
    managed_cancellation: DiagramCancellation | None = None
    try:
        if not argv or argv[0] not in _KNOWN_TASKS:
            raise EnvironmentError(Reason.INVALID_ARGUMENT)
        task_name = argv[0]
        arguments = list(argv[1:])
        output_format, arguments = _extract_format(arguments)
        if any(
            value == private or value.startswith(private + "=")
            for value in arguments
            for private in (MANAGED_PROCESS_ARGUMENT, MANAGED_DEPENDENCY_ARGUMENT)
        ):
            raise EnvironmentError(Reason.INVALID_ARGUMENT)
        stop_watch = "--stop-watch" in arguments
        if stop_watch:
            if task_name not in {"dev:down", "dev:reset"} or arguments != ["--stop-watch"]:
                raise EnvironmentError(Reason.INVALID_ARGUMENT)
            arguments = []
        selection = None
        if task_name in _QUALITY_TASKS:
            quality_arguments = (
                *(["portable"] if task_name == "check:portable" else []),
                *arguments,
            )
            try:
                selection = select_quality_plan(quality_arguments, repo_root)
            except QualityPlanUsageError as error:
                raise EnvironmentError(Reason.INVALID_ARGUMENT) from error
            except (OSError, RuntimeError, TypeError, ValueError) as error:
                stderr.write(str(error) + "\n")
                return 1
        source = os.environ if environment is None else environment
        identity = derive_instance_identity(repo_root, state_home=state_home, environment=source)
        with ExitStack() as signal_scope:
            if selection is None:
                signal_scope.enter_context(sigterm_guard())
            else:
                managed_cancellation = signal_scope.enter_context(cancellation_signals())
            if task_name in _INSTALL_SCOPES:
                if arguments:
                    raise EnvironmentError(Reason.INVALID_ARGUMENT)
                scopes = _INSTALL_SCOPES[task_name]
                prepare_dependencies(identity, scopes, environment=source)
                if output_format == "json":
                    write_json(stdout, {"schemaVersion": 1, "prepared": list(scopes)})
                else:
                    stdout.write("Prepared locked dependencies: " + ", ".join(scopes) + "\n")
                return 0
            if stop_watch:
                cancellation = cancel_watch(identity)
                if cancellation.state != "quiescent":
                    raise EnvironmentError(Reason.WATCH_BLOCKED)
            child_environment = _child_environment(identity, source)
            if task_name == "dev:doctor":
                return _doctor(identity, arguments, output_format, child_environment)
            with dependency_lease(
                identity, exclusive=selection is not None and bool(selection.write_scopes)
            ) as descriptor:
                for scope in _scopes(task_name):
                    admit_dependencies(identity, scope)
                if task_name == "browser:install":
                    status = _install_browser_packages(
                        identity, arguments, child_environment, descriptor
                    )
                    if status != 0:
                        return status
                command, child_arguments = _command(identity, task_name, arguments, output_format)
                if selection is not None:
                    child_arguments = (
                        *child_arguments,
                        MANAGED_DEPENDENCY_ARGUMENT,
                        managed_dependency_context(identity, descriptor, selection.sha256),
                    )
                if cancellation is not None:
                    return _after_cancellation(
                        command,
                        child_arguments,
                        identity,
                        child_environment,
                        descriptor,
                        task_name,
                        cancellation,
                        output_format,
                        stdout,
                        stderr,
                    )
                if task_name in _API_TASKS and current_managed_process() is not None:
                    with managed_process_invocation(
                        child_arguments, timeout_seconds=None, graceful_seconds=30
                    ) as invocation:
                        result = run_interactive(
                            command,
                            invocation.arguments,
                            cwd=identity.repo_root,
                            env=child_environment,
                            inherited_fds=tuple(
                                dict.fromkeys((descriptor, *invocation.inherited_fds))
                            ),
                            timeout_seconds=None,
                            graceful_seconds=30,
                            cancellation_fd=invocation.cancellation_fd,
                        )
                elif selection is None:
                    result = run_interactive(
                        command,
                        child_arguments,
                        cwd=identity.repo_root,
                        env=child_environment,
                        inherited_fds=(descriptor,),
                        timeout_seconds=None,
                        graceful_seconds=420 if task_name == "dev:debug-backend" else 30,
                    )
                else:
                    if managed_cancellation is None:
                        raise EnvironmentError(Reason.INVALID_STATE)
                    with (
                        managed_task_process_scope(
                            identity, descriptor, selection.sha256, managed_cancellation
                        ),
                        managed_process_invocation(
                            child_arguments, timeout_seconds=None, graceful_seconds=30
                        ) as invocation,
                    ):
                        result = run_interactive(
                            command,
                            invocation.arguments,
                            cwd=identity.repo_root,
                            env=child_environment,
                            inherited_fds=tuple(
                                dict.fromkeys((descriptor, *invocation.inherited_fds))
                            ),
                            timeout_seconds=None,
                            graceful_seconds=30,
                            stop_requested=(
                                None
                                if managed_cancellation is None
                                else managed_cancellation.requested
                            ),
                            cancellation_fd=invocation.cancellation_fd,
                        )
                if managed_cancellation is not None and managed_cancellation.requested():
                    return managed_cancellation.exit_code(1)
                status = _completed_status(result)
                return (
                    status
                    if managed_cancellation is None
                    else managed_cancellation.exit_code(status)
                )
    except (EnvironmentError, OperationBusy, OperationBlocked, OSError, ValueError) as error:
        reason = _reason(error)
        if cancellation is not None:
            _write_cancellation(stdout, cancellation, output_format, performed=False)
        remedy = error.remedy if isinstance(error, EnvironmentError) else None
        if isinstance(error, StateHomeError):
            remedy = Remedy.CHOOSE_STATE_HOME
        write_diagnostic(
            stderr, Diagnostic(reason, task_name, "preparation", remedy=remedy), output_format
        )
        return 2
    except KeyboardInterrupt:
        return 130
    except TerminationRequest as error:
        return 128 + error.signal_number


def _command(
    identity: InstanceIdentity,
    task_name: str,
    arguments: Sequence[str],
    output_format: OutputFormat,
) -> tuple[str, tuple[str, ...]]:
    python = str(identity.repo_root / "backend/.venv/bin/python")
    if task_name in _API_TASKS:
        return python, (
            "-m",
            "scripts.api_contract_campaign",
            "deep" if task_name.endswith(":deep") else "fast",
            *arguments,
        )
    if task_name == "toolchain:check":
        return python, (
            "-m",
            "scripts.dev_environment.toolchain",
            "--format",
            output_format,
            *arguments,
        )
    if task_name in _QUALITY_TASKS:
        return python, (
            "-m",
            "scripts.quality_plan",
            *(["portable"] if task_name == "check:portable" else []),
            *arguments,
        )
    if task_name == "browser:install":
        return "pnpm", (*_PLAYWRIGHT, "install", "chromium", *arguments)
    if task_name in _BROWSER_SCRIPTS:
        return "pnpm", ("--dir", "frontend", "run", task_name, *arguments)
    return python, (
        "-m",
        "scripts.dev_environment",
        task_name.removeprefix("dev:"),
        "--format",
        output_format,
        *arguments,
    )


def _install_browser_packages(
    identity: InstanceIdentity,
    arguments: Sequence[str],
    environment: Mapping[str, str],
    descriptor: int,
) -> int:
    """Install system packages in the caller's session, not a supervised one.

    sudo reads its password from the controlling terminal, which a new session lacks.
    """
    selection = [value for value in arguments if value == "--dry-run" or value[:1] != "-"]
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed provider argv
            ["pnpm", *_PLAYWRIGHT, "install-deps", "chromium", *selection],  # noqa: S607
            cwd=identity.repo_root,
            env=dict(environment),
            pass_fds=(descriptor,),
        )
    except OSError as error:
        raise EnvironmentError(Reason.UNSUPPORTED_TOOL) from error
    try:
        returncode = process.wait()
    except BaseException:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        raise
    return returncode if returncode >= 0 else 128 - returncode


def _scopes(task_name: str) -> tuple[DependencyScope, ...]:
    if task_name in _QUALITY_TASKS or task_name == "browser:install":
        return "backend", "frontend"
    if task_name in _BROWSER_SCRIPTS:
        return ("frontend",)
    return ("backend",)


def _doctor(
    identity: InstanceIdentity,
    arguments: Sequence[str],
    output_format: OutputFormat,
    environment: Mapping[str, str],
) -> int:
    if not (identity.repo_root / "backend/.venv").exists():
        return _bare_doctor(identity, arguments, output_format, environment)
    try:
        with dependency_lease(identity) as descriptor:
            prefix: tuple[str, ...]
            try:
                admit_dependencies(identity, "backend")
            except EnvironmentError:
                python = sys.executable
                prefix = ("-S",)
            else:
                python = str(identity.repo_root / "backend/.venv/bin/python")
                prefix = ()
            result = run_interactive(
                python,
                (
                    *prefix,
                    "-m",
                    "scripts.dev_environment",
                    "doctor",
                    "--format",
                    output_format,
                    *arguments,
                ),
                cwd=identity.repo_root,
                env=environment,
                inherited_fds=(descriptor,),
                timeout_seconds=60,
            )
    except EnvironmentError as error:
        if error.reason != Reason.PREPARATION_IN_PROGRESS:
            raise
        return _bare_doctor(identity, arguments, output_format, environment)
    return _completed_status(result)


def _bare_doctor(
    identity: InstanceIdentity,
    arguments: Sequence[str],
    output_format: OutputFormat,
    environment: Mapping[str, str],
) -> int:
    return _completed_status(
        run_interactive(
            sys.executable,
            (
                "-S",
                "-m",
                "scripts.dev_environment",
                "doctor",
                "--format",
                output_format,
                *arguments,
            ),
            cwd=identity.repo_root,
            env=environment,
            timeout_seconds=60,
        )
    )


def _completed_status(result: InteractiveResult) -> int:
    if (
        result.failure_kind == "timeout"
        or not result.process_group_quiescent
        or result.returncode is None
        or result.failure_kind not in {None, "signal"}
        or (result.failure_kind == "signal" and result.returncode >= 0)
        or result.escalated
        or not result.started
    ):
        raise EnvironmentError(_incomplete_command(result.failure_kind))
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def _incomplete_command(failure: CommandFailureKind | None) -> Reason:
    if failure == "timeout":
        return Reason.PROVIDER_TIMEOUT
    return Reason.UNSUPPORTED_TOOL if failure == "spawn" else Reason.PROVIDER_COMMAND_FAILED


def _after_cancellation(
    command: str,
    arguments: tuple[str, ...],
    identity: InstanceIdentity,
    environment: Mapping[str, str],
    descriptor: int,
    task_name: str,
    cancellation: CancelResult,
    output_format: OutputFormat,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    _, raw_arguments = _extract_format(arguments)
    result = spawn(
        command,
        (*raw_arguments, "--format", "json"),
        cwd=identity.repo_root,
        env=environment,
        inherited_fds=(descriptor,),
        max_buffer=1_048_576,
        timeout_seconds=180,
    )
    payload: dict[str, object] = {}
    if result.stdout:
        try:
            value = json.loads(result.stdout)
            if isinstance(value, dict):
                payload = value
        except ValueError:
            pass
    payload["watchCancellation"] = asdict(cancellation)
    if result.status == 0 and result.error is None:
        payload["operationPerformed"] = True
        if output_format == "json":
            write_json(stdout, payload)
        else:
            _write_cancellation(stdout, cancellation, output_format, performed=True)
        return 0
    if output_format == "json":
        write_json(stdout, payload)
    else:
        _write_cancellation(stdout, cancellation, output_format, performed=None)
    diagnostic = Diagnostic(_incomplete_command(result.failure_kind), task_name, "operation")
    if result.error is None:
        with suppress(ValueError, KeyError, TypeError, AttributeError):
            diagnostic = Diagnostic.from_projection(
                json.loads(result.stderr)["diagnostic"], task_name, "operation"
            )
    write_diagnostic(stderr, diagnostic, output_format)
    return 2


def _write_cancellation(
    stdout: TextIO,
    cancellation: CancelResult,
    output_format: OutputFormat,
    *,
    performed: bool | None,
) -> None:
    if output_format == "json":
        value: dict[str, object] = {"watchCancellation": asdict(cancellation)}
        if performed is not None:
            value["operationPerformed"] = performed
        write_json(stdout, value)
    else:
        stdout.write(f"Watch cancellation: {cancellation.state} ({cancellation.reason}).\n")
        if performed is not None:
            stdout.write(
                "Requested operation completed.\n"
                if performed
                else "Requested operation was not performed.\n"
            )


def _extract_format(arguments: Sequence[str]) -> tuple[OutputFormat, list[str]]:
    output_format: OutputFormat = "json"
    remaining: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--format":
            index += 1
            if index >= len(arguments) or arguments[index] not in {"json", "human"}:
                raise EnvironmentError(Reason.INVALID_ARGUMENT)
            output_format = cast(OutputFormat, arguments[index])
        elif argument.startswith("--format="):
            value = argument.removeprefix("--format=")
            if value not in {"json", "human"}:
                raise EnvironmentError(Reason.INVALID_ARGUMENT)
            output_format = cast(OutputFormat, value)
        else:
            remaining.append(argument)
        index += 1
    return output_format, remaining


def _child_environment(identity: InstanceIdentity, source: Mapping[str, str]) -> dict[str, str]:
    environment = dict(source)
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        environment.pop(key, None)
    environment["CI_COORDINATOR_DEV_STATE_HOME"] = str(identity.state_home)
    environment["MISE_AUTO_INSTALL"] = "false"
    return environment


def _reason(error: Exception) -> Reason:
    if isinstance(error, EnvironmentError):
        return error.reason
    if isinstance(error, OperationBusy):
        return Reason.OPERATION_BUSY
    if isinstance(error, OperationBlocked):
        return Reason.WATCH_BLOCKED
    if isinstance(error, StateHomeError):
        return Reason.INVALID_ARGUMENT
    return Reason.INVALID_STATE


def main(argv: Sequence[str] | None = None) -> int:
    return run(
        sys.argv[1:] if argv is None else argv,
        repo_root=Path(__file__).resolve().parents[2],
        stdout=sys.stdout,
        stderr=sys.stderr,
        environment=os.environ,
    )


if __name__ == "__main__":
    raise SystemExit(main())

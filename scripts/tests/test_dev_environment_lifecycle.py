from __future__ import annotations

import io
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest
from scripts.dev_environment import cli
from scripts.dev_environment.environment import dependency_lease
from scripts.dev_environment.identity import InstanceIdentity, derive_instance_identity
from scripts.dev_environment.lifecycle import (
    OperationBlocked,
    OperationBusy,
    TerminationRequest,
    instance_operation_lock,
    sigterm_guard,
)
from scripts.dev_environment.secrets import ensure_instance_state

PRIVATE_OUTPUT = "private-provider-output"
_PROGRAM = """#!{python}
import json, signal, sys, time
from pathlib import Path

home = Path(__file__).resolve().parent
plan = json.loads((home / "plan.json").read_text())
arguments = sys.argv[1:]
names = "version config build stop up down port watch logs ps network volume inspect".split()
label = next(name for name in names if name in arguments)
if arguments[0] == "compose":
    label = "compose " + label


def note(event):
    with (home / "events").open("a") as log:
        log.write(event + " " + label + "\\n")


def stop(_number, _frame):
    note("stopped")
    raise SystemExit(130)


signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
signal.signal(signal.SIGTERM, stop)
note("began")
signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGTERM])
status = plan["fail"].get(label, 0)
if not plan["daemon"] and label != "compose version":
    status = 1
if status:
    print({private!r})
    print({private!r}, file=sys.stderr)
    raise SystemExit(status)
deadline = time.monotonic() + 30
while label in plan["hold"] and not (home / "release").exists() and time.monotonic() < deadline:
    if plan["report"]:
        print({private!r}, flush=True)
    time.sleep(0.02)
if label == "compose version":
    print("5.3.0")
elif label == "compose port":
    if plan["stopped"]:
        raise SystemExit(1)
    print("127.0.0.1:4" + arguments[-1])
elif label == "compose ps" and "--quiet" in arguments:
    print("" if plan["stopped"] else "a" * 64)
elif label == "compose ps":
    services = [] if plan["stopped"] else ["backend", "frontend", "postgres"]
    running = {{"ID": "a" * 64, "State": "running", "Health": "healthy", "ExitCode": 0}}
    print(json.dumps([dict(running, Service=service) for service in services]))
elif label == "inspect":
    print(*{labels!r}, "2026-09-08T12:00:00Z", sep="|")
note("ended")
"""


class StandInDocker:
    """A controlled `docker` executable; it proves no Docker behaviour.

    It answers the lifecycle commands; `hold` keeps the named ones running until release
    and `report` lets a held one write progress to its standard output.
    """

    def __init__(self, directory: Path, identity: InstanceIdentity) -> None:
        directory.mkdir()
        self.directory = directory
        self.plan()
        tool = directory / "docker"
        tool.write_text(
            _PROGRAM.format(
                python=sys.executable,
                private=PRIVATE_OUTPUT,
                labels=(identity.project_name, identity.root_digest),
            )
        )
        tool.chmod(0o700)

    def plan(
        self,
        *,
        daemon: bool = True,
        stopped: bool = False,
        fail: Mapping[str, int] | None = None,
        hold: Sequence[str] = (),
        report: bool = False,
    ) -> None:
        (self.directory / "plan.json").write_text(
            json.dumps(
                {
                    "daemon": daemon,
                    "stopped": stopped,
                    "fail": dict(fail or {}),
                    "hold": list(hold),
                    "report": report,
                }
            )
        )

    def release(self) -> None:
        (self.directory / "release").touch()

    def events(self) -> list[str]:
        log = self.directory / "events"
        return log.read_text().splitlines() if log.exists() else []


_SOURCE_ROOT = Path(__file__).resolve().parents[2]
_CLI = """
import sys
from pathlib import Path
root, state, *arguments = sys.argv[1:]
from scripts.dev_environment.cli import run
raise SystemExit(run(arguments, repo_root=Path(root), state_home=Path(state),
    stdout=sys.stdout, stderr=sys.stderr))
"""


def test_operation_lock_rejects_a_conflict_and_survives_reset_boundary(
    tmp_path: Path,
) -> None:
    state_home = tmp_path.parent / f"{tmp_path.name}-state"
    identity = derive_instance_identity(tmp_path, state_home=state_home)
    first_entered = threading.Event()
    release_first = threading.Event()

    def hold_first() -> None:
        with instance_operation_lock(identity):
            first_entered.set()
            assert release_first.wait(timeout=5)

    def reject_second() -> None:
        with (
            pytest.raises(OperationBusy, match="operation_busy"),
            instance_operation_lock(identity),
        ):
            pytest.fail("a conflicting mutation was admitted")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(hold_first)
        try:
            assert first_entered.wait(timeout=5)
            executor.submit(reject_second).result(timeout=2)
        finally:
            release_first.set()
        first.result(timeout=5)

    with instance_operation_lock(identity):
        pass

    lock_path = state_home / "operation-locks" / f"{identity.project_name}.lock"
    assert lock_path.is_file()
    assert not lock_path.is_relative_to(identity.state_directory)


def test_operation_locks_do_not_serialize_different_worktrees(tmp_path: Path) -> None:
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    state_home = tmp_path / "state"
    first = derive_instance_identity(first_root, state_home=state_home)
    second = derive_instance_identity(second_root, state_home=state_home)
    with instance_operation_lock(first), instance_operation_lock(second):
        assert first.project_name != second.project_name


def test_mutation_lease_exposes_only_the_current_context_descriptor(tmp_path: Path) -> None:
    identity = derive_instance_identity(
        tmp_path, state_home=tmp_path.parent / f"{tmp_path.name}-state"
    )
    with instance_operation_lock(identity) as lease:
        assert lease.root_digest == identity.root_digest
        assert len(lease.inherited_fds) == 1
        descriptor = lease.inherited_fds[0]
        os.fstat(descriptor)
        with pytest.raises(OperationBusy), instance_operation_lock(identity):
            pytest.fail("exposing the lease released the existing owner")
    with pytest.raises(OperationBlocked):
        _ = lease.inherited_fds
    with pytest.raises(OSError):
        os.fstat(descriptor)


@pytest.fixture
def prepared(tmp_path: Path) -> tuple[InstanceIdentity, StandInDocker]:
    root = tmp_path / "worktree"
    root.mkdir()
    identity = derive_instance_identity(root, state_home=tmp_path / "state")
    ensure_instance_state(identity)
    return identity, StandInDocker(tmp_path / "tools", identity)


@contextmanager
def _controller(
    identity: InstanceIdentity, docker: StandInDocker, operation: str
) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _CLI,
            str(identity.repo_root),
            str(identity.state_home),
            operation,
        ],
        cwd=_SOURCE_ROOT,
        env={**os.environ, "PATH": str(docker.directory)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        docker.release()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def _await(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "the expected lifecycle state was not reached"
        time.sleep(0.02)


@pytest.mark.parametrize(
    "operation,provider",
    [
        ("up", "compose build"),
        ("up", "compose stop"),
        ("up", "compose up"),
        ("watch", "compose up"),
        ("down", "compose down"),
        ("reset", "compose down"),
    ],
)
def test_a_provider_child_keeps_the_mutation_lock_after_its_controller_dies(
    prepared: tuple[InstanceIdentity, StandInDocker],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    provider: str,
) -> None:
    identity, docker = prepared
    docker.plan(hold=[provider])
    monkeypatch.setenv("PATH", str(docker.directory))
    with _controller(identity, docker, operation) as process:
        _await(lambda: f"began {provider}" in docker.events())
        process.kill()
        process.wait(timeout=5)
        stderr = io.StringIO()

        status = cli.run(
            ["reset"],
            repo_root=identity.repo_root,
            state_home=identity.state_home,
            stdout=io.StringIO(),
            stderr=stderr,
        )

        assert status == 2
        assert json.loads(stderr.getvalue())["diagnostic"]["reason"] == "operation_busy"
        assert docker.events()[-1] == f"began {provider}"
        docker.release()
        with instance_operation_lock(identity, timeout_seconds=10):
            assert docker.events()[-1] == f"ended {provider}"


_TERMINAL_CLI = (
    """
import os, signal, sys, threading
from pathlib import Path
source, tools, terminal = sys.argv.pop(1), Path(sys.argv.pop(1)), int(sys.argv.pop(1))
sys.path[:0] = [source, source + "/backend/src"]
if terminal >= 0:
    os.login_tty(terminal)
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
from scripts.dev_environment import cli, compose, debug, logs


def note(event):
    with (tools / "events").open("a") as log:
        log.write(event + " debugger\\n")


class Debugger:
    def __init__(self, project, *, operation_lease):
        pass

    def start(self):
        note("began")
        return debug.DebugEndpoint("127.0.0.1", 45678, "a" * 64, "awaiting_debugger", {})

    def wait_ready(self, *, timeout_seconds):
        threading.Event().wait(30)

    def restore(self):
        note("stopped")
        return compose.LocalEndpoints("api", "ui", "postgres")


cli.BackendDebugger = Debugger
# A silent followed stream; the reader protocol has its own tests.
logs.log_reader_invocation = lambda invocation: invocation
"""
    + _CLI
)
_TERMINAL_TASK = """
import os, signal, sys
from pathlib import Path
source, _tools, terminal, root, state, operation = sys.argv[1:]
os.login_tty(int(terminal))
signal.signal(signal.SIGHUP, signal.SIG_DFL)
sys.path.insert(0, source)
from scripts.dev_environment import task
task.admit_dependencies = lambda *_: None
task._command = lambda *_: (sys.executable,
    ("-c", os.environ["TERMINAL_CLI"], source, _tools, "-1", root, state, operation))
raise SystemExit(task.run(["dev:" + operation], repo_root=Path(root), state_home=Path(state),
    stdout=sys.stdout, stderr=sys.stderr))
"""


@pytest.mark.parametrize("hangup", [True, False], ids=["closed-terminal", "sigterm"])
@pytest.mark.parametrize(
    "program,operation,owned",
    [
        (_TERMINAL_CLI, "up", "compose up"),
        (_TERMINAL_CLI, "watch", "compose watch"),
        (_TERMINAL_CLI, "debug-backend", "debugger"),
        (_TERMINAL_TASK, "watch", "compose watch"),
        (_TERMINAL_TASK, "debug-backend", "debugger"),
        (_TERMINAL_TASK, "logs", "logs"),
    ],
    ids=["up", "watch", "debug", "task-watch", "task-debug", "task-logs"],
)
def test_a_closed_terminal_ends_an_operation_like_sigterm(
    prepared: tuple[InstanceIdentity, StandInDocker],
    program: str,
    operation: str,
    owned: str,
    hangup: bool,
) -> None:
    identity, docker = prepared
    docker.plan(hold=[owned])
    controller, terminal = os.openpty()
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                program,
                str(_SOURCE_ROOT),
                str(docker.directory),
                str(terminal),
                str(identity.repo_root),
                str(identity.state_home),
                operation,
            ],
            env={**os.environ, "PATH": str(docker.directory), "TERMINAL_CLI": _TERMINAL_CLI},
            pass_fds=(terminal,),
        )
        os.close(terminal)
        terminal = -1

        def running() -> bool:
            assert process is not None and process.poll() is None
            return f"began {owned}" in docker.events()

        _await(running)
        if hangup:
            os.close(controller)
            controller = -1
        else:
            process.terminate()

        def exited() -> bool:
            # An exiting session leader can wait until its terminal output is read.
            if controller >= 0 and select.select([controller], [], [], 0)[0]:
                with suppress(OSError):
                    os.read(controller, 4096)
            assert process is not None
            return process.poll() is not None

        _await(exited)
        events = docker.events()
        # A captured startup is killed; every supervised owner is asked to stop.
        started = events.count(f"began {owned}")
        assert events.count(f"stopped {owned}") == (0 if operation == "up" else started)
        assert f"ended {owned}" not in events
        # No hidden owner is left, and no fence blocks the next command.
        with (
            instance_operation_lock(identity),
            dependency_lease(identity, exclusive=True),
        ):
            pass
    finally:
        docker.release()
        for descriptor in (controller, terminal):
            if descriptor >= 0:
                os.close(descriptor)
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("ignored", [False, True], ids=["terminal", "nohup"])
def test_termination_guard_respects_an_inherited_ignored_hangup(ignored: bool) -> None:
    inherited: signal.Handlers = signal.SIG_IGN if ignored else signal.SIG_DFL
    previous = signal.signal(signal.SIGHUP, inherited)
    try:
        expected = signal.SIGTERM if ignored else signal.SIGHUP
        with pytest.raises(TerminationRequest) as caught, sigterm_guard():
            # The default disposition would end the test process itself.
            assert signal.getsignal(signal.SIGHUP) is not signal.SIG_DFL
            signal.raise_signal(signal.SIGHUP)
            signal.raise_signal(signal.SIGTERM)
        assert caught.value.signal_number == expected
        assert signal.getsignal(signal.SIGHUP) is inherited
    finally:
        signal.signal(signal.SIGHUP, previous)

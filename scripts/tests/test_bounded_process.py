from __future__ import annotations

import contextlib
import errno
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import FrameType
from typing import Any, Literal, cast

import pytest
from process_timeout_support import descendant_timeout_probe
from scripts import bounded_process, diagram_process
from scripts.bounded_process import (
    DecodeErrors,
    ResidualProcessGroupPolicy,
    StopPredicate,
    spawn,
)
from scripts.dev_environment.environment import borrow_managed_process
from scripts.tests.test_dev_environment_dependencies import (
    dependency_identity_fixture,
    managed_entry_context,
)


@pytest.mark.parametrize("parent_only", [False, True], ids=["group-kill", "parent-only-mutant"])
def test_spawn_terminates_the_owned_process_group_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_only: bool
) -> None:
    with descendant_timeout_probe(monkeypatch, bounded_process, parent_only=parent_only) as (
        parent,
        survived,
    ):
        result = spawn(
            sys.executable,
            ("-c", parent),
            cwd=tmp_path,
            max_buffer=1024,
            timeout_seconds=0.1,
        )
        assert result.status is None
        assert result.error is not None and "timed out" in result.error
        assert result.failure_kind == "timeout"
        assert result.timed_out
        assert survived() is parent_only


def test_spawn_bounds_combined_stdout_and_stderr(tmp_path: Path) -> None:
    result = spawn(
        sys.executable,
        (
            "-c",
            "import os, time; os.write(1, b'x' * 700); os.write(2, b'y' * 700); time.sleep(5)",
        ),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result.status is None
    assert result.error is not None and "output exceeded 1024 bytes" in result.error
    assert result.failure_kind == "output-limit"
    assert len(result.stdout.encode()) + len(result.stderr.encode()) == 1024


def test_spawn_projects_exact_environment_and_stdin(tmp_path: Path) -> None:
    result = spawn(
        sys.executable,
        (
            "-c",
            (
                "import os, sys; "
                "sys.stdout.write(os.getenv('HIDDEN', 'absent') + ':' + "
                "os.environ['VISIBLE'] + ':' + sys.stdin.read())"
            ),
        ),
        cwd=tmp_path,
        env={"VISIBLE": "present"},
        input_text="payload",
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result == result.__class__(
        status=0,
        stdout="absent:present:payload",
        stderr="",
        process_group_quiescent=True,
    )


def test_spawn_preserves_nonzero_status(tmp_path: Path) -> None:
    result = spawn(
        sys.executable,
        ("-c", "raise SystemExit(7)"),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result.status == 7
    assert result.error is None


def test_spawn_rejects_residual_descendants_after_direct_child_exit(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "residual-survived"
    descendant = (
        "import time; from pathlib import Path; "
        f"time.sleep(0.5); Path({str(marker)!r}).write_text('survived')"
    )
    parent = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {descendant!r}])"

    result = spawn(
        sys.executable,
        ("-c", parent),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
    )
    time.sleep(0.6)

    assert result.status is None
    assert result.error is not None and "residual descendants" in result.error
    assert result.failure_kind == "residual-descendant"
    assert not marker.exists()


def test_spawn_preserves_the_default_reject_termination_grace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = tmp_path / "residual-ready"
    descendant = (
        "import signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(ready)!r}).write_text('ready'); time.sleep(5)"
    )
    parent = (
        "import subprocess, sys, time; from pathlib import Path; "
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL); "
        f"ready = Path({str(ready)!r}); "
        "\nwhile not ready.exists(): time.sleep(0.01)"
    )
    real_signal = bounded_process._signal_process_group
    observed_signals: list[tuple[signal.Signals, float]] = []

    def recording_signal(
        process_group_id: int,
        process_signal: signal.Signals,
    ) -> bool:
        observed_signals.append((process_signal, time.monotonic()))
        return real_signal(process_group_id, process_signal)

    monkeypatch.setattr(bounded_process, "_signal_process_group", recording_signal)

    result = spawn(
        sys.executable,
        ("-c", parent),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=3,
    )

    term_at = next(at for observed, at in observed_signals if observed == signal.SIGTERM)
    kill_at = next(at for observed, at in observed_signals if observed == signal.SIGKILL)
    assert result.status is None
    assert result.error is not None and "residual descendants" in result.error
    assert 0.95 <= kill_at - term_at <= 1.5


def test_termination_schedule_has_two_independent_one_second_intervals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_signals: list[signal.Signals] = []

    def recording_signal(
        _process_group_id: int,
        process_signal: signal.Signals,
    ) -> bool:
        observed_signals.append(process_signal)
        return True

    monkeypatch.setattr(bounded_process, "_signal_process_group", recording_signal)

    schedule = bounded_process._Termination(None, None)
    force_kill_at, hard_stop_at = bounded_process._begin_termination(
        123, 10.0, termination=schedule
    )
    assert bounded_process._begin_termination(123, 20.0, termination=schedule) == (11.0, 12.0)

    assert observed_signals == [signal.SIGTERM]
    assert force_kill_at == 11.0
    assert hard_stop_at == 12.0


@pytest.mark.parametrize("exit_status", [0, 7])
@pytest.mark.parametrize("transient_liveness_miss", [False, True])
def test_spawn_terminates_an_explicitly_disposable_residual_process_group(
    tmp_path: Path,
    exit_status: int,
    transient_liveness_miss: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "disposable-residual-survived"
    descendant = (
        "import time; from pathlib import Path; "
        f"time.sleep(10); Path({str(marker)!r}).write_text('survived')"
    )
    parent = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}]); "
        f"raise SystemExit({exit_status})"
    )
    if transient_liveness_miss:
        real_liveness_probe = bounded_process._is_process_group_alive
        probe_count = 0

        def liveness_probe_with_one_miss(process_group_id: int) -> bool:
            nonlocal probe_count
            probe_count += 1
            return False if probe_count == 1 else real_liveness_probe(process_group_id)

        monkeypatch.setattr(
            bounded_process,
            "_is_process_group_alive",
            liveness_probe_with_one_miss,
        )
    result = spawn(
        sys.executable,
        ("-c", parent),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
        residual_process_group_policy="terminate",
    )

    assert result.status == exit_status
    assert result.error is None
    assert result.failure_kind is None
    if transient_liveness_miss:
        assert probe_count >= 2
    assert not marker.exists()


def test_spawn_admits_descendants_that_quiesce_immediately_after_parent_exit(
    tmp_path: Path,
) -> None:
    descendant = "import time; time.sleep(0.05)"
    parent = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {descendant!r}])"

    result = spawn(
        sys.executable,
        ("-c", parent),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result.status == 0
    assert result.error is None


def test_spawn_applies_timeout_to_post_exit_process_group_drain(tmp_path: Path) -> None:
    descendant = "import time; time.sleep(5)"
    parent = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {descendant!r}])"

    started = time.monotonic()
    result = spawn(
        sys.executable,
        ("-c", parent),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=0.05,
    )

    assert result.status is None
    assert result.error is not None and "timed out" in result.error
    assert result.failure_kind == "timeout"
    assert time.monotonic() - started < 1.0


def test_spawn_bounds_post_deadline_termination_grace_without_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeout_seconds = 0.4
    descendant = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(5)"
    )
    parent = (
        "import subprocess, sys; "
        f"child = subprocess.Popen([sys.executable, '-c', {descendant!r}], "
        "stdout=subprocess.PIPE, text=True); "
        "assert child.stdout is not None; child.stdout.readline()"
    )
    real_begin_termination = bounded_process._begin_termination
    termination_starts: list[float] = []

    def recording_begin_termination(
        process_group_id: int,
        now: float,
        *,
        graceful_seconds: float = 1,
        termination: bounded_process._Termination,
    ) -> tuple[float, float]:
        termination_starts.append(now)
        return real_begin_termination(
            process_group_id, now, graceful_seconds=graceful_seconds, termination=termination
        )

    monkeypatch.setattr(
        bounded_process,
        "_begin_termination",
        recording_begin_termination,
    )

    started = time.monotonic()
    result = spawn(
        sys.executable,
        ("-c", parent),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=timeout_seconds,
        residual_process_group_policy="terminate",
    )
    elapsed = time.monotonic() - started

    assert result.status is None
    assert result.error is not None and "timed out" in result.error
    assert len(termination_starts) == 1
    assert timeout_seconds <= elapsed < timeout_seconds + 2.5


def test_spawn_rechecks_timeout_after_lifecycle_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_monotonic = time.monotonic
    clock_offset = 0.0
    probe_calls = 0

    def shifted_monotonic() -> float:
        return real_monotonic() + clock_offset

    def deadline_crossing_quiescence(_process_group_id: int) -> bool:
        nonlocal clock_offset, probe_calls
        probe_calls += 1
        clock_offset = 10.0
        return False

    monkeypatch.setattr(time, "monotonic", shifted_monotonic)
    monkeypatch.setattr(
        bounded_process,
        "_is_process_group_alive",
        deadline_crossing_quiescence,
    )

    result = spawn(
        sys.executable,
        ("-c", "pass"),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=5,
    )

    assert probe_calls >= 1
    assert result.status is None
    assert result.error is not None and "timed out" in result.error


@pytest.mark.parametrize(
    ("max_buffer", "timeout_seconds", "message"),
    [
        (0, 1.0, "max_buffer"),
        (1, 0.0, "timeout_seconds"),
        (1, float("inf"), "timeout_seconds"),
    ],
)
def test_spawn_rejects_unbounded_requests(
    tmp_path: Path,
    max_buffer: int,
    timeout_seconds: float,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        spawn(
            sys.executable,
            ("-c", "pass"),
            cwd=tmp_path,
            max_buffer=max_buffer,
            timeout_seconds=timeout_seconds,
        )


def test_spawn_reports_start_failure_without_leaking_arguments(tmp_path: Path) -> None:
    missing = tmp_path / "missing-executable"
    sensitive_argument = "opaque-probe-value"

    result = spawn(
        str(missing),
        (sensitive_argument,),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result.status is None
    assert result.error is not None and "ENOENT" in result.error
    assert result.failure_kind == "spawn"
    assert sensitive_argument not in result.error


def test_spawn_does_not_inherit_environment_when_exact_env_is_supplied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HIDDEN", "secret")

    result = spawn(
        sys.executable,
        ("-c", "import os; print(os.getenv('HIDDEN', 'absent'))"),
        cwd=tmp_path,
        env={},
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result.stdout == "absent\n"
    assert result.status == 0


def test_spawn_uses_devnull_when_stdin_is_not_declared() -> None:
    # The test runner has no input of its own, so the caller must own an open one.
    caller = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts.bounded_process import spawn\n"
        "child = ('-c', 'import sys; print(repr(sys.stdin.read()))')\n"
        "result = spawn(sys.executable, child, cwd=Path.cwd(), max_buffer=1024,"
        " timeout_seconds=20)\n"
        "print(result.status, result.stdout.strip(), repr(sys.stdin.read()))\n"
    )

    completed = subprocess.run(
        (sys.executable, "-c", caller),
        cwd=Path(__file__).resolve().parents[2],
        input="caller input",
        capture_output=True,
        check=True,
        text=True,
        timeout=30,
    )

    assert completed.stdout == "0 '' 'caller input'\n"


def test_spawn_does_not_raise_subprocess_timeout_expired(tmp_path: Path) -> None:
    try:
        result = spawn(
            sys.executable,
            ("-c", "import time; time.sleep(2)"),
            cwd=tmp_path,
            max_buffer=1024,
            timeout_seconds=0.05,
        )
    except subprocess.TimeoutExpired as error:  # pragma: no cover - explicit falsifier
        pytest.fail(f"lifecycle error escaped: {error}")

    assert result.error is not None


@pytest.mark.parametrize(
    ("decode_errors", "expected"),
    (
        ("replace", "\ufffd\ufffd"),
        ("surrogateescape", "\ufffd\udcff"),
    ),
)
def test_spawn_applies_the_admitted_output_decoder(
    tmp_path: Path,
    decode_errors: DecodeErrors,
    expected: str,
) -> None:
    result = spawn(
        sys.executable,
        ("-c", "import os; os.write(1, bytes.fromhex('efbfbdff'))"),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
        decode_errors=decode_errors,
    )

    assert result.status == 0
    assert result.stdout == expected


def test_spawn_strict_decoder_rejects_invalid_utf8(tmp_path: Path) -> None:
    with pytest.raises(UnicodeDecodeError):
        spawn(
            sys.executable,
            ("-c", "import os; os.write(1, bytes.fromhex('efbfbdff'))"),
            cwd=tmp_path,
            max_buffer=1024,
            timeout_seconds=2,
            decode_errors="strict",
        )


def test_spawn_rejects_an_unadmitted_output_decoder(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="decode_errors is not admitted"):
        spawn(
            sys.executable,
            ("-c", "pass"),
            cwd=tmp_path,
            max_buffer=1024,
            timeout_seconds=2,
            decode_errors=cast(DecodeErrors, "ignore"),
        )


def test_spawn_rejects_an_unadmitted_residual_process_group_policy(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="residual_process_group_policy is not admitted"):
        spawn(
            sys.executable,
            ("-c", "pass"),
            cwd=tmp_path,
            max_buffer=1024,
            timeout_seconds=2,
            residual_process_group_policy=cast(ResidualProcessGroupPolicy, "preserve"),
        )


def test_spawn_suppresses_process_creation_when_stop_is_already_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden_spawn(*_args: object, **_kwargs: object) -> None:
        pytest.fail("process creation must be suppressed after a stop request")

    monkeypatch.setattr(subprocess, "Popen", forbidden_spawn)

    result = spawn(
        sys.executable,
        ("-c", "pass"),
        cwd=tmp_path,
        max_buffer=1024,
        stop_requested=lambda: True,
        timeout_seconds=2,
    )

    assert result.status is None
    assert result.failure_kind == "cancelled"
    assert result.timed_out is False


def test_spawn_terminates_the_owned_group_when_stop_is_observed_in_flight(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "descendant-started"
    marker = tmp_path / "cancelled-descendant-survived"
    descendant = (
        "import time; from pathlib import Path; "
        f"time.sleep(0.5); Path({str(marker)!r}).write_text('survived')"
    )
    parent = (
        "import subprocess, sys, time; from pathlib import Path; "
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}]); "
        f"Path({str(ready)!r}).write_text('ready'); "
        "time.sleep(5)"
    )

    def stop_after_spawn() -> bool:
        return ready.exists()

    result = spawn(
        sys.executable,
        ("-c", parent),
        cwd=tmp_path,
        max_buffer=1024,
        stop_requested=stop_after_spawn,
        timeout_seconds=2,
    )
    time.sleep(0.6)

    assert result.status is None
    assert result.failure_kind == "cancelled"
    assert result.timed_out is False
    assert ready.exists()
    assert not marker.exists()


def test_spawn_normalizes_direct_signal_termination(tmp_path: Path) -> None:
    result = spawn(
        sys.executable,
        ("-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result.status is None
    assert result.failure_kind == "signal"
    assert result.signal == "SIGTERM"


@pytest.mark.parametrize("status", [0, 7])
def test_spawn_does_not_unconditionally_signal_after_direct_child_reap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    observed_signals: list[signal.Signals] = []

    def record_signal(
        _process_group_id: int,
        process_signal: signal.Signals,
    ) -> bool:
        observed_signals.append(process_signal)
        return False

    monkeypatch.setattr(bounded_process, "_signal_process_group", record_signal)

    result = spawn(
        sys.executable,
        ("-c", f"raise SystemExit({status})"),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=2,
    )

    assert result.status == status
    assert observed_signals == []


def test_spawn_never_signals_a_reused_process_group_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "release"
    holder = (
        "import time; from pathlib import Path; "
        f"release = Path({str(release)!r}); deadline = time.monotonic() + 20\n"
        "while not release.exists() and time.monotonic() < deadline: time.sleep(0.01)"
    )
    # A detached descendant keeps the captured pipe after the owned group is gone.
    parent = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {holder!r}], start_new_session=True)"
    )
    real_killpg = os.killpg
    absent_since: list[float] = []
    signals: list[int] = []

    def killpg(group: int, number: int) -> None:
        if absent_since and time.monotonic() - absent_since[0] >= 0.05:
            # The operating system gave the number to an unrelated group.
            if number:
                signals.append(number)
            return
        try:
            real_killpg(group, number)
        except ProcessLookupError:
            absent_since.append(time.monotonic())
            raise

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(
        bounded_process, "_linux_process_group_has_executable_member", lambda _group: True
    )
    try:
        result = spawn(
            sys.executable,
            ("-c", parent),
            cwd=tmp_path,
            max_buffer=1024,
            timeout_seconds=1,
        )
    finally:
        release.touch()

    assert absent_since
    assert signals == []
    assert result.failure_kind == "timeout"
    assert result.process_group_quiescent is True


def test_spawn_preserves_the_first_terminal_failure_kind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_termination(
        _process_group_id: int,
        _now: float,
        *,
        graceful_seconds: float = 1,
        termination: bounded_process._Termination,
    ) -> tuple[float, float]:
        raise OSError(errno.EIO, "injected termination failure")

    monkeypatch.setattr(bounded_process, "_begin_termination", fail_termination)

    result = spawn(
        sys.executable,
        ("-c", "import time; time.sleep(5)"),
        cwd=tmp_path,
        max_buffer=1024,
        timeout_seconds=0.05,
    )

    assert result.status is None
    assert result.failure_kind == "timeout"
    assert result.timed_out
    assert result.error is not None
    assert "timed out" in result.error
    assert "secondary lifecycle error" in result.error


def test_spawn_rejects_a_noncallable_stop_predicate(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="stop_requested must be callable"):
        spawn(
            sys.executable,
            ("-c", "pass"),
            cwd=tmp_path,
            max_buffer=1024,
            stop_requested=cast(StopPredicate, object()),
            timeout_seconds=2,
        )


@pytest.mark.parametrize(
    ("target_state", "expected"),
    [("S", True), ("T", True), ("Z", False), ("X", False), ("x", False)],
)
def test_linux_process_group_admits_only_executable_members(
    tmp_path: Path,
    target_state: str,
    expected: bool,
) -> None:
    _write_proc_stat(tmp_path, pid=101, state=target_state, process_group_id=77)
    _write_proc_stat(tmp_path, pid=102, state="S", process_group_id=88)

    assert (
        bounded_process._linux_process_group_has_executable_member(
            77,
            proc_root=tmp_path,
        )
        is expected
    )


@pytest.mark.parametrize("thread_count", [0, 2])
def test_linux_process_group_fails_closed_for_nonunit_dead_thread_groups(
    tmp_path: Path,
    thread_count: int,
) -> None:
    _write_proc_stat(
        tmp_path,
        pid=101,
        state="Z",
        process_group_id=77,
        thread_count=thread_count,
    )

    assert bounded_process._linux_process_group_has_executable_member(
        77,
        proc_root=tmp_path,
    )


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs semantics")
def test_linux_process_group_retains_zombie_leader_with_live_threads() -> None:
    child = (
        "import ctypes, threading, time\n"
        "threading.Thread(target=time.sleep, args=(30,)).start()\n"
        "pthread_exit = ctypes.CDLL(None).pthread_exit\n"
        "pthread_exit.argtypes = [ctypes.c_void_p]\n"
        "pthread_exit.restype = None\n"
        "pthread_exit(None)\n"
    )
    process = subprocess.Popen(
        (sys.executable, "-c", child),
        start_new_session=True,
        pass_fds=(
            ()
            if (scope := bounded_process.current_process_scope()) is None
            else scope.inherited_fds
        ),
    )

    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            raw_stat = Path(f"/proc/{process.pid}/stat").read_bytes()
            closing_name = raw_stat.rfind(b") ")
            if closing_name >= 0 and raw_stat[closing_name + 2 :].startswith(b"Z "):
                break
            time.sleep(0.01)
        else:
            pytest.fail("thread-group leader did not enter zombie state")

        assert process.poll() is None
        assert bounded_process._linux_process_group_has_executable_member(process.pid)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=2)


@pytest.mark.parametrize("interrupt", [False, True])
def test_native_managed_group_drain_survives_interrupt_after_direct_parent_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: bool
) -> None:
    identity = dependency_identity_fixture(tmp_path)
    release = tmp_path / "release"
    descendant = (
        "import time\nfrom pathlib import Path\n"
        f"release = Path({str(release)!r})\n"
        "while not release.exists(): time.sleep(0.01)\n"
    )
    parent = f"import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {descendant!r}])\n"
    original_probe = bounded_process._is_process_group_alive
    groups: list[int] = []
    failure = KeyboardInterrupt("owned post-exit cut")

    def observe(group: int) -> bool:
        alive = original_probe(group)
        if alive and not groups:
            groups.append(group)
            if interrupt:
                raise failure
            release.touch()
            deadline = time.monotonic() + 2
            while original_probe(group):
                assert time.monotonic() < deadline, "positive descendant did not quiesce"
                time.sleep(0.01)
            return False
        return alive

    monkeypatch.setattr(bounded_process, "_is_process_group_alive", observe)
    try:
        with managed_entry_context(identity) as (context, _stop, _inherited):
            with borrow_managed_process(context):
                if interrupt:
                    with pytest.raises(KeyboardInterrupt) as caught:
                        spawn(
                            sys.executable,
                            ("-c", parent),
                            cwd=tmp_path,
                            max_buffer=4096,
                            timeout_seconds=5,
                        )
                    assert caught.value is failure
                else:
                    result = spawn(
                        sys.executable,
                        ("-c", parent),
                        cwd=tmp_path,
                        max_buffer=4096,
                        timeout_seconds=5,
                    )
                    assert result.status == 0 and result.error is None
            assert len(groups) == 1
            assert not original_probe(groups[0]), "managed interrupt left an executable descendant"
    finally:
        release.touch()
        for group in groups:
            with suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)


@pytest.mark.parametrize("interactive", [False, True], ids=["capture", "interactive"])
@pytest.mark.parametrize("cut", ["positive", "accept-term"])
def test_native_managed_handle_acceptance_latches_first_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interactive: bool, cut: str
) -> None:
    _native_capture_cut(tmp_path, monkeypatch, cut=cut, interactive=interactive)


@pytest.mark.parametrize(
    "cut",
    [
        "construct",
        "register",
        "register-term",
        "register-close",
        "close",
        "ambient-positive",
        "ambient-close",
        "ambient-close-interrupt",
        "ambient-register-close",
        "register-drain-close",
        "handler-drain-close",
        "lifecycle-close",
        "lifecycle-close-interrupt",
        "unmanaged-ambient-positive",
        "unmanaged-ambient-close",
        "unmanaged-ambient-close-interrupt",
    ],
)
def test_native_managed_capture_setup_and_close_preserve_primary_and_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    _native_capture_cut(tmp_path, monkeypatch, cut=cut, interactive=False)


@pytest.mark.parametrize(
    "cut",
    ["exit-error", "exit-term", "caught-work-term", "caught-close-term", "unrelated-exit-term"],
)
def test_native_managed_exit_transition_preserves_only_propagating_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    _native_capture_cut(tmp_path, monkeypatch, cut=cut, interactive=False)


@pytest.mark.parametrize(
    "cut", ["positive", "exit-error", "exit-term", "caught-work-term", "register-term"]
)
def test_native_interactive_exit_flush_reaches_the_existing_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    _native_capture_cut(tmp_path, monkeypatch, cut=cut, interactive=True)


def _native_capture_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cut: str, interactive: bool
) -> None:
    unmanaged = cut.startswith("unmanaged-")
    cut = cut.removeprefix("unmanaged-")
    identity = dependency_identity_fixture(tmp_path)
    ready = tmp_path / "child-ready"
    positive = cut in {
        "positive",
        "close",
        "caught-close-term",
        "ambient-close",
        "ambient-close-interrupt",
        "ambient-positive",
    }
    source = f"from pathlib import Path\nimport time\nPath({str(ready)!r}).touch()\n" + (
        "print('accepted')\n" if positive else "time.sleep(60)\n"
    )
    children: list[subprocess.Popen[bytes]] = []
    cancellation = KeyboardInterrupt("first owned TERM")
    first = cancellation if "term" in cut and cut != "exit-term" else ValueError("setup cut")
    secondary: BaseException = RuntimeError("secondary close cut")
    if cut in {"ambient-close-interrupt", "lifecycle-close-interrupt"}:
        secondary = KeyboardInterrupt("capture close interrupted")
    lifecycle = OSError("lifecycle cut")
    drain_error = RuntimeError("drain cut")
    close_attempts: list[str] = []
    capture_closing = False
    original_popen = subprocess.Popen
    original_selector = selectors.DefaultSelector
    signal_times: list[float] = []
    exit_cuts: list[BaseException] = []
    recoveries: list[str] = []
    callbacks: list[tuple[bounded_process.InteractiveResult, BaseException]] = []
    work_injected = False
    previous_profile = sys.getprofile()

    def signal_now() -> None:
        signal_times.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGTERM)
        first_received = scope._cancellation.received_at
        os.kill(os.getpid(), signal.SIGTERM)
        assert scope._cancellation.received_at == first_received

    def exit_cut(
        frame: FrameType,
        event: Literal["call", "return", "c_call", "c_return", "c_exception"],
        argument: object,
    ) -> None:
        if previous_profile is not None:
            previous_profile(frame, event, argument)
        if (
            not exit_cuts
            and cut in {"exit-error", "exit-term"}
            and event == "call"
            and frame.f_code is contextlib._GeneratorContextManager.__exit__.__code__
            and frame.f_locals.get("value") is first
        ):
            assert ready.exists() and len(children) == 1
            exit_cuts.append(first)
            if cut == "exit-term":
                signal_now()

    @contextmanager
    def unrelated_exit() -> Iterator[None]:
        try:
            yield
        finally:
            signal_now()

    def work_cut() -> None:
        nonlocal work_injected
        if work_injected:
            return
        work_injected = True
        if cut == "caught-work-term":
            try:
                raise ValueError("caught while work is still running")
            except ValueError:
                signal_now()
                assert scope.stop_requested()
                recoveries.append(cut)
        if cut == "unrelated-exit-term":
            handled = ValueError("unrelated context exit")
            try:
                with unrelated_exit():
                    raise handled
            except ValueError as error:
                assert error is handled and scope.stop_requested()
                recoveries.append(cut)
        if cut == "register-term":
            signal_now()
            pytest.fail("ordinary work did not interrupt")
        if cut in {"handler-drain-close", "lifecycle-close", "lifecycle-close-interrupt"}:
            raise lifecycle
        if cut in {
            "register",
            "register-close",
            "exit-error",
            "exit-term",
            "ambient-register-close",
            "register-drain-close",
        }:
            raise first

    def accepted(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        child = original_popen(*args, **kwargs)
        children.append(child)
        deadline = time.monotonic() + 5
        while not ready.exists():
            assert child.poll() is None or ready.exists()
            assert time.monotonic() < deadline, "real child never reached acceptance barrier"
            time.sleep(0.01)
        if cut == "accept-term":
            signal_now()
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(child, name)
            if stream is not None:

                def close_stream(
                    close: Callable[[], None] = stream.close, label: str = name
                ) -> None:
                    close()
                    if capture_closing:
                        close_attempts.append(label)
                        if cut.startswith("ambient-") and cut != "ambient-positive":
                            raise RuntimeError("later stream close cut")

                monkeypatch.setattr(stream, "close", close_stream)
        if interactive:
            poll = child.poll

            def poll_cut() -> int | None:
                work_cut()
                return poll()

            monkeypatch.setattr(child, "poll", poll_cut)
        return child

    def selector() -> selectors.BaseSelector:
        if cut == "construct":
            raise first
        instance = original_selector()
        register, close = instance.register, instance.close

        def register_cut(*args: Any, **kwargs: Any) -> selectors.SelectorKey:
            work_cut()
            return register(*args, **kwargs)

        def close_cut() -> None:
            nonlocal capture_closing
            capture_closing = True
            close_attempts.append("selector")
            close()
            if cut == "caught-close-term":
                signal_now()
            if cut in {
                "register-close",
                "close",
                "ambient-close",
                "ambient-close-interrupt",
                "ambient-register-close",
                "register-drain-close",
                "handler-drain-close",
                "lifecycle-close",
                "lifecycle-close-interrupt",
            }:
                raise secondary

        monkeypatch.setattr(instance, "register", register_cut)
        monkeypatch.setattr(instance, "close", close_cut)
        return instance

    monkeypatch.setattr(subprocess, "Popen", accepted)
    monkeypatch.setattr(selectors, "DefaultSelector", selector)
    monkeypatch.setattr(diagram_process, "KeyboardInterrupt", lambda: cancellation, raising=False)
    stop = bounded_process._stop_interactive

    def drain_cut(*args: Any, **kwargs: Any) -> bounded_process.InteractiveResult:
        result = stop(*args, **kwargs)
        assert result.process_group_quiescent
        raise drain_error

    if cut in {"register-drain-close", "handler-drain-close"}:
        monkeypatch.setattr(bounded_process, "_stop_interactive", drain_cut)
    try:
        with managed_entry_context(identity) as (context, _writer, _descriptor):
            with borrow_managed_process(context, interrupt=True) as scope:
                pending_before = diagram_process._DEFERRED_INTERRUPT.get()
                mode_before = diagram_process._INTERRUPTIBLE.get()

                def observe(
                    result: bounded_process.InteractiveResult, error: BaseException
                ) -> None:
                    callbacks.append((result, error))

                def invoke() -> int | None:
                    if interactive:
                        return bounded_process.run_interactive(
                            sys.executable,
                            ("-c", source),
                            cwd=tmp_path,
                            env=dict(os.environ),
                            timeout_seconds=5,
                            on_interrupt=observe,
                        ).returncode
                    result = spawn(
                        sys.executable,
                        ("-c", source),
                        cwd=tmp_path,
                        input_text="",
                        max_buffer=4096,
                        timeout_seconds=5,
                    )
                    if cut == "lifecycle-close":
                        assert result.error is not None and result.failure_kind == "lifecycle"
                        assert result.process_group_quiescent
                    return result.status

                if unmanaged:
                    monkeypatch.setattr(bounded_process, "current_process_scope", lambda: None)
                sys.setprofile(exit_cut)
                try:
                    if cut == "positive":
                        assert invoke() == 0
                    elif cut == "caught-close-term":
                        try:
                            raise ValueError("ambient already-handled error")
                        except ValueError:
                            with pytest.raises(KeyboardInterrupt) as caught_cancel:
                                invoke()
                            assert caught_cancel.value is cancellation
                    elif cut.startswith("ambient-"):
                        ambient = ValueError("ambient already-handled error")
                        try:
                            raise ambient
                        except ValueError:
                            expected = first if cut == "ambient-register-close" else secondary
                            if cut == "ambient-positive":
                                assert invoke() == 0
                            else:
                                with pytest.raises(type(expected)) as caught:
                                    invoke()
                                assert caught.value is expected
                            assert not getattr(ambient, "__notes__", [])
                    elif cut == "lifecycle-close":
                        assert invoke() is None
                    else:
                        expected = (
                            drain_error
                            if cut == "handler-drain-close"
                            else secondary
                            if cut in {"close", "lifecycle-close-interrupt"}
                            else first
                        )
                        with pytest.raises(type(expected)) as caught:
                            invoke()
                        assert caught.value is expected
                finally:
                    sys.setprofile(previous_profile)
                assert exit_cuts == ([first] if cut in {"exit-error", "exit-term"} else [])
                assert recoveries == (
                    [cut] if cut in {"caught-work-term", "unrelated-exit-term"} else []
                )
                assert diagram_process._DEFERRED_INTERRUPT.get() is pending_before
                assert diagram_process._INTERRUPTIBLE.get() is mode_before
                assert sys.getprofile() is previous_profile
                if cut.startswith("ambient-") or cut in {
                    "register-drain-close",
                    "handler-drain-close",
                }:
                    assert close_attempts == ["selector", "stdin", "stdout", "stderr"]
                if interactive and cut != "positive":
                    assert len(callbacks) == 1
                    assert callbacks[0][1] is first
                    assert callbacks[0][0].process_group_quiescent is True
                else:
                    assert callbacks == []
                if signal_times:
                    observed = scope._cancellation.received_at
                    assert observed is not None and signal_times[0] <= observed
                    assert scope.cancellation_deadline == observed + 3
            assert len(children) == 1
            child = children[0]
            assert child.poll() is not None, "accepted direct child was not reaped"
            with pytest.raises(ProcessLookupError):
                os.killpg(child.pid, 0)
            assert all(
                stream.closed
                for stream in (child.stdin, child.stdout, child.stderr)
                if stream is not None
            )
    finally:
        sys.setprofile(previous_profile)
        for child in children:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=2)


def test_linux_process_group_parser_handles_parentheses_in_process_name(
    tmp_path: Path,
) -> None:
    _write_proc_stat(
        tmp_path,
        pid=101,
        state="Z",
        process_group_id=77,
        process_name="helper ) worker",
    )

    assert not bounded_process._linux_process_group_has_executable_member(
        77,
        proc_root=tmp_path,
    )


def test_linux_process_group_parser_fails_closed_on_malformed_stat(
    tmp_path: Path,
) -> None:
    process = tmp_path / "101"
    process.mkdir()
    (process / "stat").write_bytes(b"malformed")

    assert bounded_process._linux_process_group_has_executable_member(
        77,
        proc_root=tmp_path,
    )


def test_linux_process_group_evidence_is_bounded_and_redacts_untrusted_names(
    tmp_path: Path,
) -> None:
    for offset in range(bounded_process._MAX_PROCESS_GROUP_DIAGNOSTICS + 2):
        _write_proc_stat(
            tmp_path,
            pid=101 + offset,
            state="S",
            process_group_id=77,
            process_name="credential=value" if offset == 0 else f"worker-{offset}",
        )

    evidence = bounded_process._linux_process_group_evidence(77, proc_root=tmp_path)

    assert evidence.has_executable_member
    assert len(evidence.diagnostics) == bounded_process._MAX_PROCESS_GROUP_DIAGNOSTICS
    assert evidence.diagnostics[0] == "name=unidentified,state=S,threads=1"
    assert all("credential" not in diagnostic for diagnostic in evidence.diagnostics)


def _write_proc_stat(
    proc_root: Path,
    *,
    pid: int,
    state: str,
    process_group_id: int,
    process_name: str = "worker",
    thread_count: int = 1,
) -> None:
    process = proc_root / str(pid)
    process.mkdir()
    fields = [state, "1", str(process_group_id), *(["0"] * 14), str(thread_count)]
    (process / "stat").write_text(
        f"{pid} ({process_name}) {' '.join(fields)}\n",
    )

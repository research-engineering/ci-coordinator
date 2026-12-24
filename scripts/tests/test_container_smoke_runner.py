from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from scripts import container_smoke_runner as runner
from scripts.bounded_process import CommandResult


def test_health_deadline_uses_sixty_seconds_and_one_second_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter((1_000, 1_000, 1_500, 61_000))
    sleeps: list[None] = []
    calls: list[tuple[tuple[str, ...], str, float]] = []

    def output(args: Sequence[str], label: str, timeout_seconds: float = 600) -> str:
        calls.append((tuple(args), label, timeout_seconds))
        return "starting"

    monkeypatch.setattr(runner, "_monotonic_ms", lambda: next(times))
    monkeypatch.setattr(runner, "_sleep_one_second", lambda: sleeps.append(None))

    with pytest.raises(RuntimeError, match=r"^container health deadline exceeded$"):
        runner._await_healthy(output, "container-name")

    assert sleeps == [None]
    assert calls == [
        (
            (
                "inspect",
                "--format",
                "{{.State.Health.Status}}",
                "container-name",
            ),
            "container health state",
            60,
        )
    ]


@pytest.mark.parametrize("answered_at", [60_999, 61_000])
def test_healthy_answer_after_the_deadline_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch, answered_at: int
) -> None:
    times = iter((1_000, 51_000, answered_at))
    limits: list[float] = []

    def output(_args: Sequence[str], _label: str, timeout_seconds: float = 600) -> str:
        limits.append(timeout_seconds)
        return "healthy"

    monkeypatch.setattr(runner, "_monotonic_ms", lambda: next(times))

    if answered_at < 61_000:
        runner._await_healthy(output, "container-name")
    else:
        with pytest.raises(RuntimeError, match=r"^container health deadline exceeded$"):
            runner._await_healthy(output, "container-name")
    assert limits == [10]


def test_unhealthy_state_fails_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter((5_000, 5_000, 5_100))
    slept = False

    def sleep() -> None:
        nonlocal slept
        slept = True

    monkeypatch.setattr(runner, "_monotonic_ms", lambda: next(times))
    monkeypatch.setattr(runner, "_sleep_one_second", sleep)

    with pytest.raises(RuntimeError, match=r"^container became unhealthy$"):
        runner._await_healthy(lambda _args, _label, _timeout=0: "unhealthy", "container-name")

    assert not slept


def test_health_deadline_rejects_a_regressed_monotonic_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter((5_000, 4_999))
    monkeypatch.setattr(runner, "_monotonic_ms", lambda: next(times))

    with pytest.raises(RuntimeError, match=r"^monotonic clock regressed$"):
        runner._await_healthy(lambda _args, _label, _timeout=0: "starting", "container-name")


def test_spawn_enforces_byte_buffer_limit() -> None:
    result = runner._spawn(
        sys.executable,
        ["-c", "import sys; sys.stdout.write('x' * 2_000_000)"],
        max_buffer=1_000_000,
    )

    assert result.status is None
    assert result.error == f"{sys.executable}: output exceeded 1000000 bytes"
    assert len(result.stdout) == 1_000_000
    assert result.stderr == ""


def test_spawn_applies_the_selected_limit() -> None:
    result = runner._spawn(
        sys.executable,
        ["-c", "import time; time.sleep(30)"],
        max_buffer=1_024,
        timeout_seconds=1,
    )

    assert result.status is None
    assert result.failure_kind == "timeout"


def test_spawn_start_error_reports_errno(tmp_path: Path) -> None:
    missing = tmp_path / "missing-docker"

    result = runner._spawn(str(missing), [], max_buffer=1_024)

    assert result.status is None
    assert result.stdout == ""
    assert result.stderr == ""
    assert result.error == f"{missing}: ENOENT"


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
def test_stopped_command_reports_its_last_output(stream: str) -> None:
    program = (
        "import sys, time; "
        f"sys.{stream}.write('early step\\n' * 2_000 + '#17 hanging step\\n'); "
        f"sys.{stream}.flush(); time.sleep(30)"
    )

    with pytest.raises(RuntimeError) as failure:
        runner._DockerCommands(sys.executable).run(["-c", program], "image build", 1)

    first, *output = str(failure.value).splitlines()
    assert first == f"image build did not complete: {sys.executable}: timed out after 1 seconds"
    assert output[-1] == "#17 hanging step"
    assert len(str(failure.value)) < 9_000


def test_work_and_cleanup_end_before_the_enclosing_command_limit() -> None:
    plan = json.loads((runner._REPO_ROOT / "proofkit/witness-plan-input.json").read_bytes())
    limit = next(row["timeoutMs"] for row in plan["commands"] if row["id"] == "container.smoke")
    # The logs and both removals can each need the kill delay of a stopped command.
    cleanup = 3 * (runner._CLEANUP_TIMEOUT_SECONDS + 2)

    assert runner._IMAGE_BUILD_TIMEOUT_SECONDS < runner._WORK_TIMEOUT_SECONDS
    assert (runner._WORK_TIMEOUT_SECONDS + cleanup) * 1000 < limit


def test_commands_share_one_deadline_and_cleanup_keeps_its_own_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 5_000
    limits: list[float] = []

    def spawn(
        _command: str, _args: Sequence[str], *, max_buffer: int, timeout_seconds: float = 600
    ) -> CommandResult:
        limits.append(timeout_seconds)
        return CommandResult(0, "", "")

    monkeypatch.setattr(runner, "_monotonic_ms", lambda: now)
    monkeypatch.setattr(runner, "_spawn", spawn)
    commands = runner._DockerCommands("docker")
    commands.run(["run"], "startup")
    now += 1_500_000
    commands.run(["run"], "startup")
    now += 180_000
    with pytest.raises(
        RuntimeError, match=r"^startup did not start: container smoke deadline exceeded$"
    ):
        commands.run(["run"], "startup")
    failures: list[str] = []
    commands.print_logs("container")
    commands.cleanup(["rm"], "container cleanup", failures)
    assert (limits, failures) == ([600, 180, 30, 30], [])


def test_command_that_never_ran_is_reported_as_not_started(tmp_path: Path) -> None:
    missing = tmp_path / "missing-docker"
    failures: list[str] = []
    commands = runner._DockerCommands(str(missing))

    with pytest.raises(RuntimeError, match=r"^image build could not start: .*: ENOENT$"):
        commands.run(["build"], "image build")
    commands.cleanup(["rm"], "container cleanup", failures)
    assert failures == [f"container cleanup could not start: {missing}: ENOENT"]


def test_runner_rejects_missing_inspection_result_and_still_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, tuple[str, ...], int]] = []
    limits: list[float] = []
    results = iter(
        (
            CommandResult(0, "", ""),
            CommandResult(0, "", ""),
            CommandResult(0, "healthy\n", ""),
            CommandResult(0, "", ""),
            CommandResult(0, "", ""),
        )
    )

    def spawn(
        command: str,
        args: Sequence[str],
        *,
        max_buffer: int,
        timeout_seconds: float = 600,
    ) -> CommandResult:
        calls.append((command, tuple(args), max_buffer))
        limits.append(timeout_seconds)
        return next(results)

    monkeypatch.setattr(runner, "_spawn", spawn)
    monkeypatch.setattr(runner, "_monotonic_ms", lambda: 123_456)
    monkeypatch.setenv("CI_COORDINATOR_DOCKER_BIN", "docker-override")
    profile = runner.ContainerSmokeProfile(
        build_args=lambda image: ("build", image),
        container_prefix="container",
        image_prefix="image",
        inspect=lambda _context: None,
        label="Test container",
        non_claims=(),
        report_id="test.report",
        run_args=lambda context: ("run", context.container, context.image),
    )

    assert not runner.run_container_smoke(profile)

    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Test container completed without a result\n"
    assert [call[1][0] for call in calls] == ["build", "run", "inspect", "rm", "image"]
    assert calls[0][0] == "docker-override"
    assert calls[0][2] == 10_000_000
    assert calls[3][2:] == (1_048_576,)
    assert calls[4][2:] == (1_048_576,)
    assert limits == [1_500, 600, 60, 30, 30]

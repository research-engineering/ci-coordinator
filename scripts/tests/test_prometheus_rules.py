from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest
from scripts import prometheus_rules
from scripts.bounded_process import CommandResult
from scripts.prometheus_rules import PROMETHEUS_IMAGE, RULES_PATH, TESTS_PATH, docker_arguments

_PASSED = CommandResult(0, "", "")


@pytest.mark.parametrize(("operation", "input_path"), [("check", RULES_PATH), ("test", TESTS_PATH)])
def test_promtool_command_is_immutable_read_only_and_network_isolated(
    tmp_path: Path,
    operation: Literal["check", "test"],
    input_path: Path,
) -> None:
    arguments = docker_arguments(tmp_path, operation)

    assert PROMETHEUS_IMAGE.endswith(
        "@sha256:5ce7540c3c00ef4ab0c9d2c995c6a5b9c421f44b4a115d97a2c7af3b1c21cbb0"
    )
    assert arguments == (
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65532:65532",
        "--entrypoint=/bin/promtool",
        "--volume",
        f"{(tmp_path / RULES_PATH.parent).resolve()}:/rules:ro",
        PROMETHEUS_IMAGE,
        operation,
        "rules",
        f"/rules/{input_path.name}",
    )


def _run_promtool_gate(
    monkeypatch: pytest.MonkeyPatch, results: list[CommandResult]
) -> tuple[int, list[str]]:
    pending = iter(results)
    operations: list[str] = []

    def spawn(_binary: str, arguments: tuple[str, ...], **_kwargs: object) -> CommandResult:
        operations.append(arguments[arguments.index(PROMETHEUS_IMAGE) + 1])
        return next(pending)

    monkeypatch.setattr(prometheus_rules, "spawn", spawn)
    return prometheus_rules.main(), operations


def test_rule_gate_succeeds_after_both_promtool_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _run_promtool_gate(monkeypatch, [_PASSED, _PASSED]) == (0, ["check", "test"])


@pytest.mark.parametrize("operations", [["check"], ["check", "test"]], ids=["check", "test"])
@pytest.mark.parametrize(
    "failure",
    [
        CommandResult(1, "", "FAILED"),
        CommandResult(None, "", "", "timeout", "timeout"),
        CommandResult(None, "", ""),
        CommandResult(0, "", "", "output limit exceeded"),
    ],
    ids=["nonzero", "timeout", "no-exit-status", "process-error"],
)
def test_failed_promtool_operation_fails_the_rule_gate(
    monkeypatch: pytest.MonkeyPatch, failure: CommandResult, operations: list[str]
) -> None:
    results = [_PASSED] * (len(operations) - 1) + [failure]
    assert _run_promtool_gate(monkeypatch, results) == (1, operations)

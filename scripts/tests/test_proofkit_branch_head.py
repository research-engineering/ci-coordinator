from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
import scripts.proofkit_branch_head_quality as branch_quality
from scripts.mutation.detached_worktree_lifecycle import CleanupResult, DetachedWorktreeLifecycle
from scripts.proofkit_branch_head_quality import (
    admit_gnu_timeout,
    assert_tracked_tree_clean,
    run_branch_head_quality,
)
from scripts.proofkit_branch_head_range import (
    BranchHeadReceipt,
    admit_exact_branch_head_range,
    assert_same_branch_head_receipt,
    read_exact_branch_head_range,
)
from scripts.quality_plan import WitnessCommand


def _git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(root), *arguments),
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    return result.stdout.strip()


def _repository(root: Path) -> tuple[str, str]:
    _git(root, "init", "--quiet")
    _git(root, "config", "user.name", "Branch Head Probe")
    _git(root, "config", "user.email", "branch-head@example.invalid")
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "tracked.txt")
    _git(root, "commit", "--quiet", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "tracked.txt").write_text("head\n", encoding="utf-8")
    _git(root, "commit", "--all", "--quiet", "-m", "head")
    return base, _git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {"PROOFKIT_BASE_REF": "a" * 40},
        {"PROOFKIT_BASE_REF": "A" * 40, "PROOFKIT_HEAD_REF": "b" * 40},
        {"PROOFKIT_BASE_REF": "HEAD", "PROOFKIT_HEAD_REF": "b" * 40},
    ],
)
def test_branch_head_range_requires_two_exact_lowercase_shas(
    environment: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="exact full lowercase commit SHA"):
        read_exact_branch_head_range(environment)


def test_branch_head_range_admits_only_checked_out_nonempty_descendant(
    tmp_path: Path,
) -> None:
    base, head = _repository(tmp_path)
    receipt = admit_exact_branch_head_range(
        tmp_path,
        {"PROOFKIT_BASE_REF": base, "PROOFKIT_HEAD_REF": head},
    )
    assert receipt == BranchHeadReceipt(base, 1, head)

    with pytest.raises(ValueError, match="must differ"):
        admit_exact_branch_head_range(
            tmp_path,
            {"PROOFKIT_BASE_REF": head, "PROOFKIT_HEAD_REF": head},
        )


def test_branch_head_receipt_comparison_is_exact() -> None:
    receipt = BranchHeadReceipt("a" * 40, 1, "b" * 40)
    assert_same_branch_head_receipt(receipt, receipt)
    with pytest.raises(ValueError, match="receipt changed"):
        assert_same_branch_head_receipt(
            receipt,
            BranchHeadReceipt(receipt.base_commit, 2, receipt.head_commit),
        )


def test_cleanliness_rejects_tracked_and_untracked_changes(tmp_path: Path) -> None:
    _repository(tmp_path)
    assert_tracked_tree_clean(tmp_path, "probe")
    (tmp_path / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    with pytest.raises(ValueError, match="worktree must equal HEAD"):
        assert_tracked_tree_clean(tmp_path, "probe")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_cleanliness_rejects_index_flags_that_hide_changes(tmp_path: Path, flag: str) -> None:
    _repository(tmp_path)
    _git(tmp_path, "update-index", flag, "tracked.txt")
    (tmp_path / "tracked.txt").write_text("other bytes\n", encoding="utf-8")
    assert _git(tmp_path, "status", "--porcelain") == ""

    with pytest.raises(ValueError, match=r"probe: index flags hide tracked files .* tracked\.txt$"):
        assert_tracked_tree_clean(tmp_path, "probe")


def _run_plan(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    execute: Callable[[WitnessCommand], None],
    *,
    command_id: str = "probe",
    search_path: str = os.defpath,
) -> tuple[BranchHeadReceipt | BaseException, list[str]]:
    """Run the real owner over one command; only the command catalog is substituted."""
    base, head = _git(root, "rev-parse", "HEAD^"), _git(root, "rev-parse", "HEAD")
    command = WitnessCommand(
        cache_policy="read-only",
        command_id=command_id,
        credential_class="none",
        environment_allowlist=("PATH",),
        environment_classes=("local-python",),
        environment_inherit="allowlist",
        argv=("probe",),
        cwd=root,
        network_policy="none",
        timeout_ms=1_000,
    )
    plan = SimpleNamespace(branch_head_commands=lambda: (command,))
    monkeypatch.setattr(branch_quality, "load_quality_plan", lambda _root: plan)
    receipts: list[str] = []
    try:
        result: BranchHeadReceipt | BaseException = run_branch_head_quality(
            root,
            environment={
                "PATH": search_path,
                "PROOFKIT_BASE_REF": base,
                "PROOFKIT_HEAD_REF": head,
            },
            execute_command=execute,
            write_receipt=receipts.append,
        )
    except (RuntimeError, ValueError) as error:
        result = error
    return result, receipts


def test_branch_head_writes_one_receipt_for_an_unchanged_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, head = _repository(tmp_path)
    executed: list[str] = []

    result, receipts = _run_plan(
        tmp_path, monkeypatch, lambda command: executed.append(command.command_id)
    )

    assert executed == ["probe"]
    assert result == BranchHeadReceipt(base, 1, head)
    assert receipts == [f"branch-head quality passed for {base}...{head}"]


def _edit_tracked_file(root: Path) -> None:
    (root / "tracked.txt").write_text("changed by a command\n", encoding="utf-8")


def _create_untracked_file(root: Path) -> None:
    (root / "report.json").write_text("{}\n", encoding="utf-8")


def _hide_edited_file(root: Path) -> None:
    _edit_tracked_file(root)
    _git(root, "update-index", "--assume-unchanged", "tracked.txt")


def _commit_another_head(root: Path) -> None:
    _git(root, "commit", "--allow-empty", "--quiet", "--message", "another head")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_edit_tracked_file, "after branch-head quality: tracked worktree must equal HEAD"),
        (_create_untracked_file, "after branch-head quality: tracked worktree must equal HEAD"),
        (_hide_edited_file, "after branch-head quality: index flags hide tracked files"),
        (_commit_another_head, "branch-head quality changed HEAD from"),
    ],
    ids=("tracked", "untracked", "hidden", "head"),
)
def test_command_that_changes_the_tested_state_suppresses_the_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], None],
    message: str,
) -> None:
    _repository(tmp_path)

    result, receipts = _run_plan(tmp_path, monkeypatch, lambda _command: change(tmp_path))

    assert isinstance(result, RuntimeError | ValueError)
    assert str(result).startswith(message)
    assert receipts == []


def test_command_that_changes_the_admitted_range_suppresses_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worktree and HEAD stay equal while a replaced base makes the range larger."""
    base, _head = _repository(tmp_path)

    def replace_base(_command: WitnessCommand) -> None:
        tree = subprocess.run(
            ("git", "-C", str(tmp_path), "mktree"),
            check=True,
            capture_output=True,
            text=True,
            input=f"100644 blob {_git(tmp_path, 'rev-parse', 'HEAD:tracked.txt')}\tother.txt\n",
        ).stdout.strip()
        other = _git(tmp_path, "commit-tree", tree, "-m", "another base")
        _git(tmp_path, "replace", base, other)

    result, receipts = _run_plan(tmp_path, monkeypatch, replace_base)

    assert isinstance(result, ValueError)
    assert str(result) == "branch-head quality range receipt changed during execution"
    assert receipts == []


@pytest.mark.parametrize("command_fails", [False, True])
def test_failed_cleanup_suppresses_the_receipt_and_keeps_an_earlier_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command_fails: bool
) -> None:
    _repository(tmp_path)

    def execute(_command: WitnessCommand) -> None:
        if command_fails:
            raise RuntimeError("witness command probe failed")

    monkeypatch.setattr(
        DetachedWorktreeLifecycle, "cleanup", lambda _lifecycle: CleanupResult("failed", "failed")
    )
    result, receipts = _run_plan(tmp_path, monkeypatch, execute)

    assert isinstance(result, RuntimeError)
    assert str(result) == (
        "witness command probe failed"
        if command_fails
        else "branch-head quality lifecycle cleanup failed"
    )
    assert receipts == []


def _install_program(directory: Path, name: str, version: str) -> Path:
    directory.mkdir(exist_ok=True)
    program = directory / name
    program.write_text(f"#!/bin/sh\nprintf '%s\\n' '{version}'\n", encoding="utf-8")
    program.chmod(0o755)
    return program


def test_branch_head_rejects_a_host_without_gnu_timeout_before_the_first_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    base, head = _repository(root)
    # The absolute Ubuntu path is outside the search path that this probe controls.
    searched = [name for name in branch_quality._GNU_TIMEOUT_CANDIDATES if "/" not in name]
    monkeypatch.setattr(branch_quality, "_GNU_TIMEOUT_CANDIDATES", searched)
    programs = tmp_path / "bin"
    _install_program(programs, "timeout", "timeout (uutils coreutils) 0.9.0")
    executed: list[str] = []

    def run() -> tuple[BranchHeadReceipt | BaseException, list[str]]:
        return _run_plan(
            root,
            monkeypatch,
            lambda command: executed.append(command.command_id),
            command_id="python.native-timeout",
            search_path=str(programs),
        )

    result, receipts = run()
    assert isinstance(result, RuntimeError)
    assert "requires GNU timeout" in str(result)
    assert (executed, receipts) == ([], [])

    header = "timeout (GNU coreutils) 9.7"
    provider = _install_program(programs, "gtimeout", header)
    assert admit_gnu_timeout(str(programs)) == (str(provider), header)
    result, receipts = run()
    assert result == BranchHeadReceipt(base, 1, head)
    assert executed == ["python.native-timeout"]
    assert len(receipts) == 1


def test_branch_head_installs_signal_authority_before_preflight_and_always_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeLifecycle:
        def __init__(self, **_kwargs: object) -> None:
            self.received_signal: signal.Signals | None = None
            events.append("constructed")

        def install_signal_handlers(self) -> None:
            events.append("installed")

        def assert_running(self) -> None:
            events.append("asserted")
            if self.received_signal is not None:
                raise RuntimeError("interrupted preflight")

        def cleanup(self) -> CleanupResult:
            events.append("cleaned")
            return CleanupResult("passed", "not-needed")

        def dispose_signal_handlers(self) -> None:
            events.append("disposed")

        def rethrow_signal_if_needed(self) -> None:
            events.append("rethrown")
            raise SystemExit(128 + signal.SIGTERM.value)

    lifecycle: FakeLifecycle | None = None

    def construct_lifecycle(**kwargs: object) -> FakeLifecycle:
        nonlocal lifecycle
        lifecycle = FakeLifecycle(**kwargs)
        return lifecycle

    def interrupting_git(_root: Path, _arguments: object) -> str:
        events.append("preflight")
        assert lifecycle is not None
        lifecycle.received_signal = signal.SIGTERM
        return "a" * 40

    def forbidden_receipt(_root: Path, _environment: object) -> BranchHeadReceipt:
        pytest.fail("preflight must stop before reading the receipt")

    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(branch_quality, "DetachedWorktreeLifecycle", construct_lifecycle)
    monkeypatch.setattr(branch_quality, "_git_capture", interrupting_git)

    with pytest.raises(SystemExit) as failure:
        run_branch_head_quality(
            tmp_path,
            environment={},
            execute_command=lambda _command: None,
            read_receipt=forbidden_receipt,
        )

    assert failure.value.code == 128 + signal.SIGTERM.value
    assert events == [
        "constructed",
        "installed",
        "preflight",
        "asserted",
        "cleaned",
        "disposed",
        "rethrown",
    ]

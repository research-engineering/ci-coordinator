from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from scripts import proofkit_plan_check
from scripts.proofkit_changed_paths import (
    ChangedPathContext,
    assert_admitted_commit_range,
    changed_path_context_from_git_context,
)
from scripts.proofkit_git_range import decode_git_path_output
from scripts.proofkit_plan_check import selective_plan_context

type _Request = tuple[dict[str, str], tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class _Repository:
    root: Path
    base: str
    middle: str
    head: str
    unrelated: str

    def context(
        self, environment: dict[str, str], arguments: tuple[str, ...] = ()
    ) -> ChangedPathContext:
        return selective_plan_context(arguments, repo_root=self.root, env=environment)


def _git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(root), *arguments),
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    )
    return result.stdout.strip()


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "--all")
    _git(root, "commit", "--quiet", "--allow-empty", "--message", message)
    return _git(root, "rev-parse", "HEAD")


def _range(base: str | None, head: str | None, **environment: str) -> dict[str, str]:
    refs = {"PROOFKIT_BASE_REF": base, "PROOFKIT_HEAD_REF": head}
    return {**environment, **{name: value for name, value in refs.items() if value is not None}}


def _build_repository(root: Path) -> _Repository:
    _git(root, "init", "--quiet")
    _git(root, "config", "user.name", "Range Probe")
    _git(root, "config", "user.email", "range@example.invalid")
    (root / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    for name in ("modified.txt", "previous_name.txt", "staged.txt", "untouched.txt"):
        (root / name).write_text(f"{name}\n" * 8, encoding="utf-8")
    base = _commit(root, "base")
    (root / "middle.txt").write_text("middle\n", encoding="utf-8")
    middle = _commit(root, "middle")
    (root / "previous_name.txt").rename(root / "next_name.txt")
    head = _commit(root, "head")
    unrelated = _git(root, "commit-tree", f"{base}^{{tree}}", "-m", "unrelated")
    return _Repository(root, base, middle, head, unrelated)


@pytest.fixture
def repository(tmp_path: Path) -> _Repository:
    return _build_repository(tmp_path)


@pytest.fixture(scope="module")
def unmodified_repository(tmp_path_factory: pytest.TempPathFactory) -> _Repository:
    return _build_repository(tmp_path_factory.mktemp("range"))


def test_exact_range_unions_committed_worktree_and_explicit_paths(
    repository: _Repository,
) -> None:
    root = repository.root
    (root / "staged.txt").write_text("staged\n", encoding="utf-8")
    _git(root, "add", "staged.txt")
    for name in ("ignored.txt", "modified.txt", "untracked.txt"):
        (root / name).write_text("changed\n", encoding="utf-8")

    observed = repository.context(
        _range(repository.base, repository.head, CI="true"), ("--changed-path", "explicit.txt")
    )

    assert observed == ChangedPathContext(
        base_ref=repository.base,
        head_ref=repository.head,
        paths=(
            "explicit.txt",
            "middle.txt",
            "modified.txt",
            "next_name.txt",
            "previous_name.txt",
            "staged.txt",
            "untracked.txt",
        ),
    )


def test_local_symbolic_range_resolves_to_exact_commits(
    unmodified_repository: _Repository,
) -> None:
    observed = unmodified_repository.context({}, ("--base-ref", "HEAD~1", "--head-ref", "HEAD"))

    assert observed == ChangedPathContext(
        base_ref=unmodified_repository.middle,
        head_ref=unmodified_repository.head,
        paths=("next_name.txt", "previous_name.txt"),
    )


def test_local_plan_without_a_range_reads_only_the_worktree(repository: _Repository) -> None:
    (repository.root / "untracked.txt").touch()

    assert repository.context({}) == ChangedPathContext(
        base_ref=repository.head, head_ref=repository.head, paths=("untracked.txt",)
    )


@pytest.mark.parametrize(
    ("request_for", "message"),
    (
        pytest.param(
            lambda git: (_range("HEAD~1", git.head, CI="true"), ()),
            "CI proofkit base ref must be a full lowercase commit SHA",
            id="symbolic-base-in-ci",
        ),
        pytest.param(
            lambda git: (_range(git.base, git.head[:12], GITHUB_ACTIONS="true"), ()),
            "CI proofkit head ref must be a full lowercase commit SHA",
            id="abbreviated-head-in-ci",
        ),
        pytest.param(
            lambda git: ({"CI": "true"}, ()),
            "PROOFKIT_BASE_REF or explicit --changed-path is required in CI",
            id="no-range-in-ci",
        ),
        pytest.param(
            lambda git: ({"GITHUB_ACTIONS": "true"}, ()),
            "PROOFKIT_BASE_REF or explicit --changed-path is required in CI",
            id="no-range-in-github-actions",
        ),
        pytest.param(
            lambda git: (_range(git.base, None, CI="true"), ()),
            "requires both a base ref and a head ref",
            id="base-alone-in-ci",
        ),
        pytest.param(
            lambda git: (_range(git.base, None), ()),
            "requires both a base ref and a head ref",
            id="base-alone",
        ),
        pytest.param(
            lambda git: (_range(" ", git.head), ()),
            "requires both a base ref and a head ref",
            id="head-alone",
        ),
        pytest.param(
            lambda git: (_range(git.base, git.head), ("--base-ref", git.middle)),
            "multiple proofkit base refs are not allowed",
            id="two-bases",
        ),
        pytest.param(
            lambda git: (_range(git.base, git.head), ("--head-ref", git.middle)),
            "multiple proofkit head refs are not allowed",
            id="two-heads",
        ),
        pytest.param(
            lambda git: (_range(git.unrelated, git.head, CI="true"), ()),
            "base commit must be an ancestor of HEAD",
            id="unrelated-base",
        ),
        pytest.param(
            lambda git: (_range(git.head, git.head, CI="true"), ()),
            "base commit must differ from HEAD",
            id="base-equals-head",
        ),
        pytest.param(
            lambda git: (_range(git.base, git.middle, CI="true"), ()),
            "head commit must equal the checked out HEAD",
            id="head-is-not-checked-out",
        ),
        pytest.param(
            lambda git: (_range("0" * 40, git.head, CI="true"), ()),
            "base git rev-parse rejected",
            id="unknown-base",
        ),
        pytest.param(
            lambda git: (_range("--all", git.head), ()),
            "invalid proofkit base ref",
            id="option-as-base",
        ),
        *(
            pytest.param(
                lambda git, arguments=arguments: ({}, arguments),
                f"missing value for {arguments[0]}",
                id=f"no-value-for{arguments[0]}",
            )
            for arguments in (("--changed-path",), ("--base-ref", ""), ("--head-ref",))
        ),
        pytest.param(
            lambda git: ({}, ("--all",)),
            "unsupported proofkit plan argument: --all",
            id="unsupported-argument",
        ),
    ),
)
def test_each_inexact_range_is_rejected(
    unmodified_repository: _Repository,
    request_for: Callable[[_Repository], _Request],
    message: str,
) -> None:
    environment, arguments = request_for(unmodified_repository)

    with pytest.raises(ValueError, match=message):
        unmodified_repository.context(environment, arguments)


def test_range_without_a_committed_change_is_rejected(repository: _Repository) -> None:
    head = _commit(repository.root, "empty")
    (repository.root / "untracked.txt").touch()

    with pytest.raises(ValueError, match="committed range must contain at least one path"):
        repository.context(_range(repository.head, head, CI="true"))


def test_undecided_ancestry_is_not_admitted() -> None:
    with pytest.raises(ValueError, match="ancestry check failed with status 128"):
        assert_admitted_commit_range(
            base_commit="a" * 40,
            head_commit="b" * 40,
            checkout_commit="b" * 40,
            ancestry_status=128,
        )


def test_checkout_that_moves_while_the_range_is_read_is_rejected(
    repository: _Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read_then_commit(**arguments: object) -> ChangedPathContext:
        context = changed_path_context_from_git_context(**arguments)  # type: ignore[arg-type]
        _commit(repository.root, "concurrent")
        return context

    monkeypatch.setattr(
        proofkit_plan_check, "changed_path_context_from_git_context", read_then_commit
    )

    with pytest.raises(ValueError, match="checkout HEAD changed while building the plan context"):
        repository.context(_range(repository.base, repository.head, CI="true"))


def test_git_paths_are_exact_nul_terminated_text() -> None:
    assert decode_git_path_output("line\nbreak.txt\0\u00e9.txt\0".encode()) == [
        "line\nbreak.txt",
        "\u00e9.txt",
    ]
    with pytest.raises(ValueError, match="not NUL terminated"):
        decode_git_path_output(b"first.txt\0second.txt")
    with pytest.raises(ValueError, match="not valid UTF-8"):
        decode_git_path_output(b"\xff.txt\0")

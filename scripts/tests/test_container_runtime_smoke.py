from __future__ import annotations

import importlib.metadata
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_ENTRYPOINT = ("-m", "scripts.container_runtime_smoke")
FAKE_DOCKER = REPO_ROOT / "scripts" / "tests" / "fake_docker.py"
_RESOURCE_PATTERN = re.compile(
    r"(ci-coordinator(?::python-runtime-smoke|-python-runtime-smoke))-\d+-[0-9a-f]{16}"
)

EXPECTED_SUCCESS_STDOUT = (
    "{\n"
    '  "migrationHead": "20261225_0019 (head)",\n'
    '  "migrationRevisions": [\n'
    '    "20260716_0001_initial_schema.py",\n'
    '    "20260901_0002_config_epoch_registration_operations.py",\n'
    '    "20260904_0003_ci_economics_evidence.py",\n'
    '    "20260906_0004_retire_pre_cutover_capabilities.py",\n'
    '    "20260906_0005_production_generation_cutover.py",\n'
    '    "20260907_0006_retire_economics_evidence_v1.py",\n'
    '    "20260908_0007_source_aware_economics.py",\n'
    '    "20260909_0008_retire_economics_evidence_v2.py",\n'
    '    "20260909_0009_persistent_economics_budgets.py",\n'
    '    "20260910_0010_repository_observation.py",\n'
    '    "20260912_0011_actions_history.py",\n'
    '    "20260913_0012_administrator_activity.py",\n'
    '    "20260913_0013_analytics_purpose.py",\n'
    '    "20260915_0014_retire_economics_evidence_v3.py",\n'
    '    "20260915_0015_total_collection_state.py",\n'
    '    "20260926_0016_retire_pending_review_authority.py",\n'
    '    "20260926_0017_explicit_review_renewal.py",\n'
    '    "20261225_0018_retire_unbounded_lookup_state.py",\n'
    '    "20261225_0019_bounded_lookups_and_managed_logins.py"\n'
    "  ],\n"
    '  "operatorUiBundle": "admitted",\n'
    '  "pythonVersion": "Python 3.13.18",\n'
    '  "runtimeUserId": "10001",\n'
    '  "runtimeBuildTools": "absent",\n'
    '  "imageBuildElapsedMs": 0,\n'
    '  "imageBuildLimitMs": 1500000,\n'
    '  "nonClaims": [\n'
    '    "This smoke proves one local disabled-mode Python image build, startup, '
    "liveness response, admitted operator UI bundle, and self-contained "
    'migration artifact.",\n'
    '    "It does not prove registry publication, signatures, multi-architecture '
    'equivalence, rollout, or deployment readiness."\n'
    "  ],\n"
    '  "reportId": "ci-coordinator.python-container-runtime-smoke",\n'
    '  "reportKind": "ci-coordinator.python-container-runtime-smoke",\n'
    '  "schemaVersion": 1,\n'
    '  "state": "passed"\n'
    "}\n"
)

EXPECTED_STDERR = {
    "success": "",
    "runtime_build_tool_present": (
        "container log stdout\ncontainer log stderr\n"
        "runtime build-tool absence failed: runtime contains build tools\n"
    ),
    "build_failure": "Python runtime container image build failed: build failed on stdout\n",
    "startup_failure": "Python runtime container startup failed: startup failed\n",
    "startup_cleanup_failure": (
        "Python runtime container startup failed: startup failed; "
        "container cleanup failed: container cleanup exploded\n"
    ),
    "unhealthy_cleanup_failure": (
        "container log stdout\n"
        "container log stderr\n"
        "container became unhealthy; container cleanup failed: container cleanup exploded; "
        "image cleanup failed: image cleanup exploded\n"
    ),
    "wrong_version": (
        "container log stdout\ncontainer log stderr\nunexpected Python version: Python 3.13.14\n"
    ),
    "health_failure": (
        "container log stdout\n"
        "container log stderr\n"
        "health endpoint failed: health request failed\n"
    ),
    "operator_ui_failure": (
        "container log stdout\n"
        "container log stderr\n"
        "operator UI bundle failed: operator UI request failed\n"
    ),
    "migration_cli_failure": (
        "container log stdout\ncontainer log stderr\nmigration CLI failed: migration CLI failed\n"
    ),
    "migration_head_failure": (
        "container log stdout\n"
        "container log stderr\n"
        "unexpected migration head: 20991231_9999 (head)\n"
    ),
    "stale_migration_head": (
        "container log stdout\n"
        "container log stderr\n"
        "unexpected migration head: 20260915_0015 (head)\n"
    ),
    "migration_artifact_failure": (
        "container log stdout\n"
        "container log stderr\n"
        "migration artifact failed: migration artifact missing\n"
    ),
    "root_user": (
        "container log stdout\ncontainer log stderr\nruntime container must use UID/GID 10001\n"
    ),
    "wrong_user": (
        "container log stdout\ncontainer log stderr\nruntime container must use UID/GID 10001\n"
    ),
    "wrong_group": (
        "container log stdout\ncontainer log stderr\nruntime container must use UID/GID 10001\n"
    ),
}


@dataclass(frozen=True, slots=True)
class Invocation:
    args: tuple[str, ...]
    cwd: str


@dataclass(frozen=True, slots=True)
class SmokeRun:
    process: subprocess.CompletedProcess[str]
    invocations: tuple[Invocation, ...]


def _read_invocations(path: Path) -> tuple[Invocation, ...]:
    records: list[Invocation] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        value: object = json.loads(line)
        if not isinstance(value, dict):
            raise TypeError("fake Docker record must be an object")
        record = cast(dict[str, object], value)
        raw_args = record.get("args")
        cwd = record.get("cwd")
        if (
            not isinstance(raw_args, list)
            or not all(isinstance(item, str) for item in raw_args)
            or not isinstance(cwd, str)
        ):
            raise AssertionError("fake Docker record has an invalid shape")
        records.append(Invocation(args=tuple(cast(list[str], raw_args)), cwd=cwd))
    return tuple(records)


def _configured_fake_docker(state_dir: Path, scenario: str) -> Path:
    """Bind the fake to its scenario: a Docker child receives only PATH from the smoke."""
    command = (
        "env",
        f"FAKE_DOCKER_SCENARIO={scenario}",
        f"FAKE_DOCKER_STATE_DIR={state_dir}",
        str(FAKE_DOCKER),
    )
    executable = state_dir / "docker"
    executable.write_text(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n', encoding="utf-8")
    executable.chmod(0o700)
    return executable


def _run_smoke(
    command: list[str],
    *,
    scenario: str,
    state_dir: Path,
) -> SmokeRun:
    state_dir.mkdir()
    environment = os.environ.copy()
    environment.update(
        {
            "CI_COORDINATOR_DOCKER_BIN": str(_configured_fake_docker(state_dir, scenario)),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    process = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    return SmokeRun(
        process=process,
        invocations=_read_invocations(state_dir / "calls.jsonl"),
    )


def _without_measured_time(report: str) -> str:
    normalized, count = re.subn(r'("imageBuildElapsedMs": )\d+', r"\g<1>0", report)
    assert count == 1
    return normalized


def _normalize(invocations: tuple[Invocation, ...]) -> tuple[Invocation, ...]:
    return tuple(
        Invocation(
            args=tuple(_RESOURCE_PATTERN.sub(r"\1-<suffix>", arg) for arg in call.args),
            cwd=call.cwd,
        )
        for call in invocations
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "runtime_build_tool_present",
        "build_failure",
        "startup_failure",
        "startup_cleanup_failure",
        "unhealthy_cleanup_failure",
        "wrong_version",
        "health_failure",
        "operator_ui_failure",
        "migration_cli_failure",
        "migration_head_failure",
        "stale_migration_head",
        "migration_artifact_failure",
        "root_user",
        "wrong_user",
        "wrong_group",
    ],
)
def test_python_entrypoint_preserves_admitted_outcomes(tmp_path: Path, scenario: str) -> None:
    run = _run_smoke(
        [sys.executable, *PYTHON_ENTRYPOINT],
        scenario=scenario,
        state_dir=tmp_path / "python",
    )

    assert run.process.stderr == EXPECTED_STDERR[scenario]
    if scenario == "success":
        assert _without_measured_time(run.process.stdout) == EXPECTED_SUCCESS_STDOUT
        assert run.process.returncode == 0
    else:
        assert run.process.stdout == ""
        assert run.process.returncode == 1


def test_python_entrypoint_preserves_docker_and_http_argv(tmp_path: Path) -> None:
    result = _run_smoke(
        [sys.executable, *PYTHON_ENTRYPOINT],
        scenario="success",
        state_dir=tmp_path / "python",
    )

    calls = _normalize(result.invocations)
    image = "ci-coordinator:python-runtime-smoke-<suffix>"
    container = "ci-coordinator-python-runtime-smoke-<suffix>"
    health_check = (
        "import http.client,json; "
        "connection=http.client.HTTPConnection('127.0.0.1',3080,timeout=5); "
        "connection.request('GET','/healthz'); response=connection.getresponse(); "
        "payload=json.loads(response.read()); connection.close(); "
        "assert response.status == 200 and payload == {'ok': True, 'status': 'alive'}"
    )
    operator_ui_check = (
        "from fastapi import FastAPI; "
        "from ci_coordinator.api.http.operator_ui import "
        "bundled_operator_ui_directory,mount_operator_ui; "
        "routes=mount_operator_ui(FastAPI(),bundled_operator_ui_directory()); "
        "paths={getattr(route,'path',None) for route in routes}; "
        "assert paths == {'/','/assets','/workbench','/workbench/'}"
    )
    migration_artifact_check = (
        "from pathlib import Path; "
        "root=Path('/app/backend'); "
        "assert (root/'alembic.ini').is_file(); "
        "versions=sorted(path.name for path in (root/'alembic/versions').glob('*.py') "
        "if path.name != '__init__.py'); "
        "assert versions == ['20260716_0001_initial_schema.py', "
        "'20260901_0002_config_epoch_registration_operations.py', "
        "'20260904_0003_ci_economics_evidence.py', "
        "'20260906_0004_retire_pre_cutover_capabilities.py', "
        "'20260906_0005_production_generation_cutover.py', "
        "'20260907_0006_retire_economics_evidence_v1.py', "
        "'20260908_0007_source_aware_economics.py', "
        "'20260909_0008_retire_economics_evidence_v2.py', "
        "'20260909_0009_persistent_economics_budgets.py', "
        "'20260910_0010_repository_observation.py', "
        "'20260912_0011_actions_history.py', "
        "'20260913_0012_administrator_activity.py', "
        "'20260913_0013_analytics_purpose.py', "
        "'20260915_0014_retire_economics_evidence_v3.py', "
        "'20260915_0015_total_collection_state.py', "
        "'20260926_0016_retire_pending_review_authority.py', "
        "'20260926_0017_explicit_review_renewal.py', "
        "'20261225_0018_retire_unbounded_lookup_state.py', "
        "'20261225_0019_bounded_lookups_and_managed_logins.py']"
    )
    build_tools_check = (
        "import importlib.metadata,shutil; "
        "forbidden={'setuptools','debugpy','pytest','ruff','mypy','agentic-proofkit'}; "
        "installed={item.metadata['Name'].lower().replace('_','-') "
        "for item in importlib.metadata.distributions()}; "
        "assert not forbidden.intersection(installed); "
        "assert all(shutil.which(name) is None for name in "
        "('uv','uvx','node','npm','npx','corepack','pnpm','pytest','ruff','mypy',"
        "'debugpy','agentic-proofkit','proofkit'))"
    )
    expected_args = (
        (
            "build",
            "--platform",
            "linux/amd64",
            "--pull",
            "--file",
            "Dockerfile",
            "--tag",
            image,
            ".",
        ),
        (
            "run",
            "--detach",
            "--name",
            container,
            "--env",
            "CI_COORDINATOR_RUNTIME_MODE=disabled",
            "--env",
            "CI_COORDINATOR_BIND_HOST=0.0.0.0",
            "--env",
            "CI_COORDINATOR_BIND_PORT=3080",
            "--env",
            "CI_COORDINATOR_SHUTDOWN_TIMEOUT_SECONDS=30",
            image,
        ),
        ("inspect", "--format", "{{.State.Health.Status}}", container),
        ("exec", container, "python", "--version"),
        (
            "exec",
            container,
            "python",
            "-c",
            "import os; print(os.getuid(), os.getgid())",
        ),
        ("exec", container, "python", "-c", health_check),
        ("exec", container, "python", "-c", operator_ui_check),
        ("exec", container, "alembic", "--help"),
        ("exec", container, "alembic", "heads"),
        ("exec", container, "python", "-c", migration_artifact_check),
        ("exec", container, "python", "-c", build_tools_check),
        ("rm", "--force", container),
        ("image", "rm", "--force", image),
    )

    assert tuple(call.args for call in calls) == expected_args
    assert all(call.cwd == str(REPO_ROOT) for call in calls)
    assert _without_measured_time(result.process.stdout) == EXPECTED_SUCCESS_STDOUT
    assert result.process.stderr == ""
    assert result.process.returncode == 0


@pytest.mark.parametrize(
    ("scenario", "cleanup"),
    [
        ("build_failure", []),
        (
            "startup_failure",
            [
                ("rm", "--force", "ci-coordinator-python-runtime-smoke-<suffix>"),
                ("image", "rm", "--force", "ci-coordinator:python-runtime-smoke-<suffix>"),
            ],
        ),
    ],
)
def test_failed_start_removes_the_container_that_docker_may_have_created(
    tmp_path: Path, scenario: str, cleanup: list[tuple[str, ...]]
) -> None:
    run = _run_smoke(
        [sys.executable, *PYTHON_ENTRYPOINT], scenario=scenario, state_dir=tmp_path / "python"
    )

    calls = [call.args for call in _normalize(run.invocations)]
    assert [args for args in calls if args[0] not in {"build", "run"}] == cleanup


@pytest.mark.parametrize("interrupted", ["build", "run", "inspect", "rm"])
def test_termination_signal_removes_the_container_and_the_image(
    tmp_path: Path, interrupted: str
) -> None:
    environment = {
        **os.environ,
        "CI_COORDINATOR_DOCKER_BIN": str(
            _configured_fake_docker(tmp_path, f"interrupted_{interrupted}")
        ),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    record = tmp_path / "calls.jsonl"
    with subprocess.Popen(
        [sys.executable, *PYTHON_ENTRYPOINT],
        cwd=REPO_ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        deadline = time.monotonic() + 15
        while not (record.exists() and f'["{interrupted}"' in record.read_text(encoding="utf-8")):
            assert time.monotonic() < deadline and process.poll() is None
            time.sleep(0.02)
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=15)

    assert (process.returncode, stdout) == (1, "")
    assert stderr == "Python runtime container was cancelled\n"
    calls = [call.args for call in _normalize(_read_invocations(record))]
    assert calls[-2:] == [
        ("rm", "--force", "ci-coordinator-python-runtime-smoke-<suffix>"),
        ("image", "rm", "--force", "ci-coordinator:python-runtime-smoke-<suffix>"),
    ]


def test_old_smoke_keeps_its_own_profile_without_qualification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import build_input_witness, container_runtime_smoke

    calls: list[object] = []

    def independent(profile: object) -> bool:
        calls.append(profile)
        return True

    def unexpected(root: Path) -> None:
        pytest.fail("qualification has a separate command and budget")

    monkeypatch.setattr(build_input_witness, "qualify_build_inputs", unexpected)
    monkeypatch.setattr(container_runtime_smoke, "run_container_smoke", independent)
    assert container_runtime_smoke.main() == 0
    assert calls == [container_runtime_smoke._PROFILE]


@pytest.mark.parametrize(
    ("distribution", "executable"),
    [(None, None)]
    + [
        (name, None)
        for name in ("setuptools", "debugpy", "pytest", "ruff", "mypy", "agentic-proofkit")
    ]
    + [
        (None, name)
        for name in (
            "uv",
            "uvx",
            "node",
            "npm",
            "npx",
            "corepack",
            "pnpm",
            "pytest",
            "ruff",
            "mypy",
            "debugpy",
            "agentic-proofkit",
            "proofkit",
        )
    ],
)
def test_actual_runtime_absence_program_has_independent_tool_negatives(
    monkeypatch: pytest.MonkeyPatch, distribution: str | None, executable: str | None
) -> None:
    from scripts.container_runtime_smoke import _RUNTIME_BUILD_TOOLS_CHECK

    class Distribution:
        def __init__(self) -> None:
            self.metadata = {"Name": distribution or "ci-coordinator-backend"}

    monkeypatch.setattr(importlib.metadata, "distributions", lambda: [Distribution()])
    monkeypatch.setattr(
        shutil, "which", lambda name: "/fixture/tool" if name == executable else None
    )
    if distribution is None and executable is None:
        exec(_RUNTIME_BUILD_TOOLS_CHECK, {})  # noqa: S102 - exact owned native inspection program
    else:
        with pytest.raises(AssertionError):
            exec(_RUNTIME_BUILD_TOOLS_CHECK, {})  # noqa: S102 - same program, one changed input

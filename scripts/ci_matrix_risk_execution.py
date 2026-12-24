from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from scripts.ci_matrix_contract import MatrixProfile, admit_utility_workflow, load_matrix
from scripts.ci_test_execution import UNIVERSE
from scripts.proofkit_common import JsonObject, as_array, as_object, read_json_object
from scripts.self_ci_source import NATIVE_PATH, admit_native_source

EXECUTION_INPUTS = frozenset(
    {
        NATIVE_PATH,
        "frontend/package.json",
        "frontend/vitest.config.ts",
        "frontend/playwright.config.ts",
        "scripts/ci_test_execution.py",
        "scripts/ci_test_plan.py",
        "scripts/ci_test_report.py",
        "scripts/python_coverage_diagnostics.py",
        "scripts/browser_test_admission.py",
        "scripts/browser_test_execution.py",
        "frontend/connected.playwright.config.ts",
        "docker/ci/connected-administrator.compose.yaml",
        "docker/ci/connected-browser.Dockerfile",
        "scripts/ci_business_witness/__init__.py",
        "scripts/ci_business_witness/__main__.py",
        "scripts/ci_business_witness/attached_logs.py",
        "scripts/ci_business_witness/consumers.py",
        "scripts/ci_business_witness/diagnostics.py",
        "scripts/ci_business_witness/fixture.py",
        "scripts/ci_business_witness/lifecycle.py",
        "scripts/ci_business_witness/oracle.py",
        "scripts/ci_business_witness/runner.py",
        "scripts/ci_business_witness/storage.py",
        "scripts/python_witness.py",
    }
)
_PYTHON_COMMANDS = frozenset({"python.test", "python.persistence-test", "runtime026.test"})
GNU_WATCHDOG_ADMISSION = (
    "python3 -I -B - <<'PY'\n"
    "import subprocess\n"
    'result = subprocess.run(["/usr/bin/gnutimeout", "--version"], '
    "capture_output=True, timeout=5, check=True)\n"
    "lines = result.stdout.splitlines()\n"
    "if result.stderr or len(result.stdout) > 4096 or not lines or not "
    'lines[0].startswith(b"timeout (GNU coreutils) "):\n'
    '    raise SystemExit("native watchdog requires verified GNU coreutils")\n'
    'print(lines[0].decode("ascii"))\n'
    "PY"
)
_PYTHON_IDENTITY = (
    "backend/.venv/bin/python -c 'import platform; actual = platform.python_version(); "
    'raise SystemExit(0 if actual == "3.13.15" else f"expected Python 3.13.15, got {actual}")\''
)
_NATIVE_STEPS = {
    "container-runtime-smoke": (
        "python3 -m scripts.build_input_witness",
        "python3 -m scripts.container_runtime_smoke",
    ),
    "repository-quality": (
        "backend/.venv/bin/python -m scripts.proofkit_dependency",
        "backend/.venv/bin/python -m scripts.dev_environment.toolchain",
        "backend/.venv/bin/python -m scripts.dependency_audit",
        "backend/.venv/bin/python -m scripts.python_witness package-check",
        "backend/.venv/bin/python -m scripts.workflow_lint",
        "backend/.venv/bin/python -m scripts.prometheus_rules",
        "backend/.venv/bin/python -m scripts.target_control_bundle check",
        "backend/.venv/bin/python -m scripts.diagram_check --inventory-only",
        "backend/.venv/bin/python -m pytest -q "
        "scripts/tests/test_target_control_source_admission.py -k real_esbuild",
        "backend/.venv/bin/python -m ci_coordinator.target_artifacts.cli check "
        "--source fixtures/target-repository/.ci-coordinator/target-artifacts-source.v1.json "
        "--output-directory fixtures/target-repository/.ci-coordinator",
        "backend/.venv/bin/python -m pytest -q \\\n"
        "  scripts/tests/test_proofkit_branch_head.py \\\n"
        "  scripts/tests/test_quality_plan.py \\\n"
        "  scripts/tests/test_detached_worktree_lifecycle.py \\\n"
        "  scripts/tests/test_mutation_manifest.py \\\n"
        "  scripts/tests/test_mutation_suite_runner.py \\\n"
        "  scripts/tests/test_mutation_evidence.py \\\n"
        "  scripts/tests/test_mutation_suite_specs.py",
        "backend/.venv/bin/python -m scripts.mutation.mutation_suite_specs preflight",
        "backend/.venv/bin/python -m scripts.proofkit_requirements\n"
        "backend/.venv/bin/python -m scripts.proofkit_admission verify\n"
        "backend/.venv/bin/python -m scripts.proofkit_admission text-policy\n"
        "backend/.venv/bin/python -m scripts.python_witness lint\n"
        "backend/.venv/bin/python -m scripts.python_witness typecheck\n"
        "backend/.venv/bin/python -m scripts.python_witness dependency-usage\n"
        "backend/.venv/bin/python -m scripts.python_witness import-boundary\n"
        "backend/.venv/bin/python -m scripts.repository_json\n"
        "backend/.venv/bin/python -m scripts.ci_matrix check\n"
        "backend/.venv/bin/python -m scripts.self_ci_generate --check",
    ),
    "native-test-plan": (
        "backend/.venv/bin/python -m scripts.ci_test_execution plan --plan .ci-native/plan.json "
        "--diagnostics .ci-native/diagnostics/plan",
        _PYTHON_IDENTITY,
    ),
    "native-test-shards": (
        GNU_WATCHDOG_ADMISSION,
        "/usr/bin/gnutimeout --signal=INT --kill-after=5s 960s "
        "backend/.venv/bin/python -m scripts.ci_test_execution run "
        '--plan .ci-native/plan.json --shard "$NATIVE_SHARD" '
        '--output ".ci-native/shard-$NATIVE_SHARD" '
        '--diagnostics ".ci-native/diagnostics/$NATIVE_SHARD"',
        _PYTHON_IDENTITY,
    ),
    "postgres-witness": (
        "backend/.venv/bin/python -m scripts.ci_test_execution combine "
        "--plan .ci-native/plan.json --artifacts .ci-native/shards --output .ci-native/aggregate",
        _PYTHON_IDENTITY,
    ),
    "persistence-mutation": (
        'backend/.venv/bin/python -m scripts.mutation.mutation_suite_specs "$SUITE_NAME"',
    ),
    "operator-workbench": (
        "backend/.venv/bin/python -m scripts.frontend_contract check\n"
        "pnpm --filter @ci-coordinator/operator-ui contract:check",
        "pnpm --filter @ci-coordinator/operator-ui check\n"
        "pnpm --filter @ci-coordinator/operator-ui build",
        "backend/.venv/bin/python -m scripts.mutation.mutation_suite_specs frontend-safety-kernels",
        "backend/.venv/bin/python -m pytest -q "
        "scripts/conformance/vitest_mutation_identity_test.py",
        "node tools/diagrams-checks.mjs",
        "backend/.venv/bin/python scripts/tests/test_diagram_process.py --qualify",
        "backend/.venv/bin/python -m scripts.diagram_check",
        "backend/.venv/bin/python -m scripts.frontend_bundle\n"
        "backend/.venv/bin/python -m scripts.browser_test_execution --output .ci-native/browser",
    ),
    "connected-administrator": ("backend/.venv/bin/python -m scripts.ci_business_witness",),
    "connected-development-stack": (
        "backend/.venv/bin/python -m scripts.dev_environment.ci_witness",
    ),
    "developer-bootstrap": (
        'python -m scripts.dev_environment.bootstrap_witness --mise "$RUNNER_TEMP/mise"',
    ),
    "developer-host-lifecycle": (
        "backend/.venv/bin/python -m pytest -q "
        "scripts/tests/test_bounded_process_inherited_locks.py "
        "scripts/tests/test_dev_environment_lifecycle.py "
        "scripts/tests/test_dev_environment_private_locks.py "
        "scripts/tests/test_dev_environment_watch_process.py "
        "scripts/tests/test_dev_environment_watch_session.py "
        "scripts/tests/test_dev_environment_dependencies.py "
        "scripts/tests/test_dev_environment_task.py",
    ),
    "developer-container": ("backend/.venv/bin/python -m scripts.devcontainer_witness",),
    "utility-go-static": (
        "tooling/quality/.venv/bin/python -m scripts.conformance.go_utility_input_witness",
    ),
}


def admit_native_commands(profile: MatrixProfile, workflow: JsonObject) -> None:
    """Require every proof command exactly once in its job, without a condition or tolerance."""
    admit_utility_workflow(profile, workflow)
    jobs = as_object(workflow["jobs"], "native jobs")
    for job_id, expected in _NATIVE_STEPS.items():
        job = as_object(jobs.get(job_id), f"native job {job_id}")
        steps = [
            as_object(value, "native proof step") for value in as_array(job.get("steps"), "steps")
        ]
        for script in expected:
            matches = [
                step
                for step in steps
                if isinstance(step.get("run"), str) and str(step["run"]).strip() == script
            ]
            if (
                len(matches) != 1
                or "if" in matches[0]
                or matches[0].get("continue-on-error", False)
            ):
                raise ValueError(
                    f"risk execution command is absent or suppressed: {job_id}: "
                    f"{script.splitlines()[0]}"
                )
        if job_id == "native-test-shards":
            observed = [str(step.get("run", "")).strip() for step in steps]
            if observed.index(expected[0]) >= observed.index(expected[1]):
                raise ValueError("GNU watchdog admission must precede native execution")


def native_execution_owner(
    root: Path, workflow_source: bytes
) -> tuple[JsonObject, Mapping[str, tuple[str, ...]]]:
    profile, quality = load_matrix(root)
    if profile.nativeWorkflow != NATIVE_PATH:
        raise ValueError("risk execution profile has no admitted native owner")
    native = admit_native_source(workflow_source)
    package = read_json_object(root / "frontend/package.json")
    scripts = as_object(package["scripts"], "frontend scripts")
    expected_scripts = {
        "check": "pnpm run lint && tsc -b && pnpm run test:coverage",
        "lint": (
            "biome check . && pnpm run lint:promises && pnpm run lint:promises:contract"
            " && pnpm run lint:transport:contract"
        ),
        "lint:promises": "eslint src tests dev --max-warnings=0",
        "lint:promises:contract": "node tools/promise-lint-contract.mjs",
        "lint:transport:contract": "node tools/transport-lint-contract.mjs",
        "test:coverage": "vitest run --coverage.enabled=true",
    }
    if any(scripts.get(key) != value for key, value in expected_scripts.items()):
        raise ValueError("risk frontend execution chain needs owner admission")
    admit_native_commands(profile, native.workflow)
    return native.workflow, {name: command.argv for name, command in quality.commands.items()}


def admit_execution_binding(
    workflow_path: str,
    command_ids: list[str],
    witness_path: str,
    commands: Mapping[str, tuple[str, ...]],
) -> None:
    if workflow_path != NATIVE_PATH:
        raise ValueError("risk binding substitutes an unadmitted execution workflow")
    for command in command_ids:
        if command not in commands:
            raise ValueError("risk binding execution command is unknown")
        if command in _PYTHON_COMMANDS:
            if not any(
                witness_path == path or witness_path.startswith(path + "/") for path in UNIVERSE
            ):
                raise ValueError("risk assertion is outside the native Python collection")
            if command == "runtime026.test" and witness_path not in commands[command]:
                raise ValueError("risk assertion is outside the bounded runtime command")
            if command == "python.persistence-test" and not witness_path.startswith(
                "backend/tests/integration/persistence/"
            ):
                raise ValueError("risk assertion is outside the persistence command")
        elif command == "frontend.browser":
            if not witness_path.startswith("frontend/tests/browser/") or not witness_path.endswith(
                ".spec.ts"
            ):
                raise ValueError("risk assertion is outside the browser collection")
        elif command == "frontend.quality":
            if witness_path == "frontend/tools/promise-lint-contract.mjs":
                continue
            if not witness_path.startswith("frontend/tests/") or not witness_path.endswith(
                (".test.ts", ".test.tsx")
            ):
                raise ValueError("risk assertion is outside the frontend unit collection")
        elif command == "frontend.connected":
            if witness_path != "frontend/tests/connected/administratorBudget.spec.ts":
                raise ValueError("risk assertion is outside the connected administrator collection")
        else:
            raise ValueError("risk execution command needs explicit native-owner admission")

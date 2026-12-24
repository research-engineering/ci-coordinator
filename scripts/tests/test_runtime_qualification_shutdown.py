from __future__ import annotations

import json
import re
import runpy
import shutil
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML
from scripts.bounded_process import spawn

ROOT = Path(__file__).resolve().parents[2]
SUCCESS = '{"event":"server_log","level":"INFO","reason":"shutdown_complete"}\n'


def _step_scripts() -> dict[str, str]:
    workflow: dict[str, Any] = YAML(typ="safe").load(
        (ROOT / ".github/workflows/runtime-image-qualification.yml").read_text()
    )
    return {
        step["name"]: step["run"] for step in workflow["jobs"]["qualify"]["steps"] if "run" in step
    }


def _qualification_script() -> str:
    return _step_scripts()["Qualify read-only runtime and PostgreSQL TLS"]


def _configured_bounds() -> dict[str, int]:
    bounds = {
        name: int(limit)
        for script in _step_scripts().values()
        for name, limit in re.findall(r"^\s*bounded (\S+) (\d+) ", script, re.MULTILINE)
    }
    comparison = runpy.run_path(str(ROOT / "docker/runtime/compare.py"))
    bounds["benchmark-sample"] = comparison["SAMPLE_LIMIT_SECONDS"]
    return bounds


def _known_durations() -> dict[str, tuple[int, int]]:
    document = (ROOT / "docs/features/arm-ci-runner-migration.md").read_text()
    section = document.split("## Emulated Command Bounds\n", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `([a-z-]+)` \| (\d+) s \| (\d+) s \|$", section, re.MULTILINE)
    return {name: (int(slowest), int(bound)) for name, slowest, bound in rows}


def test_emulated_command_bounds_keep_a_threefold_margin() -> None:
    bounds = _configured_bounds()
    # Only the Docker client runs here: it is a native process on the ARM host.
    assert bounds.pop("shutdown-signal") == 5
    known = _known_durations()
    assert known.keys() == bounds.keys()
    for name, limit in bounds.items():
        slowest, documented = known[name]
        assert limit == documented, name
        assert limit >= 3 * slowest, name


def test_unrecorded_runs_of_the_stdlib_witness_keep_the_same_margin() -> None:
    slowest, _bound = _known_durations()["stdlib-witness"]
    build = (ROOT / "docker/runtime/security/build.sh").read_text()
    collector = (ROOT / "scripts/release_repair_evidence.py").read_text()
    limits = [
        *re.findall(r"^timeout (\d+) python \S+ \S+ \S*/check_stdlib\.py ", build, re.MULTILINE),
        *re.findall(r'"/proof/check_stdlib\.py",\s+"after",\s+timeout=(\d+),', collector),
    ]
    assert len(limits) == 3
    assert min(map(int, limits)) >= 3 * slowest


def test_qualification_bounds_every_command_through_the_recorder() -> None:
    lines = "\n".join(_step_scripts().values()).splitlines()
    assert [line for line in lines if re.search(r"\btimeout\s", line)] == [
        '  timeout "${limit}" "$@" || status=$?'
    ]
    containers = [line.strip() for line in lines if re.search(r"\bdocker (run|exec)\b", line)]
    # Native PostgreSQL commands, the detached start and the health poll have no own bound.
    assert [line for line in containers if not line.startswith("bounded ")] == [
        "docker run --rm --user 0 --entrypoint /bin/sh \\",
        "docker run -d --name runtime-database --network runtime-qualification \\",
        "if docker exec runtime-database pg_isready -U postgres -d qualification; then",
        "docker run -d --name runtime-candidate --network runtime-qualification \\",
        "if docker exec runtime-candidate python -m ci_coordinator.runtime.healthcheck; then",
    ]


@pytest.mark.parametrize(("expired", "status"), [(False, 0), (True, 124)])
def test_recorder_keeps_duration_and_status_of_passed_and_expired_commands(
    tmp_path: Path, expired: bool, status: int
) -> None:
    bash = shutil.which("bash")
    assert bash is not None, "Workflow shell witness requires bash"
    recorder = re.search(
        r"^bounded\(\) \{\n.*?^\}\n", _qualification_script(), re.MULTILINE | re.DOTALL
    )
    assert recorder is not None
    fake = tmp_path / "timeout"
    fake.write_text(
        '#!/bin/sh\ntest "$1" = 90 || exit 64\nshift\n"$@"\n' + ("exit 124\n" if expired else ""),
        encoding="utf-8",
    )
    fake.chmod(0o755)
    result = spawn(
        bash,
        (
            "-c",
            'set -euo pipefail\nroot="$1"\n'
            + recorder.group()
            + 'bounded migration-current 90 printf "%s\\n" revision > "${root}/migration.txt"\n'
            "printf 'continued\\n'\n",
            "bash",
            str(tmp_path),
        ),
        cwd=ROOT,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        timeout_seconds=10,
        max_buffer=4096,
    )
    assert result.error is None and result.status == status, result
    assert result.stdout == ("" if expired else "continued\n")
    assert (tmp_path / "migration.txt").read_text() == "revision\n"
    records = (tmp_path / "command-durations.jsonl").read_text().splitlines()
    assert len(records) == 1
    record = json.loads(records[0])
    assert type(record.pop("elapsedSeconds")) is int
    assert record == {"command": "migration-current", "limitSeconds": 90, "status": status}


def test_qualification_preserves_command_durations_with_its_results() -> None:
    workflow: dict[str, Any] = YAML(typ="safe").load(
        (ROOT / ".github/workflows/runtime-image-qualification.yml").read_text()
    )
    preserve = workflow["jobs"]["qualify"]["steps"][-1]
    assert preserve["if"] == "always()"
    assert (
        "${{ runner.temp }}/qualification/command-durations.jsonl"
        in preserve["with"]["path"].splitlines()
    )


@pytest.mark.parametrize(
    "source",
    [
        "",
        "Application shutdown complete.\n",
        '{"message":"Application shutdown complete."}\n',
        '{"event":"other","level":"INFO","reason":"shutdown_complete"}\n',
        '{"event":"server_log","level":"ERROR","reason":"shutdown_complete"}\n',
        '{"event":"server_log","level":"INFO","reason":"shutdown_waiting"}\n',
        '{"event":"server_log","level":"ERROR","reason":"shutdown_failed"}\n',
        SUCCESS + '{"event":"server_log","level":"ERROR","reason":"shutdown_failed"}\n',
        SUCCESS + "not-json\n",
        SUCCESS + "[]\n",
        SUCCESS + "null\n",
    ],
)
def test_exact_runtime_shutdown_query_rejects_missing_or_contradictory_success(
    source: str,
) -> None:
    workflow: dict[str, Any] = YAML(typ="safe").load(
        (ROOT / ".github/workflows/runtime-image-qualification.yml").read_text()
    )
    step = next(
        step
        for step in workflow["jobs"]["qualify"]["steps"]
        if step.get("name") == "Qualify read-only runtime and PostgreSQL TLS"
    )
    query = step["env"]["SHUTDOWN_LOG_QUERY"]
    assert type(query) is str
    command = 'jq -e -s "${SHUTDOWN_LOG_QUERY}" "${root}/shutdown.log" > /dev/null'
    assert command in step["run"]
    assert step["run"].index('test -s "${root}/shutdown.log"') < step["run"].index(command)
    assert step["run"].index('test "$(wc -c < "${root}/shutdown.log")" -le 1048576') < step[
        "run"
    ].index(command)
    executable = shutil.which("jq")
    assert executable is not None, "Native runtime qualification witness requires jq"

    positive = spawn(
        executable,
        ("-e", "-s", query),
        cwd=ROOT,
        env={},
        input_text=SUCCESS,
        timeout_seconds=5,
        max_buffer=4096,
    )
    assert positive.error is None and positive.status == 0, positive
    assert positive.stdout.strip() == "true"

    negative = spawn(
        executable,
        ("-e", "-s", query),
        cwd=ROOT,
        env={},
        input_text=source,
        timeout_seconds=5,
        max_buffer=4096,
    )
    assert negative.error is None, negative
    assert negative.status is not None and negative.status != 0, negative

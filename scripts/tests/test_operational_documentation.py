from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import sys
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
from markdown_it import MarkdownIt
from ruamel.yaml import YAML
from scripts.bounded_process import CommandResult, spawn
from scripts.python_witness import _COVERAGE_TIMEOUT_SECONDS

from ci_coordinator.api.http.routers.control_plane_identity import KEYCLOAK_LOGIN_START_PATH
from ci_coordinator.ci_economics.sources import MAX_PROVIDER_SOURCES_PER_REPOSITORY
from ci_coordinator.config_control import ValidatedEpochDraft, admit_policy_document
from ci_coordinator.config_control.planning_projection import project_dynamic_ci_planning
from ci_coordinator.control_plane_identity.activity_query import BUSINESS_ACTIONS
from ci_coordinator.persistence.connection import validate_postgres_url
from ci_coordinator.planning_core.omission_proof import catalog_permits_omission
from ci_coordinator.repo_context.dependency_graph_codec import DEPENDENCY_GRAPH_PATH
from ci_coordinator.runtime_settings.admission import _CONNECTED_FIELDS, _ENFORCING_FIELDS

ROOT = Path(__file__).resolve().parents[2]
POLICY_GUIDE = "manage-repository-policy.md"
EPOCH = "a" * 64
PREVIOUS_EPOCH = "b" * 64
MANIFEST = "proposal:" + "c" * 32
REVIEW_OPERATION = 'review-witness-"selected"-001'
SYNTHETIC_VALUES = (
    "documentation-workload-witness-not-a-real-credential",
    "documentation-metrics-witness-not-a-real-credential",
)

# This executable records the real shell argv but has no HTTP implementation.
CURL_RECORDER = r"""
import argparse
import json
import os
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
for option in ("disable", "fail-with-body", "silent", "show-error", "get"):
    parser.add_argument("--" + option, action="store_true")
for option in ("request", "data", "output", "dump-header", "write-out"):
    parser.add_argument("--" + option)
parser.add_argument("--header", action="append", default=[])
parser.add_argument("--data-urlencode", action="append", default=[])
parser.add_argument("url")
args = parser.parse_args()
assert sys.argv[1] == "--disable"
header_files = [value[1:] for value in args.header if value.startswith("@")]
for path in header_files:
    lines = Path(path).read_text().splitlines()
    assert len(lines) == 1 and lines[0].startswith("Authorization: Bearer ")
body = None
if args.data is not None:
    assert args.data.startswith("@")
    body = json.loads(Path(args.data[1:]).read_text())
record = {
    "argv": sys.argv[1:], "headers": args.header, "body": body,
    "method": args.request or "GET", "url": args.url,
}
with Path(os.environ["HTTP_LOG"]).open("a") as stream:
    stream.write(json.dumps(record) + "\n")
if args.url.endswith("/epochs"):
    response = {"epochId": "a" * 64}
elif args.url.endswith(("/activations", "/rollbacks")):
    response = {"revision": 42}
else:
    response = {"active": None, "epochs": [], "nextCursor": "d" * 64}
raw = json.dumps(response) + "\n"
if os.environ.get("MALFORMED_RESPONSE") == "1":
    raw = "not-json\n"
if args.output:
    Path(args.output).write_text(raw)
else:
    sys.stdout.write(raw)
if args.dump_header:
    Path(args.dump_header).write_text("HTTP/1.1 200 OK\n")
sys.exit(int(os.environ.get("HTTP_EXIT", "0")))
"""


def _blocks(name: str, heading: str | None = None, *, language: str = "sh") -> list[str]:
    tokens = MarkdownIt("commonmark").parse((ROOT / "docs/how-to" / name).read_text())
    section = ""
    blocks: list[str] = []
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            section = tokens[index + 1].content
        if token.type != "fence" or token.info != language:
            continue
        if heading is None or section == heading:
            blocks.append(token.content)
    assert blocks
    return blocks


@pytest.fixture
def environment(tmp_path: Path) -> dict[str, str]:
    assert shutil.which("bash") is not None, "Native documentation witness requires bash"
    assert shutil.which("jq") is not None, "Native documentation witness requires jq"
    commands = tmp_path / "bin"
    commands.mkdir()
    recorder = commands / "curl"
    recorder.write_text(f"#!{sys.executable}\n" + CURL_RECORDER)
    recorder.chmod(0o700)
    private = tmp_path / "private headers"
    private.mkdir(mode=0o700)
    workload_header = private / "workload.header"
    metrics_header = private / "metrics.header"
    for header, value in zip((workload_header, metrics_header), SYNTHETIC_VALUES, strict=True):
        header.write_text(f"Authorization: Bearer {value}\n")
        header.chmod(0o600)
    (tmp_path / "config.example.yaml").write_text("schemaVersion: fixture-only\n")
    return {
        "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "HTTP_LOG": str(tmp_path / "http.jsonl"),
        "CONTROL_PLANE_HEADER_FILE": str(workload_header),
        "METRICS_HEADER_FILE": str(metrics_header),
        "COORDINATOR_URL": "https://coordinator.example.invalid",
        "INSTALLATION_ID": "101",
        "REPOSITORY_ID": "202",
        "PROPOSAL_MANIFEST_ID": MANIFEST,
        "REVIEW_OPERATION_ID": REVIEW_OPERATION,
        "epoch_id": EPOCH,
        "reviewed_epoch_id": EPOCH,
        "expected_revision": "null",
        "operation_id": "activation-witness-001",
        "active_revision": "999",
    }


def _run(tmp_path: Path, environment: dict[str, str], script: str) -> CommandResult:
    result = spawn(
        "bash",
        ("--noprofile", "--norc", "-s"),
        cwd=tmp_path,
        env=environment,
        input_text=script,
        max_buffer=128 * 1024,
        timeout_seconds=15,
    )
    assert result.failure_kind is None, result
    assert result.status == 0, result
    assert all(value not in result.stdout + result.stderr for value in SYNTHETIC_VALUES)
    return result


def _requests(environment: dict[str, str]) -> list[dict[str, object]]:
    path = Path(environment["HTTP_LOG"])
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _activation_script(*, errexit: bool = False) -> str:
    setup = _blocks(POLICY_GUIDE, "Preconditions")[1]
    activation = _blocks(POLICY_GUIDE, "Activate the Epoch")[1]
    return (
        ("set -e\n" if errexit else "")
        + setup
        + activation
        + "printf 'parent-continued:%s\\n' \"${active_revision-unset}\"\n"
    )


def _assert_private(directory: Path) -> None:
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for path in directory.iterdir():
        assert path.is_file() and not path.is_symlink()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def _assert_transport(requests: list[dict[str, object]], header: str) -> None:
    assert all(value not in json.dumps(requests) for value in SYNTHETIC_VALUES)
    for request in requests:
        args = cast(list[str], request["argv"])
        assert args[0] == "--disable"
        assert "--fail-with-body" in args
        assert not any(
            arg.startswith(("--retry", "--trace", "--location", "--follow"))
            or arg in {"-L", "-v", "--verbose", "--insecure", "-k"}
            for arg in args
        )
        headers = cast(list[str], request["headers"])
        assert headers == (
            [f"@{header}", "Content-Type: application/json"]
            if request["method"] == "POST"
            else [f"@{header}"]
        )


def test_requester_and_measurement_examples_share_an_explicit_trusted_pair() -> None:
    plan_url = "https://coordinator.example.test/api/v1/dynamic-ci/plan"
    prefix = "# CI_COORDINATOR_OIDC_AUDIENCE="
    examples = [
        line.removeprefix(prefix)
        for line in (ROOT / ".env.example").read_text().splitlines()
        if line.startswith(prefix)
    ]
    assert examples == [plan_url]
    guide = (ROOT / "docs/how-to/measure-and-compare-ci.md").read_text()
    blocks = [
        token.content
        for token in MarkdownIt("commonmark").parse(guide)
        if token.type == "fence" and token.info == "dotenv"
    ]
    assert len(blocks) == 1
    assignments = dict(word.split("=", 1) for word in shlex.split(blocks[0], comments=True))
    assert assignments == {
        "CI_COORDINATOR_OIDC_AUDIENCE": plan_url,
        "CI_COORDINATOR_PLAN_URL": plan_url,
        "COORDINATOR_PLAN_AUDIENCE": plan_url,
        "COORDINATOR_URL": "https://coordinator.example.test",
    }
    commands = _blocks("measure-and-compare-ci.md", "3. Measure A Command")
    [reporter] = [command for command in commands if ".ci-coordinator/measure.py" in command]
    argv = shlex.split(reporter)
    assert argv[argv.index("--endpoint") + 1] == "$COORDINATOR_URL"
    assert argv[argv.index("--audience") + 1] == "$COORDINATOR_PLAN_AUDIENCE"


def test_local_guide_mise_floor_matches_manifest() -> None:
    manifest = tomllib.loads((ROOT / "mise.toml").read_text())
    guide = (ROOT / "docs/how-to/evaluate-locally.md").read_text()
    versions = re.findall(r"mise (\d+\.\d+\.\d+) or newer", guide)
    assert versions == [manifest["min_version"]]
    assert "[`mise.toml`](../../mise.toml)" in guide


def test_workflow_guide_states_the_coverage_limit_of_the_full_check() -> None:
    guide = " ".join((ROOT / "docs/how-to/development-workflows.md").read_text().split())
    assert f"stops after {_COVERAGE_TIMEOUT_SECONDS:,.0f} seconds" in guide
    assert f"`timed out after {_COVERAGE_TIMEOUT_SECONDS:g} seconds`" in guide


def test_documentation_index_links_every_guide() -> None:
    index = (ROOT / "docs/INDEX.md").read_text()
    guides = {path.name for path in (ROOT / "docs/how-to").glob("*.md")}
    assert guides
    assert guides == set(re.findall(r"\]\(how-to/([^)#]+)\)", index))


@pytest.mark.parametrize("name", ["measure-and-compare-ci.md", "observe-repository-runs.md"])
def test_guides_state_the_admitted_source_limit(name: str) -> None:
    guide = (ROOT / "docs/how-to" / name).read_text()
    assert f"{MAX_PROVIDER_SOURCES_PER_REPOSITORY:,} retained" in " ".join(guide.split())


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/how-to/coordinate-this-repository.md",
        "docs/how-to/manage-repository-policy.md",
        "docs/how-to/run-shadow-pilot.md",
        "docs/target-repository-migration.md",
    ],
)
def test_guides_state_that_a_dynamic_policy_cannot_be_activated_yet(path: str) -> None:
    guide = ROOT / path
    roadmap = os.path.relpath(ROOT / "ROADMAP.md", guide.parent)
    paragraphs = [
        token.content
        for token in MarkdownIt("commonmark").parse(guide.read_text())
        if token.type == "inline"
    ]
    assert any("`dynamicCi`" in text and f"[CI-018]({roadmap})" in text for text in paragraphs), (
        f"{path} promises candidate plans without their activation limit"
    )
    # Closing CI-018 must remove the limit from every guide above.
    assert "\n| CI-018 | **open** " in (ROOT / "ROADMAP.md").read_text()


def test_shadow_pilot_names_the_policy_that_can_omit_a_check() -> None:
    guide = (ROOT / "docs/how-to/run-shadow-pilot.md").read_text()
    policy = YAML(typ="safe").load((ROOT / "config.example.yaml").read_text())
    obligations = policy["repository"]["dynamicCi"]["obligations"]
    assert "`config.example.yaml` does not qualify" in guide
    assert not _permits_omission(policy)

    for setting in ("`omitAllowed: false`", "`omitAllowed: true`", f"`{DEPENDENCY_GRAPH_PATH}`"):
        assert setting in guide
    responsibility = {"paths": [DEPENDENCY_GRAPH_PATH], "riskClasses": []}
    obligations.append(
        {**obligations[0], "obligationId": "graph", "responsibility": responsibility}
    )
    assert not _permits_omission(policy)
    obligations[0]["omitAllowed"] = True
    assert _permits_omission(policy)

    assert "`planningEnabled: true`" in guide
    policy["repository"]["dynamicCi"]["planningEnabled"] = False
    assert not _permits_omission(policy)


def _permits_omission(policy: object) -> bool:
    draft = admit_policy_document(json.dumps(policy).encode(), "json")
    assert isinstance(draft, ValidatedEpochDraft)
    planning = project_dynamic_ci_planning(draft)
    return planning is not None and catalog_permits_omission(planning.validation_catalog)


@pytest.mark.parametrize(
    "path",
    [
        "docs/architecture/modules/config-control.md",
        "docs/how-to/coordinate-this-repository.md",
        "docs/how-to/review-workflow-proposal.md",
        "docs/how-to/run-shadow-pilot.md",
    ],
)
def test_guides_state_that_policy_rules_are_recorded_but_not_evaluated(path: str) -> None:
    guide = ROOT / path
    roadmap = os.path.relpath(ROOT / "ROADMAP.md", guide.parent)
    text = " ".join(guide.read_text().split())
    assert f"open work under [CI-073]({roadmap})" in text, (
        f"{path} describes policy rules without saying that they are not evaluated"
    )
    assert "\n| CI-073 | **open** " in (ROOT / "ROADMAP.md").read_text()


@pytest.mark.parametrize("errexit", [False, True])
def test_mismatched_epoch_sends_nothing_and_parent_continues(
    tmp_path: Path, environment: dict[str, str], errexit: bool
) -> None:
    environment["reviewed_epoch_id"] = PREVIOUS_EPOCH
    result = _run(tmp_path, environment, _activation_script(errexit=errexit))
    assert "parent-continued:unset" in result.stdout
    assert "Epoch mismatch; no activation sent." in result.stderr
    assert _requests(environment) == []
    [directory] = list(tmp_path.glob("ci-policy.*"))
    assert list(directory.iterdir()) == []


@pytest.mark.parametrize("revision", ["null", "7"])
def test_matching_epoch_preserves_exact_activation_request(
    tmp_path: Path, environment: dict[str, str], revision: str
) -> None:
    environment["expected_revision"] = revision
    result = _run(tmp_path, environment, _activation_script(errexit=True))
    assert "parent-continued:42" in result.stdout
    [request] = _requests(environment)
    assert request["method"] == "POST"
    assert request["url"] == "https://coordinator.example.invalid/api/v1/config/activations"
    assert request["body"] == {
        "schemaVersion": "ci-config-epoch-activation/v2",
        "installationId": 101,
        "repositoryId": 202,
        "targetEpochId": EPOCH,
        "proposalManifestId": MANIFEST,
        "reviewOperationId": REVIEW_OPERATION,
        "expectedRevision": json.loads(revision),
        "operationId": "activation-witness-001",
    }
    _assert_transport([request], environment["CONTROL_PLANE_HEADER_FILE"])
    [directory] = list(tmp_path.glob("ci-policy.*"))
    _assert_private(directory)
    assert json.loads((directory / "activation.response.json").read_text()) == {"revision": 42}


@pytest.mark.parametrize("selector", [None, ""])
@pytest.mark.parametrize("errexit", [False, True])
def test_missing_review_selector_sends_nothing_and_parent_continues(
    tmp_path: Path, environment: dict[str, str], selector: str | None, errexit: bool
) -> None:
    if selector is None:
        del environment["REVIEW_OPERATION_ID"]
    else:
        environment["REVIEW_OPERATION_ID"] = selector
    result = _run(tmp_path, environment, _activation_script(errexit=errexit))
    assert "parent-continued:unset" in result.stdout
    assert _requests(environment) == []
    [directory] = list(tmp_path.glob("ci-policy.*"))
    _assert_private(directory)
    assert not (directory / "activation.response.json").exists()


def test_body_construction_failure_cannot_reach_http(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    environment["expected_revision"] = "not-json"
    result = _run(tmp_path, environment, _activation_script(errexit=True))
    assert "parent-continued:unset" in result.stdout
    assert _requests(environment) == []


@pytest.mark.parametrize(("exit_code", "malformed"), [("22", "0"), ("28", "0"), ("0", "1")])
def test_failed_or_malformed_receipt_is_retained_without_revision_or_retry(
    tmp_path: Path, environment: dict[str, str], exit_code: str, malformed: str
) -> None:
    environment.update(HTTP_EXIT=exit_code, MALFORMED_RESPONSE=malformed)
    result = _run(tmp_path, environment, _activation_script(errexit=True))
    assert "parent-continued:unset" in result.stdout
    [request] = _requests(environment)
    [directory] = list(tmp_path.glob("ci-policy.*"))
    _assert_private(directory)
    body = json.loads((directory / "activation.request.json").read_text())
    assert body == request["body"]
    assert body["schemaVersion"] == "ci-config-epoch-activation/v2"
    assert body["reviewOperationId"] == REVIEW_OPERATION
    assert (directory / "activation.response.json").read_text()


def test_policy_guide_all_requests_use_private_files_and_unique_workspaces(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    script = "\n".join(_blocks(POLICY_GUIDE))
    script = script.replace(
        "/deployment-owned/control-plane-authorization.header",
        shlex.quote(environment["CONTROL_PLANE_HEADER_FILE"]),
    ).replace("replace-with-target-epoch-from-the-same-reviewed-proposal", EPOCH)
    script = script.replace("replace-with-retained-64-character-epoch-id", PREVIOUS_EPOCH)
    script = script.replace("replace-with-operation-id-from-the-selected-review", REVIEW_OPERATION)
    for _ in range(2):
        _run(tmp_path, environment, "set -e\n" + script)
    directories = list(tmp_path.glob("ci-policy.*"))
    assert len(directories) == 2
    for directory in directories:
        _assert_private(directory)
        assert len(list(directory.iterdir())) == 12
    requests = _requests(environment)
    assert len(requests) == 14
    _assert_transport(requests, environment["CONTROL_PLANE_HEADER_FILE"])
    first = requests[:7]
    assert [request["method"] for request in first] == ["POST"] * 4 + ["GET"] * 3
    assert [cast(str, request["url"]).rsplit("/", 1)[-1] for request in first] == [
        "validations",
        "epochs",
        "activations",
        "rollbacks",
        "status?limit=20",
        "status",
        "source",
    ]
    assert first[1]["body"] == {
        "schemaVersion": "ci-config-epoch-registration/v1",
        "sourceFormat": "yaml-1.2",
        "source": "schemaVersion: fixture-only\n",
        "operationId": "register-policy-001",
    }
    assert first[2]["body"] == {
        "schemaVersion": "ci-config-epoch-activation/v2",
        "installationId": 100,
        "repositoryId": 200,
        "targetEpochId": EPOCH,
        "proposalManifestId": "proposal:replace-with-32-lowercase-hex-characters",
        "reviewOperationId": REVIEW_OPERATION,
        "expectedRevision": None,
        "operationId": "activate-policy-001",
    }
    assert first[3]["body"] == {
        "schemaVersion": "ci-config-epoch-rollback/v1",
        "installationId": 100,
        "repositoryId": 200,
        "targetEpochId": PREVIOUS_EPOCH,
        "expectedRevision": 42,
        "operationId": "rollback-policy-001",
        "reason": "Restore the last admitted policy after failed shadow validation.",
    }


def test_metrics_probe_uses_file_header_without_bearer_argv(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    metrics_header = Path(environment["METRICS_HEADER_FILE"])
    workload_header = Path(environment["CONTROL_PLANE_HEADER_FILE"])
    assert metrics_header != workload_header
    assert metrics_header.read_bytes() != workload_header.read_bytes()
    script, _sign_in = _blocks("deploy-container.md", "5. Probe And Admit The Instance")
    script = script.replace(
        "/deployment-owned/metrics-authorization.header",
        shlex.quote(environment["METRICS_HEADER_FILE"]),
    )
    _run(tmp_path, environment, script)
    requests = _requests(environment)
    assert [request["url"] for request in requests] == [
        f"http://127.0.0.1:3000/{path}" for path in ("healthz", "metrics", "readyz", "workbench")
    ]
    _assert_transport([requests[1]], environment["METRICS_HEADER_FILE"])
    assert all(requests[index]["headers"] == [] for index in (0, 2, 3))
    assert all(value not in json.dumps(requests) for value in SYNTHETIC_VALUES)


def test_sign_in_probe_reports_the_login_redirect_without_following_it(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    _probes, script = _blocks("deploy-container.md", "5. Probe And Admit The Instance")
    _run(tmp_path, environment, script)
    [request] = _requests(environment)
    assert (request["method"], request["url"], request["headers"]) == (
        "GET",
        f"http://127.0.0.1:3000{KEYCLOAK_LOGIN_START_PATH}",
        [],
    )
    arguments = cast(list[str], request["argv"])
    assert arguments[arguments.index("--write-out") + 1] == "%{http_code} %{redirect_url}\\n"
    assert not {"--location", "--insecure"} & set(arguments)


def test_database_dsn_examples_verify_the_server() -> None:
    sources = [*(ROOT / "docs/how-to").glob("*.md"), ROOT / ".env.example"]
    examples = {
        path.name: dsns
        for path in sources
        if (dsns := re.findall(r"postgresql\+psycopg://[^'`\s]+", path.read_text()))
    }
    assert {"deploy-container.md", ".env.example"} <= examples.keys()
    for name, dsns in examples.items():
        for dsn in dsns:
            query = validate_postgres_url(dsn).query
            assert query.get("sslmode") == "verify-full", f"{name}: {dsn}"
            assert str(query.get("sslrootcert")).startswith("/"), f"{name}: {dsn}"
    [migration, runtime] = [
        validate_postgres_url(dsn).query["sslrootcert"] for dsn in examples["deploy-container.md"]
    ]
    assert migration == runtime
    commands = [
        block
        for block in _blocks("deploy-container.md")
        if "--env CI_COORDINATOR_MIGRATION_DATABASE_DSN" in block
    ]
    assert len(commands) == 3
    assert all(f"dst={migration},readonly" in command for command in commands)


def test_emergency_restart_lists_every_setting_that_only_enforcing_mode_admits() -> None:
    [settings] = _blocks("deploy-container.md", "9. Stop Or Roll Back", language="text")
    assert sorted(settings.split()) == sorted(_ENFORCING_FIELDS - _CONNECTED_FIELDS)


def test_activity_contract_lists_every_business_event_type() -> None:
    contract = (ROOT / "docs/features/administrator-activity-product.md").read_text()
    assert "\n```text\n" + "\n".join(BUSINESS_ACTIONS) + "\n```\n" in contract


def test_trigger_policy_lists_the_events_of_every_workflow() -> None:
    policy = (ROOT / "docs/features/ci-trigger-policy.md").read_text()
    table = policy.split("\n## Decision\n\n")[1].split("\n\n")[0]
    documented = {
        name: set(automatic.split(", ")) | {explicit}
        for name, automatic, explicit in (
            [cell.strip() for cell in row.replace("`", "").strip("|").split("|")]
            for row in table.splitlines()[2:]
        )
    }
    actual = {}
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        workflow = YAML(typ="safe").load(path.read_text())
        started = {name: value for name, value in workflow["on"].items() if name != "workflow_call"}
        labels = {_event_label(name, value) for name, value in started.items()}
        if labels:
            actual[workflow["name"]] = labels if len(labels) > 1 else labels | {"None"}
    assert documented == actual


def _event_label(name: str, filters: Any) -> str:
    if name == "workflow_dispatch" or not filters:
        return name
    [entry] = filters if isinstance(filters, list) else [filters]
    [value] = entry.values()
    return f"{name}: {value if isinstance(value, str) else ', '.join(value)}"

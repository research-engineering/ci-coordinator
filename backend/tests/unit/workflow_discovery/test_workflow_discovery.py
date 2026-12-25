from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.execution_orchestration import parse_target_execution_registry
from ci_coordinator.github_ingestion import load_bundled_profile
from ci_coordinator.workflow_discovery import (
    AdoptionTargetJob,
    AdoptionTargetProjection,
    AdoptionTargetWorkflow,
)
from ci_coordinator.workflow_discovery._syntax_fields import PROPOSAL_EVENT_ACTIONS
from ci_coordinator.workflow_discovery._yaml_preflight import preflight_yaml_events
from ci_coordinator.workflow_discovery.evidence import Fact, Unknown
from ci_coordinator.workflow_discovery.graph import analyze_call_graph
from ci_coordinator.workflow_discovery.outcomes import (
    SnapshotAnalysisOutcome,
    WorkflowDiscoveryCompleted,
    WorkflowDiscoveryForbidden,
)
from ci_coordinator.workflow_discovery.parser import parse_workflow
from ci_coordinator.workflow_discovery.service import (
    WorkflowDiscoveryService,
    analyze_workflow_snapshot,
)
from ci_coordinator.workflow_discovery.source import (
    RepositoryIdentity,
    RepositoryWorkflowSnapshot,
    WorkflowSource,
    WorkflowSourceFailure,
    git_blob_sha1,
)
from ci_coordinator.workflow_discovery.summary import ParsedWorkflow, WorkflowParseFailure

SCOPE = RepositoryScope(7, 11)
REVISION = "a" * 40
REPO_ROOT = Path(__file__).resolve().parents[4]


def test_parser_closes_every_predicate_without_retaining_run_content() -> None:
    source = _source(
        """\
name: CI
on:
  push:
permissions:
  contents: read
jobs:
  test:
    name: Full CI
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo do-not-return-this-value
"""
    )

    result = parse_workflow(
        source,
        scope=SCOPE,
        revision=REVISION,
        default_branch="master",
    )

    assert isinstance(result, ParsedWorkflow)
    assert len(result.facts) + len(result.unknowns) == 35
    assert result.summary.triggers == ("push",)
    assert result.summary.jobs[0].provider_signal_name == "Full CI"
    assert "do-not-return-this-value" not in repr(result)
    assert all(item.provenance.location.line >= 1 for item in result.facts)
    assert all(item.provenance.location.line >= 1 for item in result.unknowns)


@pytest.mark.parametrize(
    ("document", "code"),
    [
        ("jobs: &jobs {}\ncopy: *jobs\n", "anchor_forbidden"),
        ("jobs: {}\njobs: {}\n", "duplicate_key"),
        ("name: !unsafe value\njobs: {}\n", "custom_tag_forbidden"),
        ("jobs: {}\n---\njobs: {}\n", "multiple_documents"),
    ],
)
def test_parser_rejects_non_json_yaml_features(document: str, code: str) -> None:
    result = parse_workflow(
        _source(document),
        scope=SCOPE,
        revision=REVISION,
        default_branch="master",
    )

    assert isinstance(result, WorkflowParseFailure)
    assert result.code == code
    assert result.unknown.reason == code


@pytest.mark.parametrize(
    ("document", "code", "line", "column"),
    [
        ("%YAML 1.0\n---\njobs: {}\n", "invalid_syntax", 1, 1),
        ("%YAML 1.1\n---\njobs: {}\n", "invalid_yaml_version", 2, 1),
        ("%YAML 1.3\n---\njobs: {}\n", "invalid_syntax", 1, 1),
        (f"%YAML 1.{'9' * 5_000}\n---\njobs: {{}}\n", "invalid_syntax", 1, 1),
        ("jobs:\n%YAML 1.3\n---\n", "invalid_syntax", 2, 1),
        ('jobs: {}\nname: "\\U00110000"\n', "invalid_syntax", 2, 5),
        ('name: "\\ud83d\\ude80 Deploy"\n', "surrogate_escape_forbidden", 1, 7),
        ('jobs: {}\n"\\ud83d": 1\n', "surrogate_escape_forbidden", 2, 1),
        ("jobs: [\n", "invalid_syntax", 2, 1),
    ],
    ids=(
        "older-version",
        "yaml-1.1",
        "newer-version",
        "oversized-version",
        "late-directive",
        "escape-beyond-unicode",
        "surrogate-value",
        "surrogate-key",
        "unclosed-sequence",
    ),
)
def test_malformed_source_is_an_attributed_unknown_beside_admitted_workflows(
    document: str,
    code: str,
    line: int,
    column: int,
) -> None:
    malformed = _source(document, ".github/workflows/malformed.yml")

    result = _completed(_source(_valid_document()), malformed)

    assert result.report.complete is False
    assert [workflow.path for workflow in result.report.workflows] == [".github/workflows/ci.yml"]
    assert [
        (
            item.reason,
            item.provenance.workflow_path,
            item.provenance.location.line,
            item.provenance.location.column,
        )
        for item in result.report.unknowns
        if item.field == "workflow.document"
    ] == [(code, malformed.path, line, column)]


def test_admitted_yaml_version_and_scalar_escape_remain_projected() -> None:
    document = "%YAML 1.2\n---\n" + _valid_document().replace("Full CI", '"\\U0001F600 CI"')

    result = _completed(_source(document))

    assert result.report.complete is True
    assert result.proposal.selected_job_name == "\U0001f600 CI"


def test_event_preflight_enforces_depth_before_node_composition() -> None:
    failure = preflight_yaml_events(
        "value: [[[1]]]",
        max_events=100,
        max_nodes=100,
        max_depth=2,
        max_scalar_bytes=100,
    )

    assert failure is not None
    assert failure.code == "depth_limit_exceeded"


@pytest.mark.parametrize(
    ("coordinate", "expected_kind", "expected_status", "immutable"),
    [
        (
            f"example/shared/.github/workflows/python.yml@{'b' * 40}",
            "remote",
            "remote",
            True,
        ),
        ("example/shared/.github/workflows/python.yaml@main", "remote", "remote", False),
        ("example/shared/.github/workflows/nested/python.yml@main", "unknown", "invalid", None),
        ("example/shared/.github/workflows/python.yml@", "unknown", "invalid", None),
        ("example/shared/.github/workflows/python.yml@ main", "unknown", "invalid", None),
        (
            f"example/shared/.github/workflows/python.yml@{'b' * 256}",
            "remote",
            "remote",
            False,
        ),
        (
            f"example/shared/.github/workflows/python.yml@{'b' * 257}",
            "unknown",
            "invalid",
            None,
        ),
        ("/shared/.github/workflows/python.yml@main", "unknown", "invalid", None),
    ],
)
def test_remote_workflow_coordinates_use_the_exact_provider_grammar(
    coordinate: str,
    expected_kind: str,
    expected_status: str,
    immutable: bool | None,
) -> None:
    parsed = parse_workflow(
        _source(f"name: CI\non: push\njobs:\n  call:\n    uses: {coordinate}\n"),
        scope=SCOPE,
        revision=REVISION,
        default_branch="master",
    )
    assert isinstance(parsed, ParsedWorkflow)

    edge = analyze_call_graph((parsed,), (parsed.summary.path,)).edges[0]

    assert (edge.kind, edge.status, edge.remote_ref_immutable) == (
        expected_kind,
        expected_status,
        immutable,
    )


def test_forbidden_scope_performs_no_snapshot_read() -> None:
    reader = _Reader(_snapshot(_source(_valid_document())))
    service = _service(_Authorizer(False), reader)

    result = asyncio.run(service(actor="operator", scope=SCOPE, revision=None))

    assert isinstance(result, WorkflowDiscoveryForbidden)
    assert reader.calls == 0


@pytest.mark.parametrize("filename", ["missing.yml", "windows\\ci.yml"])
def test_partial_source_failure_is_incomplete_and_blocks_policy_bytes(filename: str) -> None:
    source = _source(_valid_document())
    failure = WorkflowSourceFailure(
        f".github/workflows/{filename}",
        "b" * 40,
        10,
        "not_found",
    )
    service = _service(_Authorizer(True), _Reader(_snapshot(source, failures=(failure,))))

    result = asyncio.run(service(actor="operator", scope=SCOPE, revision=REVISION))

    assert isinstance(result, WorkflowDiscoveryCompleted)
    assert result.report.complete is False
    assert [
        item.reason for item in result.report.unknowns if item.field == "workflow.document"
    ] == ["source_not_found"]
    assert result.proposal.state == "blocked"
    assert result.proposal.policy_source is None
    assert "inventory_incomplete" in result.proposal.blockers


@pytest.mark.parametrize(
    ("unparsed_filenames", "unread_filenames"),
    [
        (("a.yml", "b.yml"), ()),
        ((), ("a.yml", "b.yml")),
        (("a.yml",), ("b.yml",)),
    ],
    ids=("unparsed", "unread", "mixed"),
)
@pytest.mark.parametrize("admitted", [(), (".github/workflows/ci.yml",)])
def test_every_failed_source_keeps_its_own_unknown(
    unparsed_filenames: tuple[str, ...],
    unread_filenames: tuple[str, ...],
    admitted: tuple[str, ...],
) -> None:
    anchored = "on: push\njobs:\n  test: &job {runs-on: ubuntu-latest, steps: []}\n  copy: *job\n"
    sources = (
        *(_source(_valid_document(), path) for path in admitted),
        *(_source(anchored, f".github/workflows/{name}") for name in unparsed_filenames),
    )
    failures = tuple(
        WorkflowSourceFailure(f".github/workflows/{name}", "b" * 40, 10, "unavailable")
        for name in unread_filenames
    )

    result = _completed(*sources, failures=failures)

    assert result.report.complete is False
    assert tuple(workflow.path for workflow in result.report.workflows) == admitted
    assert sorted(
        (item.provenance.workflow_path, item.reason)
        for item in result.report.unknowns
        if item.field == "workflow.document"
    ) == sorted(
        (
            *((f".github/workflows/{name}", "anchor_forbidden") for name in unparsed_filenames),
            *((f".github/workflows/{name}", "source_unavailable") for name in unread_filenames),
        )
    )
    assert "inventory_incomplete" in result.proposal.blockers


@pytest.mark.parametrize("field", ["workflow.name", "call.target", "workflow.document"])
def test_second_outcome_for_one_predicate_remains_rejected(field: str) -> None:
    report = _completed(
        _source(
            _call_document("./.github/workflows/target.yml"),
            ".github/workflows/caller.yml",
        ),
        _source(_callable_document(), ".github/workflows/target.yml"),
        failures=(
            WorkflowSourceFailure(".github/workflows/unread.yml", "b" * 40, 10, "unavailable"),
        ),
    ).report
    outcomes: tuple[Fact | Unknown, ...] = (*report.facts, *report.unknowns)
    outcome = next(item for item in outcomes if item.field == field)
    contradiction = Unknown.create(
        subject_id=outcome.subject_id,
        category=outcome.category,
        field=field,
        reason="contradicting_outcome",
        criticality="safety",
        provenance=outcome.provenance,
    )

    with pytest.raises(ValueError, match="both asserted and unknown"):
        replace(
            report,
            unknowns=tuple(
                sorted((*report.unknowns, contradiction), key=lambda item: item.unknown_id)
            ),
        )


def test_identical_snapshot_produces_identical_admitted_proposal() -> None:
    snapshot = _snapshot(_source(_valid_document()))
    service = _service(_Authorizer(True), _Reader(snapshot))

    first = asyncio.run(service(actor="operator", scope=SCOPE, revision=None))
    second = asyncio.run(service(actor="operator", scope=SCOPE, revision=None))

    assert isinstance(first, WorkflowDiscoveryCompleted)
    assert isinstance(second, WorkflowDiscoveryCompleted)
    assert first.report.inventory_digest == second.report.inventory_digest
    assert first.proposal.manifest_id == second.proposal.manifest_id
    assert first.proposal.policy_source == second.proposal.policy_source
    assert first.proposal.admission is not None
    assert first.proposal.admission.source_bytes == first.proposal.policy_source


def test_adoption_assessment_is_total_and_fail_closed_without_owner_contract() -> None:
    valid = _source(_valid_document(), ".github/workflows/a-valid.yml")
    invalid = _source("jobs: {}\njobs: {}\n", ".github/workflows/b-invalid.yml")

    result = _completed(valid, invalid)

    assert tuple(item.workflow_path for item in result.adoption_assessments) == (
        valid.path,
        invalid.path,
    )
    assert tuple(item.state for item in result.adoption_assessments) == (
        "full_only",
        "invalid",
    )
    assert result.adoption_assessments[0].blockers == (
        "inventory_incomplete",
        "target_semantic_projection_absent",
    )
    assert result.adoption_assessments[1].recommended_adapter == "none"


def test_adoption_recommends_reusable_shape_without_claiming_selectability() -> None:
    result = _completed(
        _source(
            _call_document(
                f"example/shared/.github/workflows/python.yml@{'b' * 40}",
            )
        )
    )

    assert result.adoption_assessments[0].state == "full_only"
    assert result.adoption_assessments[0].recommended_adapter == "reusable_workflow_set"


def test_owner_registry_is_required_for_selectable_in_place_adoption() -> None:
    result = _completed(
        _source(_adapted_native_document()),
        target_projection=_native_adoption_projection(),
    )
    assessment = result.adoption_assessments[0]

    assert assessment.state == "in_place_job_set"
    assert assessment.recommended_adapter == "in_place_job_set"
    assert assessment.blockers == ()
    assert assessment.required_owner_inputs == ()
    assert result.target_projection.status == "available"


def test_adapted_reusable_jobs_retain_their_structural_adapter_classification() -> None:
    result = _completed(
        _source(
            _adapted_native_document()
            .replace(
                "    runs-on: ubuntu-latest\n    steps: []\n  test:",
                "    uses: example/shared/.github/workflows/lint.yml@main\n  test:",
                1,
            )
            .replace(
                "    runs-on: ubuntu-latest\n    steps: []\n  gate:",
                "    uses: example/shared/.github/workflows/test.yml@main\n  gate:",
                1,
            )
        ),
        target_projection=_native_adoption_projection(),
    )
    assessment = result.adoption_assessments[0]

    assert assessment.state == "reusable_workflow_set"
    assert assessment.recommended_adapter == "reusable_workflow_set"
    assert assessment.blockers == ()


def test_existing_sharded_fixture_has_a_distinct_non_authoritative_state() -> None:
    target_projection = _sharded_fixture_adoption_projection()
    workflow = target_projection.workflows[0]
    document = (REPO_ROOT / "fixtures/target-repository" / workflow.workflow_path).read_text(
        encoding="utf-8"
    )

    result = _completed(
        _source(document, workflow.workflow_path),
        target_projection=target_projection,
    )
    assessment = result.adoption_assessments[0]

    assert assessment.state == "witness_shards"
    assert assessment.recommended_adapter == "none"
    assert assessment.blockers == ()
    assert assessment.required_owner_inputs == ()


@pytest.mark.parametrize(
    ("changed_workflow_paths", "blockers"),
    [
        ((".github/workflows/ci.yml",), ("registered_workflow_content_mismatch",)),
        (
            (".github/workflows/request.yml",),
            ("other_registered_workflow_content_mismatch",),
        ),
        (
            (".github/workflows/ci.yml", ".github/workflows/request.yml"),
            (
                "other_registered_workflow_content_mismatch",
                "registered_workflow_content_mismatch",
            ),
        ),
    ],
)
def test_adoption_rejects_registered_workflow_content_drift(
    changed_workflow_paths: tuple[str, ...],
    blockers: tuple[str, ...],
) -> None:
    projection = _native_adoption_projection(changed_workflow_paths=changed_workflow_paths)

    result = _completed(_source(_adapted_native_document()), target_projection=projection)

    assessment = result.adoption_assessments[0]
    assert (assessment.state, assessment.blockers) == ("full_only", blockers)
    assert assessment.required_owner_inputs == (
        "target registry generated from the current workflows",
    )


@pytest.mark.parametrize("gate_signal_name", ["Different Gate", "Pull Request Gate "])
def test_adoption_rejects_registry_signal_drift(gate_signal_name: str) -> None:
    result = _completed(
        _source(_adapted_native_document()),
        target_projection=_native_adoption_projection(gate_signal_name=gate_signal_name),
    )
    assessment = result.adoption_assessments[0]

    assert assessment.state == "full_only"
    assert assessment.blockers == ("registered_gate_signal_mismatch",)


@pytest.mark.parametrize(
    ("mutation", "blocker"),
    (
        (
            ("    needs: [lint, plan]\n", "    needs: plan\n"),
            "registered_execution_dependencies_mismatch",
        ),
        (
            ("    needs: [lint, plan, test]\n", "    needs: test\n"),
            "registered_gate_dependencies_mismatch",
        ),
        (
            ("    if: always()\n", "    if: success()\n"),
            "registered_gate_condition_unsafe",
        ),
        (
            (
                "  plan:\n    name: Resolve plan\n    needs: plan-request\n",
                (
                    "  rogue:\n    name: Rogue\n    runs-on: ubuntu-latest\n    steps: []\n"
                    "  plan:\n    name: Resolve plan\n    needs: rogue\n"
                ),
            ),
            "registered_plan_dependencies_mismatch",
        ),
        (
            (
                "  gate:\n",
                "  rogue:\n    name: Rogue\n    runs-on: ubuntu-latest\n    steps: []\n  gate:\n",
            ),
            "unregistered_workflow_job_present",
        ),
    ),
)
def test_adoption_rejects_incomplete_or_unsafe_target_topology(
    mutation: tuple[str, str],
    blocker: str,
) -> None:
    document = _adapted_native_document().replace(*mutation)
    result = _completed(
        _source(document),
        target_projection=_native_adoption_projection(),
    )

    assert result.adoption_assessments[0].state == "full_only"
    assert blocker in result.adoption_assessments[0].blockers


@pytest.mark.parametrize(
    ("test_needs", "execution_blockers"),
    [
        ("[lint, plan]", ["registered_execution_job_absent"]),
        (
            "plan",
            ["registered_execution_dependencies_mismatch", "registered_execution_job_absent"],
        ),
    ],
    ids=("present-job-matches", "present-job-differs"),
)
def test_an_absent_execution_job_does_not_hide_another_dependency_mismatch(
    test_needs: str,
    execution_blockers: list[str],
) -> None:
    document = (
        _adapted_native_document()
        .replace("  lint:\n    name: Lint\n", "  format:\n    name: Format\n")
        .replace("    needs: [lint, plan]\n", f"    needs: {test_needs}\n")
    )

    result = _completed(_source(document), target_projection=_native_adoption_projection())

    assert [
        blocker
        for blocker in result.adoption_assessments[0].blockers
        if blocker.startswith("registered_execution_")
    ] == execution_blockers


def test_adoption_rejects_an_extra_gate_dependency_even_when_the_job_exists() -> None:
    document = (
        _adapted_native_document()
        .replace(
            "  gate:\n",
            "  rogue:\n    name: Rogue\n    runs-on: ubuntu-latest\n    steps: []\n  gate:\n",
        )
        .replace(
            "    needs: [lint, plan, test]\n",
            "    needs: [lint, plan, rogue, test]\n",
        )
    )

    result = _completed(
        _source(document),
        target_projection=_native_adoption_projection(),
    )

    assert result.adoption_assessments[0].state == "full_only"
    assert "registered_gate_dependencies_mismatch" in result.adoption_assessments[0].blockers
    assert "unregistered_workflow_job_present" in result.adoption_assessments[0].blockers


def test_explicit_historical_revision_cannot_claim_default_branch_fallback() -> None:
    result = _completed(_source(_valid_document()), explicit_revision=True)

    assert result.report.complete is True
    assert result.proposal.state == "blocked"
    assert result.proposal.blockers == ("default_branch_head_unproven",)


def test_proposal_event_actions_match_the_admitted_webhook_contract() -> None:
    profile = load_bundled_profile()
    admitted = {
        policy.event_name: tuple(action for action in policy.allowed_actions if action is not None)
        for policy in profile.event_actions
    }

    assert (
        tuple((event, admitted[event]) for event, _ in PROPOSAL_EVENT_ACTIONS)
        == PROPOSAL_EVENT_ACTIONS
    )


def test_branch_pattern_metacharacters_cannot_masquerade_as_exact_branch_identity() -> None:
    document = _aggregate_document().replace(
        "  pull_request:\n",
        "  pull_request:\n    branches: ['!main']\n",
    )

    parsed = parse_workflow(
        _source(document),
        scope=SCOPE,
        revision=REVISION,
        default_branch="!main",
    )

    assert isinstance(parsed, ParsedWorkflow)
    coverage = next(
        fact for fact in parsed.facts if fact.field == "workflow.default_branch_ci_events"
    )
    assert coverage.value == ()


@pytest.mark.parametrize("local_prefix", ["./", "$/"])
def test_local_call_graph_resolves_only_same_snapshot_targets_and_detects_cycles(
    local_prefix: str,
) -> None:
    caller = _source(
        _call_document(f"{local_prefix}.github/workflows/target.yml"),
        ".github/workflows/caller.yml",
    )
    target = _source(
        _call_document(f"{local_prefix}.github/workflows/caller.yml"),
        ".github/workflows/target.yml",
    )

    resolved = _completed(caller, _source(_callable_document(), target.path))
    cyclic = _completed(caller, target)

    assert resolved.report.local_graph_closed is True
    assert [(edge.kind, edge.status) for edge in resolved.report.call_edges] == [
        ("local", "resolved")
    ]
    assert cyclic.report.local_graph_closed is False
    assert {edge.status for edge in cyclic.report.call_edges} == {"cycle"}
    assert {item.reason for item in cyclic.report.unknowns if item.field == "call.target"} == {
        "local_call_cycle"
    }
    assert "local_graph_open" in cyclic.proposal.blockers
    with pytest.raises(ValueError, match="exactly one call edge"):
        replace(resolved.report, call_edges=())
    with pytest.raises(ValueError, match="closure"):
        replace(resolved.report, local_graph_closed=False)


@pytest.mark.parametrize("local_prefix", ["./", "$/"])
def test_local_call_graph_classifies_cycles_and_only_overlong_paths(local_prefix: str) -> None:
    long_chain = _call_chain("long", 11, local_prefix)
    limit_chain = _call_chain("limit", 10, local_prefix)
    short_chain = _call_chain("short", 2, local_prefix)
    cycle = (
        _source(
            _call_document(f"{local_prefix}.github/workflows/cycle-b.yml"),
            ".github/workflows/cycle-a.yml",
        ),
        _source(
            _call_document(f"{local_prefix}.github/workflows/cycle-a.yml"),
            ".github/workflows/cycle-b.yml",
        ),
    )

    result = _completed(*long_chain, *limit_chain, *short_chain, *cycle)
    status_by_caller = {edge.caller_workflow_path: edge.status for edge in result.report.call_edges}

    assert {status_by_caller[f".github/workflows/long-{index:02}.yml"] for index in range(10)} == {
        "depth_exceeded"
    }
    assert {status_by_caller[f".github/workflows/limit-{index:02}.yml"] for index in range(9)} == {
        "resolved"
    }
    assert status_by_caller[".github/workflows/short-00.yml"] == "resolved"
    assert {
        status_by_caller[".github/workflows/cycle-a.yml"],
        status_by_caller[".github/workflows/cycle-b.yml"],
    } == {"cycle"}
    assert result.report.local_graph_closed is False
    assert {item.reason for item in result.report.unknowns if item.field == "call.target"} == {
        "local_call_cycle",
        "local_call_depth_exceeded",
    }


@pytest.mark.parametrize("local_prefix", ["./", "$/"])
@pytest.mark.parametrize(
    ("target", "status", "reasons"),
    [
        ("absent", "missing", ["local_call_target_missing"]),
        ("unparsed", "not_analyzed", ["local_call_target_not_analyzed"]),
        ("unread", "not_analyzed", ["local_call_target_not_analyzed"]),
        ("parsed", "resolved", []),
    ],
)
def test_a_local_call_distinguishes_an_absent_target_from_an_unanalyzed_source(
    local_prefix: str,
    target: str,
    status: str,
    reasons: list[str],
) -> None:
    target_path = f".github/workflows/{target}.yml"
    result = _completed(
        _source(_call_document(f"{local_prefix}{target_path}"), ".github/workflows/caller.yml"),
        _source("name: &name Target\non: workflow_call\n", ".github/workflows/unparsed.yml"),
        _source(_callable_document(), ".github/workflows/parsed.yml"),
        failures=(
            WorkflowSourceFailure(".github/workflows/unread.yml", "b" * 40, 10, "unavailable"),
        ),
    )

    report = result.report
    assert [(edge.kind, edge.status, edge.target_path) for edge in report.call_edges] == [
        ("local", status, target_path)
    ]
    assert [item.reason for item in report.unknowns if item.field == "call.target"] == reasons
    assert (target_path in {source.path for source in report.sources}) is (status != "missing")
    assert report.local_graph_closed is (status == "resolved")
    assert ("local_graph_open" in result.proposal.blockers) is (status != "resolved")


@pytest.mark.parametrize(
    "trigger",
    ["push", "[push, workflow_dispatch]", "{workflow_call: {}, push: {}}", "${{ inputs.on }}"],
)
def test_a_call_resolves_only_to_a_target_that_declares_workflow_call(trigger: str) -> None:
    target = _callable_document().replace("on:\n  workflow_call:\n", f"on: {trigger}\n")
    result = _completed(
        _source(_call_document("./.github/workflows/target.yml"), ".github/workflows/caller.yml"),
        _source(target, ".github/workflows/target.yml"),
    )

    is_callable = "workflow_call" in trigger
    edge = result.report.call_edges[0]
    assert (edge.kind, edge.status, edge.target_path) == (
        "local",
        "resolved" if is_callable else "not_callable",
        ".github/workflows/target.yml",
    )
    assert result.report.local_graph_closed is is_callable
    assert ("local_graph_open" in result.proposal.blockers) is not is_callable
    assert [item.reason for item in result.report.unknowns if item.field == "call.target"] == (
        [] if is_callable else ["local_call_target_not_callable"]
    )


@pytest.mark.parametrize(("direct_calls", "within_limit"), [(48, True), (49, False)])
def test_a_call_tree_counts_unique_local_and_remote_workflows_per_caller(
    direct_calls: int,
    within_limit: bool,
) -> None:
    calls = "".join(
        f"  remote-{index}:\n    uses: example/a/.github/workflows/w.yml@v{index % direct_calls}\n"
        for index in range(direct_calls + 1)
    )
    caller = f"on: push\njobs:\n  call:\n    uses: ./.github/workflows/middle.yml\n{calls}"
    middle = "on: workflow_call\njobs:\n  nested: {uses: ./.github/workflows/leaf.yml}\n"

    result = _completed(
        _source(caller, ".github/workflows/caller.yml"),
        _source(middle, ".github/workflows/middle.yml"),
        _source(_callable_document(), ".github/workflows/leaf.yml"),
    )

    statuses: dict[str, set[str]] = {}
    for edge in result.report.call_edges:
        statuses.setdefault(edge.caller_workflow_path, set()).add(edge.status)
    assert statuses == {
        ".github/workflows/caller.yml": (
            {"remote", "resolved"} if within_limit else {"unique_limit_exceeded"}
        ),
        ".github/workflows/middle.yml": {"resolved"},
    }
    assert result.report.local_graph_closed is within_limit
    assert (
        "unique_called_workflow_limit_exceeded" in {item.reason for item in result.report.unknowns}
    ) is not within_limit


@pytest.mark.parametrize(
    ("reference", "kind", "status"),
    [
        ("$/.github/workflows/missing.yml", "local", "missing"),
        ("$/.github/workflows/target.yml@main", "unknown", "invalid"),
        ("$/.github/workflows/nested/target.yml", "unknown", "invalid"),
        ("$/.github/workflows/../target.yml", "unknown", "invalid"),
        ("'./.github/workflows/target.yml '", "unknown", "invalid"),
        ("'example/shared/.github/workflows/target.yml@main '", "unknown", "invalid"),
    ],
)
def test_github_same_repository_calls_reject_unavailable_or_invalid_targets(
    reference: str, kind: str, status: str
) -> None:
    result = _completed(_source(_call_document(reference)))

    assert [(edge.kind, edge.status) for edge in result.report.call_edges] == [(kind, status)]
    assert result.report.local_graph_closed is False
    assert result.proposal.state == "blocked"


@pytest.mark.parametrize(
    ("uses", "blockers"),
    [
        ("''", ("local_graph_open",)),
        (f"./.github/workflows/{'x' * 4_096}.yml", ("local_graph_open",)),
        ("5", ("local_graph_open",)),
        ("null", ("local_graph_open",)),
        ("{path: ./.github/workflows/target.yml}", ("local_graph_open",)),
        ("example/shared/.github/workflows/target.yml@main", ()),
    ],
    ids=("empty", "overlong", "number", "null", "mapping", "retained"),
)
@pytest.mark.parametrize("caller_is_selected", [True, False])
def test_a_declared_call_without_a_retained_target_opens_the_graph(
    uses: str,
    blockers: tuple[str, ...],
    caller_is_selected: bool,
) -> None:
    selected = _aggregate_document()
    called = selected.replace(
        "    name: Lint\n    runs-on: ubuntu-latest\n    steps: []\n",
        f"    name: Lint\n    uses: {uses}\n",
    )
    other = f"on: push\njobs:\n  call:\n    uses: {uses}\n"
    sources = (
        (_source(called),)
        if caller_is_selected
        else (_source(selected), _source(other, ".github/workflows/other.yml"))
    )

    result = _completed(*sources)

    report = result.report
    assert report.complete is True
    assert (report.local_graph_closed, result.proposal.blockers) == (not blockers, blockers)
    unretained = [
        (item.provenance.workflow_path, item.provenance.location.line)
        for item in report.unknowns
        if item.field == "job.uses"
    ]
    if blockers:
        line = (called if caller_is_selected else other).splitlines().index(f"    uses: {uses}") + 1
        assert (report.call_edges, unretained) == ((), [(sources[-1].path, line)])
        with pytest.raises(ValueError, match="closure"):
            replace(report, local_graph_closed=True)
    else:
        assert ([edge.status for edge in report.call_edges], unretained) == (["remote"], [])


@pytest.mark.parametrize("local_prefix", ["./", "$/"])
@pytest.mark.parametrize("filename", ["target@release.yml", "target@nightly.yaml"])
def test_same_repository_call_cannot_admit_ambiguous_ref_suffix_as_a_filename(
    local_prefix: str,
    filename: str,
) -> None:
    target = f".github/workflows/{filename}"
    result = _completed(
        _source(_call_document(f"{local_prefix}{target}")),
        _source(_callable_document(), target),
    )

    assert [(edge.kind, edge.status) for edge in result.report.call_edges] == [
        ("unknown", "invalid")
    ]
    assert not any(fact.field == "call.target" for fact in result.report.facts)
    assert result.report.local_graph_closed is False
    assert "local_graph_open" in result.proposal.blockers


@pytest.mark.parametrize(
    ("case", "expected_events", "expected_job_id"),
    [
        ("single", ("push",), "test"),
        ("unicode-signal", ("push",), "test"),
        ("transitive", ("pull_request",), "gate"),
        ("all-events", ("merge_group", "pull_request", "push"), "gate"),
        ("filtered", ("pull_request",), "gate"),
    ],
)
def test_proposal_accepts_only_static_manual_fallback_topologies(
    case: str,
    expected_events: tuple[str, ...],
    expected_job_id: str,
) -> None:
    result = _completed(_source(_reviewable_document(case)))

    assert result.proposal.state == "reviewable"
    assert result.proposal.selected_events == expected_events
    assert result.proposal.selected_job_id == expected_job_id
    assert result.proposal.policy_source is not None
    policy = json.loads(result.proposal.policy_source)
    assert [rule["on"]["event"] for rule in policy["repository"]["rules"]] == list(expected_events)
    assert policy["repository"]["dynamicCi"] is None


@pytest.mark.parametrize(
    ("case", "blocker"),
    [
        ("no-supported-event", "stable_provider_signal_absent"),
        ("no-manual-fallback", "stable_provider_signal_absent"),
        ("path-filtered", "stable_provider_signal_absent"),
        ("path-excluded", "stable_provider_signal_absent"),
        ("tag-filtered", "stable_provider_signal_absent"),
        ("branch-excluded", "stable_provider_signal_absent"),
        ("additional-branch", "stable_provider_signal_absent"),
        ("wrong-default-branch", "stable_provider_signal_absent"),
        ("default-pull-request-actions", "stable_provider_signal_absent"),
        ("incomplete-event-types", "stable_provider_signal_absent"),
        ("merge-group-branch-filter", "stable_provider_signal_absent"),
        ("duplicate-provider-signal", "stable_provider_signal_ambiguous"),
        ("case-variant-provider-signal", "stable_provider_signal_ambiguous"),
        ("unnamed-job-id-provider-signal", "stable_provider_signal_ambiguous"),
        ("dynamic-name-in-another-workflow", "stable_provider_signal_ambiguous"),
        ("blank-name-in-another-workflow", "stable_provider_signal_ambiguous"),
        ("whitespace-variant-provider-signal", "stable_provider_signal_ambiguous"),
        ("no-break-space-variant-provider-signal", "stable_provider_signal_ambiguous"),
        ("ideographic-space-variant-provider-signal", "stable_provider_signal_ambiguous"),
        ("no-break-space-name-in-another-workflow", "stable_provider_signal_ambiguous"),
        ("matrix-name-in-another-workflow", "stable_provider_signal_ambiguous"),
        ("unprojected-matrix-in-another-workflow", "stable_provider_signal_ambiguous"),
        ("called-name-in-another-workflow", "stable_provider_signal_ambiguous"),
        ("matrix-call-in-another-workflow", "stable_provider_signal_ambiguous"),
        ("multiple-candidates", "stable_provider_signal_ambiguous"),
        ("disconnected-job", "stable_provider_signal_absent"),
        ("dependency-cycle", "stable_provider_signal_absent"),
        ("missing-dependency", "stable_provider_signal_absent"),
        ("conditional-sole-job", "stable_provider_signal_absent"),
        ("dependent-sole-job", "stable_provider_signal_absent"),
        ("conditional-terminal", "stable_provider_signal_absent"),
        ("matrix-terminal", "stable_provider_signal_absent"),
        ("reusable-terminal", "stable_provider_signal_absent"),
        ("missing-local-call", "local_graph_open"),
    ],
)
def test_proposal_generation_blocks_every_ambiguous_or_open_inventory(
    case: str,
    blocker: str,
) -> None:
    result = _completed(*_proposal_sources(case))

    assert result.proposal.state == "blocked"
    assert result.proposal.policy_source is None
    assert blocker in result.proposal.blockers


@pytest.mark.parametrize(
    ("signal", "second_job"),
    [
        ("test (3.13)", ""),
        ("test / build", ""),
        ("tests (3.13)", "    strategy: {matrix: {python: ['3.13']}}\n"),
        ("test / build", "    strategy: {matrix: {python: ['3.13']}}\n"),
        ("test (3.13)", "    uses: example/shared/.github/workflows/build.yml@main\n"),
        ("Full CI", '    name: "Full\\u00a0CI"\n'),
    ],
    ids=("native-matrix", "native-call", "other-matrix", "matrix-call", "call-matrix", "inner"),
)
def test_names_that_no_other_job_can_display_remain_reviewable(
    signal: str,
    second_job: str,
) -> None:
    result = _completed(*_sources_with_second_job(signal, second_job))

    assert (result.proposal.state, result.proposal.selected_job_name) == ("reviewable", signal)


@dataclass
class _Authorizer:
    allowed: bool

    async def allows_scope(self, *, actor: str, scope: RepositoryScope) -> bool:
        return self.allowed


@dataclass
class _Reader:
    snapshot: RepositoryWorkflowSnapshot
    calls: int = 0
    admission_held: bool = False

    @asynccontextmanager
    async def read(
        self,
        *,
        scope: RepositoryScope,
        revision: str | None,
    ) -> AsyncGenerator[RepositoryWorkflowSnapshot]:
        self.calls += 1
        self.admission_held = True
        try:
            yield self.snapshot
        finally:
            self.admission_held = False


def _service(authorizer: _Authorizer, reader: _Reader) -> WorkflowDiscoveryService:
    async def analyze(
        snapshot: RepositoryWorkflowSnapshot, default_branch_head: bool
    ) -> SnapshotAnalysisOutcome:
        assert reader.admission_held
        return analyze_workflow_snapshot(snapshot, default_branch_head)

    return WorkflowDiscoveryService(authorizer=authorizer, reader=reader, analysis=analyze)


def _snapshot(
    *sources: WorkflowSource,
    failures: tuple[WorkflowSourceFailure, ...] = (),
    target_projection: AdoptionTargetProjection | None = None,
) -> RepositoryWorkflowSnapshot:
    return RepositoryWorkflowSnapshot.create(
        repository=RepositoryIdentity(SCOPE, "example", "repo", "master"),
        revision=REVISION,
        sources=sources,
        failures=failures,
        target_projection=target_projection,
    )


def _source(
    document: str,
    path: str = ".github/workflows/ci.yml",
) -> WorkflowSource:
    content = document.encode()
    return WorkflowSource(path, git_blob_sha1(content), len(content), content)


def _completed(
    *sources: WorkflowSource,
    explicit_revision: bool = False,
    failures: tuple[WorkflowSourceFailure, ...] = (),
    target_projection: AdoptionTargetProjection | None = None,
) -> WorkflowDiscoveryCompleted:
    result = analyze_workflow_snapshot(
        _snapshot(*sources, failures=failures, target_projection=target_projection),
        not explicit_revision,
    )
    assert isinstance(result, WorkflowDiscoveryCompleted)
    return result


def _native_adoption_projection(
    *,
    gate_signal_name: str = "Pull Request Gate",
    changed_workflow_paths: tuple[str, ...] = (),
) -> AdoptionTargetProjection:
    return AdoptionTargetProjection.available(
        "d" * 64,
        (
            AdoptionTargetWorkflow(
                workflow_path=".github/workflows/ci.yml",
                execution_kind="native-job-set",
                execution_jobs=(
                    AdoptionTargetJob("lint", ("plan",)),
                    AdoptionTargetJob("test", ("lint", "plan")),
                ),
                invocation_job_id="ci-invocation",
                plan_request_job_id="plan-request",
                plan_job_id="plan",
                fallback_job_id=None,
                gate_job_id="gate",
                gate_signal_name=gate_signal_name,
            ),
        ),
        changed_workflow_paths=changed_workflow_paths,
    )


def _sharded_fixture_adoption_projection() -> AdoptionTargetProjection:
    content = (
        REPO_ROOT / "fixtures/target-repository/.ci-coordinator/execution-registry.v1.json"
    ).read_bytes()
    registry = parse_target_execution_registry(content)
    assert registry is not None
    workflow = registry.workflows[0]
    return AdoptionTargetProjection.available(
        registry.registry_hash,
        (
            AdoptionTargetWorkflow(
                workflow_path=workflow.workflow_path,
                execution_kind=workflow.execution_kind,
                execution_jobs=tuple(
                    AdoptionTargetJob(job.job_id, job.needs) for job in workflow.execution_jobs
                ),
                invocation_job_id="ci-invocation",
                plan_request_job_id=workflow.plan_request_job_id,
                plan_job_id=workflow.plan_job_id,
                fallback_job_id=workflow.fallback_job_id,
                gate_job_id=workflow.gate_job_id,
                gate_signal_name=workflow.gate_signal_name,
            ),
        ),
        changed_workflow_paths=(),
    )


def _call_document(target: str) -> str:
    return f"name: Caller\non: [push, workflow_call]\njobs:\n  call:\n    uses: {target}\n"


def _callable_document() -> str:
    return _single_job_document(("workflow_call",))


def _call_chain(prefix: str, levels: int, local_prefix: str = "./") -> tuple[WorkflowSource, ...]:
    paths = tuple(f".github/workflows/{prefix}-{index:02}.yml" for index in range(levels))
    return tuple(
        _source(
            _callable_document()
            if index == levels - 1
            else _call_document(f"{local_prefix}{paths[index + 1]}"),
            path,
        )
        for index, path in enumerate(paths)
    )


_PUSH_FILTERS = {
    "path-excluded": "paths-ignore: ['docs/**']",
    "tag-filtered": "tags: ['v*']",
    "branch-excluded": "branches-ignore: [master]",
    "additional-branch": "branches: [master, release]",
}
_SECOND_WORKFLOW_JOB_NAMES = {
    "case-variant-provider-signal": ("Full CI", "    name: FULL ci\n"),
    "unnamed-job-id-provider-signal": ("test", ""),
    "dynamic-name-in-another-workflow": ("Full CI", "    name: ${{ github.ref_name }}\n"),
    "blank-name-in-another-workflow": ("Full CI", "    name: ''\n"),
    "whitespace-variant-provider-signal": ("Full CI", "    name: 'full CI '\n"),
    "no-break-space-variant-provider-signal": ("Full CI", '    name: "Full CI\\u00a0"\n'),
    "ideographic-space-variant-provider-signal": ("Full CI", '    name: "\\u3000full CI"\n'),
    "no-break-space-name-in-another-workflow": ("Full CI", '    name: "\\u00a0"\n'),
    "matrix-name-in-another-workflow": (
        "Test (3.13)",
        "    strategy: {matrix: {python: ['3.13', '3.14']}}\n",
    ),
    "unprojected-matrix-in-another-workflow": (
        "Unit tests (3.13, linux)",
        "    name: unit tests\n    strategy: {matrix: {include: [{python: '3.13'}]}}\n",
    ),
    "called-name-in-another-workflow": (
        "Release / build",
        "    name: release\n    uses: example/shared/.github/workflows/build.yml@main\n",
    ),
    "matrix-call-in-another-workflow": (
        "test (3.13) / build",
        "    strategy: {matrix: {python: ['3.13']}}\n"
        "    uses: example/shared/.github/workflows/build.yml@main\n",
    ),
}
_SOLE_JOB_GUARDS = {
    "conditional-sole-job": "if: github.actor == 'example'",
    "dependent-sole-job": "needs: absent",
}


def _sources_with_second_job(signal: str, second_job: str) -> tuple[WorkflowSource, ...]:
    return (
        _source(
            _valid_document().replace("Full CI", signal),
            ".github/workflows/primary.yml",
        ),
        _source(
            _single_job_document(("workflow_dispatch",)).replace("    name: Full CI\n", second_job),
            ".github/workflows/secondary.yml",
        ),
    )


def _proposal_sources(case: str) -> tuple[WorkflowSource, ...]:
    if case == "no-supported-event":
        return (_source(_single_job_document(("schedule", "workflow_dispatch"))),)
    if case == "no-manual-fallback":
        return (_source(_single_job_document(("pull_request",))),)
    if case == "path-filtered":
        return (
            _source(
                _aggregate_document().replace(
                    "  pull_request:\n",
                    "  pull_request:\n    paths: [backend/**]\n",
                )
            ),
        )
    if case in _PUSH_FILTERS:
        return (
            _source(
                _valid_document().replace(
                    "  push:\n",
                    f"  push:\n    {_PUSH_FILTERS[case]}\n",
                )
            ),
        )
    if case == "wrong-default-branch":
        return (
            _source(
                _aggregate_document().replace(
                    "  pull_request:\n",
                    "  pull_request:\n    branches: [release]\n",
                )
            ),
        )
    if case == "incomplete-event-types":
        return (
            _source(
                _aggregate_document().replace(
                    "    types: [opened, reopened, synchronize, ready_for_review]\n",
                    "    types: [synchronize]\n",
                )
            ),
        )
    if case == "default-pull-request-actions":
        return (
            _source(
                _aggregate_document().replace(
                    "    types: [opened, reopened, synchronize, ready_for_review]\n",
                    "",
                )
            ),
        )
    if case == "merge-group-branch-filter":
        return (
            _source(
                _aggregate_document(
                    events=("merge_group", "workflow_dispatch"),
                ).replace(
                    "  merge_group:\n",
                    "  merge_group:\n    branches: [master]\n",
                )
            ),
        )
    if case == "duplicate-provider-signal":
        colliding = _single_job_document(("workflow_dispatch",)).replace(
            "name: CI",
            "name: Secondary CI",
        )
        return (
            _source(_valid_document(), ".github/workflows/primary.yml"),
            _source(colliding, ".github/workflows/secondary.yml"),
        )
    if case in _SECOND_WORKFLOW_JOB_NAMES:
        return _sources_with_second_job(*_SECOND_WORKFLOW_JOB_NAMES[case])
    if case == "multiple-candidates":
        return (
            _source(_valid_document(), ".github/workflows/first.yml"),
            _source(_valid_document(), ".github/workflows/second.yml"),
        )
    if case == "disconnected-job":
        document = _aggregate_document() + (
            "  docs:\n    name: Docs\n    runs-on: ubuntu-latest\n    steps: []\n"
        )
        return (_source(document),)
    if case == "dependency-cycle":
        return (
            _source(
                _aggregate_document().replace(
                    "  lint:\n    name: Lint\n",
                    "  lint:\n    name: Lint\n    needs: gate\n",
                )
            ),
        )
    if case == "missing-dependency":
        return (_source(_aggregate_document().replace("    needs: test\n", "    needs: absent\n")),)
    if case in _SOLE_JOB_GUARDS:
        return (
            _source(
                _valid_document().replace(
                    "    name: Full CI\n",
                    f"    name: Full CI\n    {_SOLE_JOB_GUARDS[case]}\n",
                )
            ),
        )
    if case == "conditional-terminal":
        return (
            _source(_aggregate_document().replace("    if: always()\n", "    if: success()\n")),
        )
    if case == "matrix-terminal":
        return (
            _source(
                _aggregate_document().replace(
                    "  gate:\n    name: Pull Request Gate\n",
                    "  gate:\n    name: Pull Request Gate\n"
                    "    strategy:\n      matrix:\n        python: ['3.14']\n",
                )
            ),
        )
    if case == "reusable-terminal":
        return (
            _source(
                _aggregate_document().replace(
                    "    needs: test\n    runs-on: ubuntu-latest\n    steps: []\n",
                    "    needs: test\n    uses: example/shared/.github/workflows/gate.yml@main\n",
                )
            ),
        )
    assert case == "missing-local-call"
    return (_source(_call_document("./.github/workflows/missing.yml")),)


def _valid_document() -> str:
    return _single_job_document(("push", "workflow_dispatch"))


def _reviewable_document(case: str) -> str:
    if case == "single":
        return _valid_document()
    if case == "unicode-signal":
        return _valid_document().replace("Full CI", "\u26e9\ufe0f Pull Request Gate")
    if case == "transitive":
        return _aggregate_document()
    if case == "filtered":
        return _aggregate_document().replace(
            "  pull_request:\n",
            "  pull_request:\n    branches: [master]\n",
        )
    assert case == "all-events"
    return _aggregate_document(
        events=("merge_group", "pull_request", "push", "workflow_dispatch"),
        condition="${{ always() }}",
    )


def _single_job_document(events: tuple[str, ...]) -> str:
    triggers = "".join(f"  {event}:\n" for event in events)
    return f"""\
name: CI
on:
{triggers}jobs:
  test:
    name: Full CI
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""


def _aggregate_document(
    *,
    events: tuple[str, ...] = ("pull_request", "workflow_dispatch"),
    condition: str = "always()",
) -> str:
    triggers = "".join(
        (
            "  pull_request:\n    types: [opened, reopened, synchronize, ready_for_review]\n"
            if event == "pull_request"
            else f"  {event}:\n"
        )
        for event in events
    )
    return f"""\
name: Full Check
on:
{triggers}jobs:
  lint:
    name: Lint
    runs-on: ubuntu-latest
    steps: []
  test:
    name: Test
    needs: lint
    runs-on: ubuntu-latest
    steps: []
  gate:
    name: Pull Request Gate
    if: {condition}
    needs: test
    runs-on: ubuntu-latest
    steps: []
"""


def _adapted_native_document() -> str:
    plan_request_ref = (
        "example-org/ci-coordinator/.github/workflows/trusted-plan-request.yml@" + "1" * 40
    )
    return f"""\
name: Full Check
on:
  pull_request: {{}}
  workflow_dispatch: {{}}
jobs:
  ci-invocation:
    name: Classify invocation
    runs-on: ubuntu-latest
    steps: []
  plan-request:
    name: Request plan
    needs: ci-invocation
    uses: {plan_request_ref}
  plan:
    name: Resolve plan
    needs: plan-request
    runs-on: ubuntu-latest
    steps: []
  lint:
    name: Lint
    needs: plan
    runs-on: ubuntu-latest
    steps: []
  test:
    name: Test
    needs: [lint, plan]
    runs-on: ubuntu-latest
    steps: []
  gate:
    name: Pull Request Gate
    if: always()
    needs: [lint, plan, test]
    runs-on: ubuntu-latest
    steps: []
"""

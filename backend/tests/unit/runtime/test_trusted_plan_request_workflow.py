from __future__ import annotations

import base64
import gzip
import hashlib
import json
from pathlib import Path

import pytest
from trusted_plan_request_support import (
    load_full_check_workflow,
    load_trusted_request_workflow,
    run_trusted_request_script,
    valid_request_environment,
)

_ACTION = "actions/github-script@3a2844b7e9c422d3c10d287c895573f7108da1b3"
_OUTPUTS = {"reason", *(f"plan_chunk_{index}" for index in range(7))}
_MAX_PLAN_BYTES = 1_048_576


def test_trusted_plan_request_workflow_has_one_bounded_oidc_authority() -> None:
    workflow = load_trusted_request_workflow()

    assert workflow["permissions"] == {}
    assert set(workflow) == {"name", "on", "permissions", "jobs"}
    trigger = workflow["on"]
    assert type(trigger) is dict
    call = trigger["workflow_call"]
    assert type(call) is dict
    assert set(call["inputs"]) == {"installation_id", "plan_url"}
    assert set(call["outputs"]) == _OUTPUTS

    jobs = workflow["jobs"]
    assert type(jobs) is dict and set(jobs) == {"request"}
    request = jobs["request"]
    assert type(request) is dict
    assert request["permissions"] == {"id-token": "write"}
    assert request["runs-on"] == "ubuntu-26.04-arm"
    assert request["timeout-minutes"] == 2
    assert set(request["outputs"]) == _OUTPUTS
    assert len(request["steps"]) == 1
    step = request["steps"][0]
    assert step["uses"] == _ACTION
    assert step["with"]["github-token"] == "unused"
    assert "${{" not in step["with"]["github-token"]
    assert "actions/checkout" not in json.dumps(workflow)
    assert "ACTIONS_ID_TOKEN_REQUEST" not in step["with"]["script"]


def test_full_check_executes_the_real_requester_action_entrypoint() -> None:
    workflow = load_full_check_workflow()
    jobs = workflow["jobs"]
    assert type(jobs) is dict

    requester = jobs["trusted-plan-request-entrypoint"]
    assert requester == {
        "name": "Trusted plan requester entrypoint",
        "permissions": {"id-token": "write"},
        "uses": "$/.github/workflows/trusted-plan-request.yml",
        "with": {"installation_id": "1", "plan_url": "invalid"},
    }
    gate = jobs["pull-request-gate"]
    assert type(gate) is dict
    assert "trusted-plan-request-entrypoint" in gate["needs"]
    steps = gate["steps"]
    assert type(steps) is list and len(steps) == 1
    environment = steps[0]["env"]
    assert environment["TRUSTED_PLAN_REQUEST_RESULT"] == (
        "${{ needs.trusted-plan-request-entrypoint.result }}"
    )
    assert environment["TRUSTED_PLAN_REQUEST_REASON"] == (
        "${{ needs.trusted-plan-request-entrypoint.outputs.reason }}"
    )
    script = steps[0]["run"]
    assert 'test "${TRUSTED_PLAN_REQUEST_RESULT}" = success' in script
    assert 'test "${TRUSTED_PLAN_REQUEST_REASON}" = plan_url_invalid' in script


def test_trusted_plan_request_maps_exact_identity_and_bounded_response(
    tmp_path: Path,
) -> None:
    plan = b'{"schemaVersion":"dynamic-ci-signed-plan-envelope/v1","signature":"abc"}\n'
    evidence = run_trusted_request_script(
        tmp_path,
        valid_request_environment(),
        fetch_scenario={"status": 200, "body": plan.decode()},
    )

    assert evidence["oidcAudiences"] == ["https://coordinator.example/api/v1/dynamic-ci/plan"]
    assert evidence["secrets"] == ["signed-oidc-token"]
    calls = evidence["fetchCalls"]
    assert type(calls) is list and len(calls) == 1
    call = calls[0]
    assert call == {
        "authorization": "Bearer signed-oidc-token",
        "body": json.dumps(
            {
                "schemaVersion": "dynamic-ci-plan-request/v2",
                "requestId": "200:300:1",
                "installationId": 100,
                "repositoryId": 200,
                "owner": "example",
                "repository": "target",
                "eventName": "pull_request",
                "ref": "refs/pull/42/merge",
                "baseSha": "a" * 40,
                "headSha": "b" * 40,
                "executionSha": "c" * 40,
                "workflowRunId": 300,
                "runAttempt": 1,
                "pullRequestNumber": 42,
                "mergeGroupHeadRef": None,
            },
            separators=(",", ":"),
        ),
        "contentType": "application/json",
        "method": "POST",
        "redirect": "error",
        "url": "https://coordinator.example/api/v1/dynamic-ci/plan",
    }
    outputs = evidence["outputs"]
    assert type(outputs) is dict and set(outputs) == _OUTPUTS
    assert outputs["reason"] == "signed_plan_available"
    encoded = "".join(str(outputs[f"plan_chunk_{index}"]) for index in range(7))
    padding = "=" * (-len(encoded) % 4)
    assert gzip.decompress(base64.urlsafe_b64decode(encoded + padding)) == plan
    assert "signed-oidc-token" not in json.dumps(outputs)


@pytest.mark.parametrize(
    ("overrides", "oidc_error", "token", "scenario", "reason", "oidc_calls", "fetch_calls"),
    [
        (
            {"CI_PLAN_URL": "http://coordinator.example/plan"},
            False,
            "token",
            {},
            "plan_url_invalid",
            0,
            0,
        ),
        (
            {"CI_EVENT": "workflow_dispatch"},
            False,
            "token",
            {},
            "event_not_supported_by_dynamic_plan",
            0,
            0,
        ),
        (
            {"CI_INSTALLATION_ID": ""},
            False,
            "token",
            {},
            "plan_identity_unavailable",
            0,
            0,
        ),
        ({}, True, "token", {}, "oidc_token_request_failed", 1, 0),
        ({}, False, "", {}, "oidc_token_response_invalid", 1, 0),
        ({}, False, "token", {"kind": "throw"}, "coordinator_plan_request_failed", 1, 1),
        ({}, False, "token", {"status": 503}, "coordinator_plan_request_failed", 1, 1),
        ({}, False, "token", {"body": "[]"}, "coordinator_plan_response_invalid", 1, 1),
        (
            {},
            False,
            "token",
            {"headers": {"content-length": "1048577"}, "body": "{}"},
            "coordinator_plan_response_invalid",
            1,
            1,
        ),
    ],
    ids=(
        "non-https-url",
        "unsupported-event",
        "missing-identity",
        "oidc-failure",
        "invalid-oidc-token",
        "plan-transport",
        "plan-status",
        "plan-object",
        "declared-plan-bound",
    ),
)
def test_trusted_plan_request_emits_closed_fallback_outputs(
    tmp_path: Path,
    overrides: dict[str, str],
    oidc_error: bool,
    token: str,
    scenario: dict[str, object],
    reason: str,
    oidc_calls: int,
    fetch_calls: int,
) -> None:
    evidence = run_trusted_request_script(
        tmp_path,
        {**valid_request_environment(), **overrides},
        oidc_token=token,
        oidc_error=oidc_error,
        fetch_scenario=scenario,
    )

    outputs = evidence["outputs"]
    oidc_audiences = evidence["oidcAudiences"]
    fetch_calls_value = evidence["fetchCalls"]
    assert type(outputs) is dict and set(outputs) == _OUTPUTS
    assert type(oidc_audiences) is list
    assert type(fetch_calls_value) is list
    assert outputs == {
        "reason": reason,
        **{f"plan_chunk_{index}": "" for index in range(7)},
    }
    assert len(oidc_audiences) == oidc_calls
    assert len(fetch_calls_value) == fetch_calls


def test_trusted_plan_request_rejects_a_response_that_cannot_fit_job_outputs(
    tmp_path: Path,
) -> None:
    incompressible = b"".join(
        hashlib.sha256(index.to_bytes(4, "big")).digest() for index in range(12_500)
    )
    body = json.dumps({"payload": base64.b64encode(incompressible).decode()})

    evidence = run_trusted_request_script(
        tmp_path,
        valid_request_environment(),
        fetch_scenario={"status": 200, "body": body},
    )

    assert evidence["outputs"] == {
        "reason": "coordinator_plan_transport_too_large",
        **{f"plan_chunk_{index}": "" for index in range(7)},
    }


@pytest.mark.parametrize(
    ("body_bytes", "reason"),
    [
        (_MAX_PLAN_BYTES, "signed_plan_available"),
        (_MAX_PLAN_BYTES + 1, "coordinator_plan_response_invalid"),
    ],
    ids=("at-bound", "above-bound"),
)
def test_trusted_plan_request_bounds_a_response_without_a_declared_length(
    tmp_path: Path,
    body_bytes: int,
    reason: str,
) -> None:
    empty = json.dumps({"payload": ""})
    body = json.dumps({"payload": "x" * (body_bytes - len(empty))})
    assert len(body) == body_bytes

    evidence = run_trusted_request_script(
        tmp_path,
        valid_request_environment(),
        fetch_scenario={"status": 200, "body": body},
    )

    outputs = evidence["outputs"]
    assert type(outputs) is dict
    assert outputs["reason"] == reason
    assert bool(outputs["plan_chunk_0"]) is (reason == "signed_plan_available")


def test_trusted_plan_request_abandons_an_unanswered_request_at_its_deadline(
    tmp_path: Path,
) -> None:
    evidence = run_trusted_request_script(
        tmp_path,
        valid_request_environment(),
        fetch_scenario={"kind": "hang"},
    )

    assert evidence["timeouts"] == [45_000]
    assert evidence["outputs"] == {
        "reason": "coordinator_plan_request_failed",
        **{f"plan_chunk_{index}": "" for index in range(7)},
    }


_MERGE_GROUP = {
    "CI_EVENT": "merge_group",
    "CI_MERGE_GROUP_HEAD_REF": "refs/heads/gh-readonly-queue/main/pr-42",
    "CI_PULL_REQUEST_NUMBER": "",
    "CI_REF": "refs/heads/gh-readonly-queue/main/pr-42",
}
_PUSH = {"CI_EVENT": "push", "CI_PULL_REQUEST_NUMBER": "", "CI_REF": "refs/heads/main"}


@pytest.mark.parametrize(
    ("overrides", "pull_request_number", "merge_group_head_ref"),
    [
        ({}, 42, None),
        (_MERGE_GROUP, None, "refs/heads/gh-readonly-queue/main/pr-42"),
        (_PUSH, None, None),
    ],
    ids=("pull-request", "merge-group", "push"),
)
def test_trusted_plan_request_binds_each_supported_event_to_its_ref(
    tmp_path: Path,
    overrides: dict[str, str],
    pull_request_number: int | None,
    merge_group_head_ref: str | None,
) -> None:
    environment = {**valid_request_environment(), **overrides}

    evidence = run_trusted_request_script(tmp_path, environment)

    calls = evidence["fetchCalls"]
    assert type(calls) is list and len(calls) == 1
    request = json.loads(calls[0]["body"])
    assert request["eventName"] == environment["CI_EVENT"]
    assert request["ref"] == environment["CI_REF"]
    assert request["pullRequestNumber"] == pull_request_number
    assert request["mergeGroupHeadRef"] == merge_group_head_ref


@pytest.mark.parametrize(
    "overrides",
    [
        {"CI_REF": "refs/pull/43/merge"},
        {"CI_REF": "refs/heads/main"},
        {"CI_PULL_REQUEST_NUMBER": ""},
        {"CI_MERGE_GROUP_HEAD_REF": "refs/heads/queue"},
        {**_MERGE_GROUP, "CI_PULL_REQUEST_NUMBER": "42"},
        {**_MERGE_GROUP, "CI_MERGE_GROUP_HEAD_REF": ""},
        {**_PUSH, "CI_PULL_REQUEST_NUMBER": "42"},
        {**_PUSH, "CI_MERGE_GROUP_HEAD_REF": "refs/heads/queue"},
        {"CI_BASE_SHA": "main"},
        {"CI_HEAD_SHA": ""},
        {"CI_EXECUTION_SHA": "C" * 40},
        {"CI_OWNER": ""},
        {"CI_REPO": "target\n"},
        {"CI_REPOSITORY_ID": "0200"},
        {"CI_RUN_ID": "9007199254740993"},
        {"CI_RUN_ATTEMPT": "0"},
    ],
    ids=(
        "pull-request-other-ref",
        "pull-request-branch-ref",
        "pull-request-without-number",
        "pull-request-with-merge-group",
        "merge-group-with-pull-request",
        "merge-group-without-ref",
        "push-with-pull-request",
        "push-with-merge-group",
        "symbolic-base",
        "missing-head",
        "noncanonical-execution",
        "missing-owner",
        "control-character-repository",
        "noncanonical-repository-id",
        "unsafe-run-id",
        "nonpositive-attempt",
    ),
)
def test_trusted_plan_request_rejects_an_inconsistent_run_identity_before_oidc(
    tmp_path: Path,
    overrides: dict[str, str],
) -> None:
    evidence = run_trusted_request_script(
        tmp_path,
        {**valid_request_environment(), **overrides},
    )

    assert evidence["oidcAudiences"] == []
    assert evidence["fetchCalls"] == []
    assert evidence["outputs"] == {
        "reason": "plan_identity_unavailable",
        **{f"plan_chunk_{index}": "" for index in range(7)},
    }


@pytest.mark.parametrize(
    "plan_url",
    [
        "",
        "https://user@coordinator.example/plan",
        "https://:secret@coordinator.example/plan",
        "https://coordinator.example/plan?query=1",
        "https://coordinator.example/plan#fragment",
        "https://COORDINATOR.example/plan",
        "https://coordinator.example/" + "x" * 4_096,
    ],
    ids=("missing", "username", "password", "query", "fragment", "noncanonical", "oversized"),
)
def test_trusted_plan_request_accepts_only_a_canonical_plan_url(
    tmp_path: Path,
    plan_url: str,
) -> None:
    evidence = run_trusted_request_script(
        tmp_path,
        {**valid_request_environment(), "CI_PLAN_URL": plan_url},
    )

    outputs = evidence["outputs"]
    assert type(outputs) is dict
    assert outputs["reason"] == "plan_url_invalid"
    assert evidence["oidcAudiences"] == []
    assert evidence["fetchCalls"] == []


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        ("t" * 8_192, "signed_plan_available"),
        ("t" * 8_193, "oidc_token_response_invalid"),
        ("token\nheader", "oidc_token_response_invalid"),
    ],
    ids=("at-bound", "above-bound", "control-character"),
)
def test_trusted_plan_request_bounds_the_oidc_token(
    tmp_path: Path,
    token: str,
    reason: str,
) -> None:
    evidence = run_trusted_request_script(
        tmp_path,
        valid_request_environment(),
        oidc_token=token,
    )

    outputs = evidence["outputs"]
    assert type(outputs) is dict
    assert outputs["reason"] == reason
    assert evidence["secrets"] == ([token] if reason == "signed_plan_available" else [])


@pytest.mark.parametrize("body", ["", "null", "not-json"])
def test_trusted_plan_request_rejects_a_response_that_is_not_a_json_object(
    tmp_path: Path,
    body: str,
) -> None:
    evidence = run_trusted_request_script(
        tmp_path,
        valid_request_environment(),
        fetch_scenario={"status": 200, "body": body},
    )

    outputs = evidence["outputs"]
    assert type(outputs) is dict
    assert outputs["reason"] == "coordinator_plan_response_invalid"

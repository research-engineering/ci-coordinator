from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jsonschema import Draft202012Validator
from package_b_support import PLAN_REQUEST_WORKFLOW_REF
from ruamel.yaml import YAML

from ci_coordinator.execution_orchestration import (
    LOCAL_PLAN_REQUEST_WORKFLOW_PATH,
    LOCAL_PLAN_REQUEST_WORKFLOW_REF,
    ProviderSignal,
)
from ci_coordinator.kernel import canonical_json, hash_object
from ci_coordinator.target_artifacts.requester import render_plan_requester

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_BOOTSTRAP_PATH = (
    _REPOSITORY_ROOT / "fixtures/target-repository/.github/workflows/ci-coordinator-bootstrap.yml"
)
_TARGET_REPOSITORY = _REPOSITORY_ROOT / "fixtures" / "target-repository"
_REGISTRY_PATH = _TARGET_REPOSITORY / ".ci-coordinator" / "execution-registry.v1.json"
_ENVELOPE_SOURCE_PATH = (
    _REPOSITORY_ROOT
    / "backend/src/ci_coordinator/target_artifacts/control_source/validation_envelope.cjs"
)
_CONTRACT_PATH = _REPOSITORY_ROOT / "docs/bootstrap-workflow-contract.md"
_SHARD_SCHEMA_PATH = (
    _REPOSITORY_ROOT / "docs/specs/ci-coordinator-runtime/shard-document.schema.v1.json"
)
_WORKFLOW_PATH = ".github/workflows/ci-coordinator-bootstrap.yml"
_NATIVE_WORKFLOW_PATH = ".github/workflows/native-ci.yml"
_SHARD_ID = "ci_shard_0123456789abcdef0123456789abcdef"
_SECOND_SHARD_ID = "ci_shard_1123456789abcdef0123456789abcdef"
_MAX_SHARD_DOCUMENT_BYTES = 131_000

# One foreign value for each row that binds a signed plan to the current run.
_FOREIGN_BINDINGS: tuple[tuple[str, object, str], ...] = (
    ("repository.repositoryId", 201, "repository_id_mismatch"),
    ("repository.owner", "other-org", "repository_owner_mismatch"),
    ("repository.repository", "other-service", "repository_name_mismatch"),
    ("repository.installationId", 101, "repository_installation_id_mismatch"),
    ("request.schemaVersion", "dynamic-ci-plan-request/v1", "request_schema_mismatch"),
    ("request.requestId", "200:301:1", "request_id_mismatch"),
    ("request.installationId", 101, "request_installation_id_mismatch"),
    ("request.repositoryId", 201, "request_repository_id_mismatch"),
    ("request.owner", "other-org", "request_owner_mismatch"),
    ("request.repository", "other-service", "request_repository_mismatch"),
    ("request.eventName", "push", "event_name_mismatch"),
    ("request.ref", "refs/pull/43/merge", "ref_mismatch"),
    ("request.baseSha", "other-base", "base_sha_mismatch"),
    ("request.headSha", "other-head", "head_sha_mismatch"),
    ("request.executionSha", "other-execution", "execution_sha_mismatch"),
    ("request.workflowRunId", 301, "workflow_run_id_mismatch"),
    ("request.runAttempt", 2, "run_attempt_mismatch"),
    ("request.pullRequestNumber", 43, "pull_request_number_mismatch"),
    ("request.mergeGroupHeadRef", "refs/heads/queue", "merge_group_head_ref_mismatch"),
    ("authenticatedRun.issuer", "https://issuer.invalid", "auth_issuer_mismatch"),
    ("authenticatedRun.audience", "other-audience", "auth_audience_mismatch"),
    ("authenticatedRun.repository", "example-org/other", "auth_repository_mismatch"),
    ("authenticatedRun.repositoryId", 201, "auth_repository_id_mismatch"),
    ("authenticatedRun.ref", "refs/pull/43/merge", "auth_ref_mismatch"),
    ("authenticatedRun.runId", 301, "auth_run_id_mismatch"),
    ("authenticatedRun.runAttempt", 2, "auth_run_attempt_mismatch"),
    ("authenticatedRun.eventName", "push", "auth_event_mismatch"),
    ("authenticatedRun.executionSha", "other-execution", "auth_execution_sha_mismatch"),
    (
        "authenticatedRun.workflowRef",
        f"example-org/sample-service/{_WORKFLOW_PATH}@refs/heads/other",
        "auth_workflow_ref_mismatch",
    ),
    ("authenticatedRun.workflowSha", "other-workflow-sha", "auth_workflow_sha_mismatch"),
)

# One foreign value for each coordinate of the run that presents a valid plan.
_FOREIGN_ENVIRONMENT: tuple[tuple[str, str, str], ...] = (
    ("CI_BASE_SHA", "other-base", "base_sha_mismatch"),
    ("CI_COORDINATOR_PLAN_OIDC_AUDIENCE", "other-audience", "auth_audience_mismatch"),
    ("CI_EVENT", "push", "event_name_mismatch"),
    ("CI_EXECUTION_SHA", "other-execution", "execution_sha_mismatch"),
    ("CI_HEAD_SHA", "other-head", "head_sha_mismatch"),
    ("CI_INSTALLATION_ID", "101", "request_installation_id_mismatch"),
    ("CI_INSTALLATION_ID", "", "request_installation_id_mismatch"),
    ("CI_MERGE_GROUP_HEAD_REF", "refs/heads/queue", "merge_group_head_ref_mismatch"),
    ("CI_OWNER", "other-org", "workflow_path_binding_invalid"),
    ("CI_PULL_REQUEST_NUMBER", "43", "pull_request_number_mismatch"),
    ("CI_REF", "refs/pull/43/merge", "ref_mismatch"),
    ("CI_REPO", "other-service", "workflow_path_binding_invalid"),
    ("CI_REPOSITORY_ID", "201", "repository_id_mismatch"),
    ("CI_RUN_ATTEMPT", "2", "request_id_mismatch"),
    ("CI_RUN_ID", "301", "request_id_mismatch"),
    ("CI_WORKFLOW_PATH", ".github/workflows/other.yml", "workflow_path_binding_invalid"),
    (
        "CI_WORKFLOW_REF",
        f"example-org/sample-service/{_WORKFLOW_PATH}@refs/heads/other",
        "auth_workflow_ref_mismatch",
    ),
    ("CI_WORKFLOW_SHA", "other-workflow-sha", "auth_workflow_sha_mismatch"),
    (
        "CI_STATIC_JOB_IDS_JSON",
        '["selected-python-postgres","selected-python-linux"]',
        "static_job_ids_invalid",
    ),
    (
        "CI_STATIC_JOB_IDS_JSON",
        '["selected-python-linux","unregistered"]',
        "static_job_set_mismatch",
    ),
)

_PROFILE = "execution.profiles.0"
_SHARD = f"{_PROFILE}.shards.0"
_SHARDING_POLICY = f"{_PROFILE}.profile.shardingPolicy"
_STATE_INVALID = "signed_plan_state_inconsistent"
_SHAPE_INVALID = "selected_execution_shape_invalid"
_IDENTITY_INVALID = "selected_execution_identity_invalid"
_PROFILE_INVALID = "profile_execution_invalid"
_SHARD_INVALID = "execution_shard_invalid"
_COVERAGE_INVALID = "selected_witness_coverage_invalid"
_NATIVE_INVALID = "native_profile_execution_invalid"
_TOO_MANY_IDENTIFIERS = [f"id-{index:04d}" for index in range(4_097)]

# One invalid value for each guard of a signed selection that no other guard implies.
_INVALID_SHARD_SELECTIONS: tuple[tuple[str, object, str], ...] = (
    ("repository.command", "run-anything", "request_binding_shape_invalid"),
    ("request.command", "run-anything", "request_binding_shape_invalid"),
    ("authenticatedRun.command", "run-anything", "authenticated_run_shape_invalid"),
    ("planId", "other-plan", _STATE_INVALID),
    ("productionAdmissionReceiptId", None, _STATE_INVALID),
    ("productionAdmissionReceiptId", "production_admission_other", _STATE_INVALID),
    ("verifierVersion", None, _STATE_INVALID),
    ("verifierVersion", "", _STATE_INVALID),
    ("fallbackReason", "unexpected", _STATE_INVALID),
    ("execution.verifiedPlanId", "other-plan", _STATE_INVALID),
    ("execution.mode", "full-ci", _SHAPE_INVALID),
    ("execution.command", "run-anything", _SHAPE_INVALID),
    ("execution.executionKind", "native-job-set", _IDENTITY_INVALID),
    ("execution.workflowPath", ".github/workflows/other.yml", _IDENTITY_INVALID),
    ("execution.gateProviderSignal.jobName", "Other Gate", _IDENTITY_INVALID),
    ("execution.catalogHash", "a" * 63, _IDENTITY_INVALID),
    ("execution.targetRegistryHash", "b" * 64, _IDENTITY_INVALID),
    ("execution.deterministicPlanId", "", _IDENTITY_INVALID),
    ("execution.deterministicPlanId", None, _IDENTITY_INVALID),
    ("execution.selectedObligationIds", [], _IDENTITY_INVALID),
    ("execution.selectedObligationIds", ["Invalid Obligation"], _IDENTITY_INVALID),
    ("execution.selectedObligationIds", _TOO_MANY_IDENTIFIERS, _IDENTITY_INVALID),
    ("execution.omittedObligationIds", ["Invalid Obligation"], _IDENTITY_INVALID),
    ("execution.omittedObligationIds", _TOO_MANY_IDENTIFIERS, _IDENTITY_INVALID),
    ("execution.omittedObligationIds", ["z-lint", "docs-lint"], _IDENTITY_INVALID),
    ("execution.omittedObligationIds", ["backend-tests"], _IDENTITY_INVALID),
    ("execution.selectedWitnessIds", [], _IDENTITY_INVALID),
    ("execution.selectedWitnessIds", ["Invalid Witness"], _IDENTITY_INVALID),
    ("execution.selectedWitnessIds", _TOO_MANY_IDENTIFIERS, _IDENTITY_INVALID),
    ("execution.selectedWitnessIds", ["python-quality", "python-quality"], _IDENTITY_INVALID),
    ("execution.selectedWitnessIds", ["other-witness"], _COVERAGE_INVALID),
    ("execution.selectedWitnessIds", ["python-quality", "uncovered"], _COVERAGE_INVALID),
    ("execution.testManifestId", None, _IDENTITY_INVALID),
    ("execution.profiles", [], _IDENTITY_INVALID),
    ("execution.profiles", "unexpected", _IDENTITY_INVALID),
    (f"{_PROFILE}.command", "run-anything", _PROFILE_INVALID),
    (f"{_PROFILE}.executionKind", "native-job-set", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.command", "run-anything", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.profileId", "unregistered", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.runnerProfileId", "other-runner", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.permissionProfileId", "contents-write", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.credentialProfileId", "deploy", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.fixtureProfileId", "other-fixture", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.capacityClassId", "other-capacity", _PROFILE_INVALID),
    (f"{_PROFILE}.profile.serviceProfileIds", ["postgres-18.6"], _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.command", "run-anything", _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxItemsPerShard", 10_001, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxItemsPerShard", 1.5, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxShards", 257, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxShards", 7, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxParallel", 0, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxParallel", "8", _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxShards", "8", _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.maxItemsPerShard", 0, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.cpuWeight", 1_001, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.cpuWeight", "1", _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.wallWeight", 1_001, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.operatorWeight", -1, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.setupSecondsPerShard", 3_601, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.setupSecondsPerShard", -1, _PROFILE_INVALID),
    (f"{_SHARDING_POLICY}.setupSecondsPerShard", "1", _PROFILE_INVALID),
    (
        _SHARDING_POLICY,
        {
            "maxShards": 8,
            "maxParallel": 8,
            "maxItemsPerShard": 10_000,
            "setupSecondsPerShard": 1,
            "cpuWeight": 0,
            "wallWeight": 0,
            "operatorWeight": 0,
        },
        _PROFILE_INVALID,
    ),
    (f"{_PROFILE}.shards", [], _PROFILE_INVALID),
    (f"{_PROFILE}.shards", "unexpected", _PROFILE_INVALID),
    (f"{_PROFILE}.maxParallel", 0, _PROFILE_INVALID),
    (f"{_PROFILE}.maxParallel", 2, _PROFILE_INVALID),
    (f"{_PROFILE}.maxParallel", "1", _PROFILE_INVALID),
    (f"{_PROFILE}.capacityMode", "unbounded", _PROFILE_INVALID),
    (f"{_PROFILE}.capacityReason", "unexpected", _PROFILE_INVALID),
    (f"{_SHARD}.shardId", "ci_shard_other", _PROFILE_INVALID),
    (f"{_SHARD}.command", "run-anything", _SHARD_INVALID),
    (f"{_SHARD}.manifestId", "test_manifest_" + "f" * 32, _SHARD_INVALID),
    (f"{_SHARD}.executionProfileId", "python-postgres", _SHARD_INVALID),
    (f"{_SHARD}.witnessIds", [], _SHARD_INVALID),
    (f"{_SHARD}.witnessIds", ["Invalid Witness"], _SHARD_INVALID),
    (f"{_SHARD}.witnessIds", ["python-quality", "unselected"], _COVERAGE_INVALID),
    (f"{_SHARD}.testIds", [], _SHARD_INVALID),
    (f"{_SHARD}.testIds", ["x" * 257], _SHARD_INVALID),
    (f"{_SHARD}.testIds", ["backend/quality\n"], _SHARD_INVALID),
    (
        f"{_SHARD}.testIds",
        [f"t{index:04d}" for index in range(4_097)],
        "execution_test_count_exceeded",
    ),
    (f"{_SHARD}.providerSignal.jobName", "ci/python-linux/other", "provider_signal_invalid"),
)

_INVALID_NATIVE_SELECTIONS: tuple[tuple[str, object, str], ...] = (
    (
        "execution.testManifestId",
        "test_manifest_0123456789abcdef0123456789abcdef",
        "native_execution_manifest_invalid",
    ),
    (f"{_PROFILE}.command", "run-anything", _NATIVE_INVALID),
    (f"{_PROFILE}.executionKind", "witness-shards", _NATIVE_INVALID),
    (f"{_PROFILE}.jobId", "selected-python-postgres", _NATIVE_INVALID),
    (f"{_PROFILE}.profile.profileId", "unregistered", _NATIVE_INVALID),
    (f"{_PROFILE}.profile.runnerProfileId", "other-runner", _NATIVE_INVALID),
    (f"{_PROFILE}.profile.shardingPolicy.maxShards", 257, _NATIVE_INVALID),
    (f"{_PROFILE}.witnessIds", [], _NATIVE_INVALID),
    (f"{_PROFILE}.witnessIds", ["Invalid Witness"], _NATIVE_INVALID),
    ("execution.selectedWitnessIds", ["other-witness"], _COVERAGE_INVALID),
    ("execution.selectedWitnessIds", ["python-quality", "uncovered"], _COVERAGE_INVALID),
    (f"{_PROFILE}.witnessIds", ["python-quality", "unselected"], _COVERAGE_INVALID),
)

_REGISTRY_SHAPE_INVALID = "target_registry_shape_invalid"
_REGISTRY_WORKFLOW_INVALID = "target_registry_workflow_invalid"
_REGISTRY_JOBS_INVALID = "target_registry_execution_jobs_invalid"
_REGISTRY_PROFILE_INVALID = "target_registry_profile_invalid"
_REGISTRY_IDENTITY_INVALID = "target_registry_identity_invalid"
_CONTROL_ADAPTER = {"path": ".ci-coordinator/ci-coordinator.cjs", "sha256": "0" * 64}
_WORKFLOW_ADAPTER = {"path": _WORKFLOW_PATH, "sha256": "0" * 64}

# One invalid value for each guard of the execution registry that no other guard implies.
_INVALID_REGISTRIES: tuple[tuple[str, object, str], ...] = (
    ("command", "run-anything", _REGISTRY_SHAPE_INVALID),
    ("schemaVersion", "dynamic-ci-target-execution-registry/v2", _REGISTRY_SHAPE_INVALID),
    ("generator", None, _REGISTRY_SHAPE_INVALID),
    ("generator", {"id": "target-artifacts"}, _REGISTRY_SHAPE_INVALID),
    ("generator", {"id": "target-artifacts", "release": "1"}, _REGISTRY_SHAPE_INVALID),
    ("generator.command", "run-anything", _REGISTRY_SHAPE_INVALID),
    ("generator.id", "Target Artifacts", _REGISTRY_SHAPE_INVALID),
    ("generator.id", "a" * 65, _REGISTRY_SHAPE_INVALID),
    ("generator.version", "not a version", _REGISTRY_SHAPE_INVALID),
    ("generator.version", "1" * 65, _REGISTRY_SHAPE_INVALID),
    ("generator.version", "1" * 131_072, "json_size_invalid"),
    ("adapterFiles", "unexpected", _REGISTRY_SHAPE_INVALID),
    ("adapterFiles.0.command", "run-anything", _REGISTRY_SHAPE_INVALID),
    (
        "adapterFiles",
        [_CONTROL_ADAPTER, _WORKFLOW_ADAPTER, _WORKFLOW_ADAPTER],
        _REGISTRY_SHAPE_INVALID,
    ),
    (
        "adapterFiles",
        [_CONTROL_ADAPTER, _WORKFLOW_ADAPTER, {"path": "package.json", "sha256": "0" * 64}],
        _REGISTRY_SHAPE_INVALID,
    ),
    (
        "adapterFiles",
        [
            _CONTROL_ADAPTER,
            _WORKFLOW_ADAPTER,
            {"path": f".github/workflows/{'w' * 235}.yml", "sha256": "0" * 64},
        ],
        _REGISTRY_SHAPE_INVALID,
    ),
    (
        "adapterFiles",
        [
            _CONTROL_ADAPTER,
            _WORKFLOW_ADAPTER,
            *(
                {"path": f".github/workflows/other-{index:02d}.yml", "sha256": "0" * 64}
                for index in range(32)
            ),
        ],
        _REGISTRY_SHAPE_INVALID,
    ),
    ("adapterFiles.0.sha256", "0" * 63, _REGISTRY_SHAPE_INVALID),
    ("adapterFiles.0.path", ".github/workflows/bundle.yml", _REGISTRY_SHAPE_INVALID),
    ("profiles", [], _REGISTRY_SHAPE_INVALID),
    ("profiles", "unexpected", _REGISTRY_SHAPE_INVALID),
    ("profiles", [{}] * 65, _REGISTRY_SHAPE_INVALID),
    ("workflows", [], _REGISTRY_SHAPE_INVALID),
    ("workflows", "unexpected", _REGISTRY_SHAPE_INVALID),
    ("workflows", [{}] * 33, _REGISTRY_SHAPE_INVALID),
    ("adapterFiles.1.path", ".github/workflows/other.yml", _REGISTRY_IDENTITY_INVALID),
    ("workflows", [{"workflowPath": _WORKFLOW_PATH}] * 2, _REGISTRY_IDENTITY_INVALID),
    ("workflows.0.workflowPath", str(_CONTROL_ADAPTER["path"]), _REGISTRY_IDENTITY_INVALID),
    ("profiles.0.profileId", "Invalid Profile", _REGISTRY_IDENTITY_INVALID),
    ("profiles.1.profileId", "python-linux", _REGISTRY_IDENTITY_INVALID),
    ("workflows.0.command", "run-anything", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.executionKind", "shell", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.fallbackJobId", "not a job", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.fallbackJobId", "Bootstrap-Gate", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.gateJobId", "not a job", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.gateJobId", "g" * 129, _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.gateJobId", "Plan", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.gateJobId", "Plan-Request", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.gateSignalName", "", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.gateSignalName", 1, _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.gateSignalName", "\u00e9" * 129, _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.planRequestJobId", "not a job", _REGISTRY_WORKFLOW_INVALID),
    ("workflows.0.planRequestWorkflowRef", None, _REGISTRY_WORKFLOW_INVALID),
    (
        "workflows.0.planRequestWorkflowRef",
        PLAN_REQUEST_WORKFLOW_REF.replace(".yml", f"{'w' * 512}.yml"),
        _REGISTRY_WORKFLOW_INVALID,
    ),
    (
        "workflows.0.planRequestWorkflowRef",
        PLAN_REQUEST_WORKFLOW_REF.replace("example-org", "o" * 40),
        _REGISTRY_WORKFLOW_INVALID,
    ),
    (
        "workflows.0.planRequestWorkflowRef",
        PLAN_REQUEST_WORKFLOW_REF.replace("/ci-coordinator/", f"/{'r' * 101}/"),
        _REGISTRY_WORKFLOW_INVALID,
    ),
    (
        "workflows.0.planRequestWorkflowRef",
        PLAN_REQUEST_WORKFLOW_REF.replace("1" * 40, "main"),
        _REGISTRY_WORKFLOW_INVALID,
    ),
    ("workflows.0.requiredJobIds", ["unregistered"], _REGISTRY_WORKFLOW_INVALID),
    (
        "workflows.0.requiredJobIds",
        ["selected-python-linux", "selected-python-linux"],
        _REGISTRY_WORKFLOW_INVALID,
    ),
    ("workflows.0.planJobId", "not a job", _REGISTRY_JOBS_INVALID),
    ("workflows.0.executionJobs", "unexpected", _REGISTRY_JOBS_INVALID),
    ("workflows.0.executionJobs.0.command", "run-anything", _REGISTRY_JOBS_INVALID),
    ("workflows.0.executionJobs.0.jobId", "not a job", _REGISTRY_JOBS_INVALID),
    ("workflows.0.executionJobs.0.needs", [], _REGISTRY_JOBS_INVALID),
    ("workflows.0.executionJobs.0.needs", ["plan", "plan"], _REGISTRY_JOBS_INVALID),
    (
        "workflows.0.executionJobs.0.needs",
        ["plan", "selected-python-linux"],
        _REGISTRY_JOBS_INVALID,
    ),
    ("workflows.0.executionJobs.0.needs", ["plan", "unregistered"], _REGISTRY_JOBS_INVALID),
    (
        "workflows.0.executionJobs",
        [{"jobId": "selected-python-linux", "needs": ["plan"]}],
        "target_registry_workflow_closure_invalid",
    ),
    (
        "workflows.0.executionJobs",
        [
            {"jobId": "selected-python-linux", "needs": ["plan", "selected-python-postgres"]},
            {"jobId": "selected-python-postgres", "needs": ["plan", "selected-python-linux"]},
        ],
        "target_registry_execution_cycle",
    ),
    ("profiles.0.command", "run-anything", _REGISTRY_PROFILE_INVALID),
    ("profiles.0.executionKind", "native-job-set", _REGISTRY_PROFILE_INVALID),
    ("profiles.0.runnerProfileId", "Invalid Runner", _REGISTRY_PROFILE_INVALID),
    ("profiles.0.permissionProfileId", None, _REGISTRY_PROFILE_INVALID),
    ("profiles.0.credentialProfileId", None, _REGISTRY_PROFILE_INVALID),
    ("profiles.0.fixtureProfileId", None, _REGISTRY_PROFILE_INVALID),
    ("profiles.0.capacityClassId", None, _REGISTRY_PROFILE_INVALID),
    ("profiles.0.workflowPath", ".github/workflows/other.yml", _REGISTRY_PROFILE_INVALID),
    ("profiles.0.jobId", "not a job", _REGISTRY_PROFILE_INVALID),
    ("profiles.0.serviceProfileIds", "postgres-18.6", _REGISTRY_PROFILE_INVALID),
    ("profiles.0.serviceProfileIds", [None], _REGISTRY_PROFILE_INVALID),
    ("profiles.0.serviceProfileIds", ["Invalid Service"], _REGISTRY_PROFILE_INVALID),
    ("profiles.0.serviceProfileIds", ["postgres", "minio"], _REGISTRY_PROFILE_INVALID),
    ("profiles.1.jobId", "selected-python-linux", _REGISTRY_PROFILE_INVALID),
)


def test_bootstrap_validator_accepts_selected_and_fallback_plans_and_rejects_mismatch() -> None:
    signing_key = Ed25519PrivateKey.generate()

    selected = _run_bootstrap_validator(_sign(signing_key, _payload()), signing_key)
    assert selected["plan_valid"] == "true"
    assert selected["fallback"] == "false"
    matrices = json.loads(selected["matrices"])
    assert matrices["selected-python-linux"]["include"][0]["provider_job_name"].startswith(
        "ci/python-linux/"
    )
    assert json.loads(selected["max_parallel_by_job"]) == {"selected-python-linux": 1}
    assert json.loads(selected["selected_jobs"]) == ["selected-python-linux"]

    fallback = _run_bootstrap_validator(_sign(signing_key, _payload(fallback=True)), signing_key)
    assert fallback["plan_valid"] == "true"
    assert fallback["fallback"] == "true"

    mismatch = _run_bootstrap_validator(
        _sign(signing_key, _payload(head_sha="other-head")), signing_key
    )
    assert mismatch["plan_valid"] == "false"
    assert mismatch["fallback"] == "true"
    assert mismatch["reason"] == "head_sha_mismatch"

    execution_mismatch_payload = _payload()
    _mapping(execution_mismatch_payload["request"])["executionSha"] = "other-execution"
    execution_mismatch = _run_bootstrap_validator(
        _sign(signing_key, execution_mismatch_payload), signing_key
    )
    assert execution_mismatch["plan_valid"] == "false"
    assert execution_mismatch["fallback"] == "true"
    assert execution_mismatch["reason"] == "execution_sha_mismatch"


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    _FOREIGN_BINDINGS,
    ids=[path for path, _value, _reason in _FOREIGN_BINDINGS],
)
def test_bootstrap_validator_rejects_each_foreign_signed_binding(
    path: str,
    value: object,
    reason: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    _replace(payload, path, value)

    _assert_full_ci(_run_bootstrap_validator(_sign(signing_key, payload), signing_key), reason)


def test_foreign_binding_cases_cover_every_validator_row() -> None:
    source = _ENVELOPE_SOURCE_PATH.read_text(encoding="utf-8")
    declared = set(re.findall(r'"([a-z_]+_mismatch)"', source)) - {"signed_plan_key_id_mismatch"}

    assert {reason for _path, _value, reason in _FOREIGN_BINDINGS} == declared


@pytest.mark.parametrize(
    ("name", "value", "reason"),
    _FOREIGN_ENVIRONMENT,
    ids=[f"{name}={value}" for name, value, _reason in _FOREIGN_ENVIRONMENT],
)
def test_bootstrap_validator_rejects_a_plan_presented_by_another_run(
    name: str,
    value: str,
    reason: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    envelope = _sign(signing_key, _payload())

    _assert_full_ci(
        _run_bootstrap_validator(envelope, signing_key, environment={name: value}), reason
    )


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    _INVALID_SHARD_SELECTIONS,
    ids=[f"{index}-{case[0]}" for index, case in enumerate(_INVALID_SHARD_SELECTIONS)],
)
def test_bootstrap_validator_rejects_each_invalid_shard_selection(
    path: str,
    value: object,
    reason: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    _replace(payload, path, value)

    _assert_full_ci(_run_bootstrap_validator(_sign(signing_key, payload), signing_key), reason)


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    _INVALID_NATIVE_SELECTIONS,
    ids=[f"{index}-{case[0]}" for index, case in enumerate(_INVALID_NATIVE_SELECTIONS)],
)
def test_bootstrap_validator_rejects_each_invalid_native_selection(
    path: str,
    value: object,
    reason: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry, payload = _native_selection()
    _replace(payload, path, value)

    _assert_full_ci(
        _run_bootstrap_validator(
            _sign(signing_key, payload),
            signing_key,
            registry=registry,
            workflow_path=_NATIVE_WORKFLOW_PATH,
        ),
        reason,
    )


def test_bootstrap_validator_rejects_a_native_selection_without_a_required_job() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry, payload = _native_selection()
    workflow = _mapping(_sequence(registry["workflows"])[0])
    _mapping(_sequence(workflow["executionJobs"])[0])["needs"] = ["plan"]
    workflow["requiredJobIds"] = ["selected-python-postgres"]
    _replace(payload, "execution.targetRegistryHash", hash_object(registry))

    _assert_full_ci(
        _run_bootstrap_validator(
            _sign(signing_key, payload),
            signing_key,
            registry=registry,
            workflow_path=_NATIVE_WORKFLOW_PATH,
        ),
        "required_target_job_missing",
    )


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("verifiedPlanId", "fallback_plan_test"),
        ("productionAdmissionReceiptId", "production_admission_" + "a" * 32),
        ("verifierVersion", "verification-core/v1"),
        ("fallbackReason", None),
        ("execution.reason", "another reason"),
        ("execution.mode", "selected"),
        ("execution.command", "run-anything"),
    ],
)
def test_bootstrap_validator_rejects_an_inconsistent_signed_fallback(
    path: str,
    value: object,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload(fallback=True)
    _replace(payload, path, value)

    _assert_full_ci(
        _run_bootstrap_validator(_sign(signing_key, payload), signing_key), _STATE_INVALID
    )


@pytest.mark.parametrize("reason", [None, 1])
def test_bootstrap_validator_rejects_a_signed_fallback_without_a_text_reason(
    reason: object,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload(fallback=True)
    _replace(payload, "fallbackReason", reason)
    _replace(payload, "execution.reason", reason)

    _assert_full_ci(
        _run_bootstrap_validator(_sign(signing_key, payload), signing_key), _STATE_INVALID
    )


@pytest.mark.parametrize(("plan_id", "reason"), [(1, _STATE_INVALID), ("", _IDENTITY_INVALID)])
def test_bootstrap_validator_rejects_a_selection_without_a_text_plan_identity(
    plan_id: object,
    reason: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    for path in ("planId", "verifiedPlanId", "execution.verifiedPlanId"):
        _replace(payload, path, plan_id)

    _assert_full_ci(_run_bootstrap_validator(_sign(signing_key, payload), signing_key), reason)


def test_bootstrap_validator_emits_exact_shard_documents_and_parallelism() -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    _replace(payload, f"{_SHARD}.testIds", ["backend/quality-a", "backend/quality-b"])
    _append_shard(payload, _SECOND_SHARD_ID, ["backend/quality-c", "backend/quality-d"])
    _replace(payload, f"{_PROFILE}.maxParallel", 2)
    shards = _sequence(_mapping(_sequence(payload["execution"]["profiles"])[0])["shards"])

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    assert result["plan_valid"] == "true", result
    assert result["fallback"] == "false"
    assert result["reason"] == "signed_plan_valid"
    assert json.loads(result["max_parallel_by_job"]) == {"selected-python-linux": 2}
    matrices = json.loads(result["matrices"])
    assert set(matrices) == {"selected-python-linux"}
    assert set(matrices["selected-python-linux"]) == {"include"}
    rows = _sequence(matrices["selected-python-linux"]["include"])
    assert [(row["provider_job_name"], json.loads(row["shard_json"])) for row in rows] == [
        (
            shard["providerSignal"]["jobName"],
            {
                "schemaVersion": "dynamic-ci-shard/v1",
                "shardId": shard["shardId"],
                "manifestId": shard["manifestId"],
                "executionProfileId": "python-linux",
                "witnessIds": ["python-quality"],
                "testIds": shard["testIds"],
                "providerSignal": shard["providerSignal"],
            },
        )
        for shard in shards
    ]
    assert all(set(row) == {"provider_job_name", "shard_json"} for row in rows)


def test_published_shard_schema_and_example_describe_the_emitted_document() -> None:
    signing_key = Ed25519PrivateKey.generate()
    [document] = _shard_documents(
        _run_bootstrap_validator(_sign(signing_key, _payload()), signing_key)
    )
    emitted = json.loads(document)
    schema = json.loads(_SHARD_SCHEMA_PATH.read_bytes())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    validator.validate(emitted)
    contract = _CONTRACT_PATH.read_text(encoding="utf-8")
    [example] = re.findall(r"^```json\n(.*?)^```$", contract, re.DOTALL | re.MULTILINE)
    assert json.loads(example) == emitted
    for path in ("", "providerSignal"):
        names = set(emitted[path] if path else emitted)
        assert names
        for name in names:
            incomplete = deepcopy(emitted)
            del (incomplete[path] if path else incomplete)[name]
            assert not validator.is_valid(incomplete), (path, name)
        extended = deepcopy(emitted)
        (extended[path] if path else extended)["command"] = "run-anything"
        assert not validator.is_valid(extended), path


@pytest.mark.parametrize(
    ("second_test_id", "policy_parallelism", "reason"),
    [
        ("backend/quality-secondary", 2, None),
        ("backend/quality", 2, "execution_test_identity_duplicate"),
        ("backend/quality-secondary", 1, _PROFILE_INVALID),
    ],
    ids=("disjoint", "duplicate-test", "above-policy-parallelism"),
)
def test_bootstrap_validator_partitions_tests_within_the_signed_parallelism(
    second_test_id: str,
    policy_parallelism: int,
    reason: str | None,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    _append_shard(payload, _SECOND_SHARD_ID, [second_test_id])
    _replace(payload, f"{_PROFILE}.maxParallel", 2)
    _replace(payload, f"{_SHARDING_POLICY}.maxParallel", policy_parallelism)

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    if reason is None:
        assert (result["plan_valid"], result["fallback"]) == ("true", "false"), result
    else:
        _assert_full_ci(result, reason)


@pytest.mark.parametrize(
    ("capacity_reason", "admitted"),
    [("runner capacity is unknown", True), (None, False), ("", False), ("x" * 201, False)],
    ids=("reasoned", "missing", "empty", "oversized"),
)
def test_bootstrap_validator_requires_a_reason_for_conservative_capacity(
    capacity_reason: str | None,
    admitted: bool,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    _replace(payload, f"{_PROFILE}.capacityMode", "conservative")
    _replace(payload, f"{_PROFILE}.capacityReason", capacity_reason)

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    if admitted:
        assert (result["plan_valid"], result["fallback"]) == ("true", "false"), result
    else:
        _assert_full_ci(result, _PROFILE_INVALID)


def test_bootstrap_validator_accepts_a_push_bound_plan() -> None:
    signing_key = Ed25519PrivateKey.generate()

    result = _run_bootstrap_validator(
        _sign(signing_key, _payload(event_name="push")),
        signing_key,
        event_name="push",
    )

    assert result["plan_valid"] == "true"
    assert result["fallback"] == "false"


def test_bootstrap_validator_rejects_auth_mismatch_in_a_signed_fallback() -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload(fallback=True)
    _mapping(payload["authenticatedRun"])["repository"] = "attacker/repository"

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "auth_repository_mismatch"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        (
            "jobWorkflowRef",
            PLAN_REQUEST_WORKFLOW_REF.replace("1" * 40, "2" * 40),
            "auth_job_workflow_ref_mismatch",
        ),
        ("jobWorkflowSha", "2" * 40, "auth_job_workflow_sha_mismatch"),
        ("executionSha", "2" * 40, "auth_execution_sha_mismatch"),
    ],
)
def test_bootstrap_validator_exactly_binds_the_authenticated_plan_requester(
    field: str,
    value: str,
    reason: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    _mapping(payload["authenticatedRun"])[field] = value

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == reason


def test_bootstrap_validator_rejects_unknown_signed_payload_fields() -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    payload["canonicalOrderProbe"] = {"\ue000": 1, "\U00010000": 2}

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "signed_plan_payload_shape_invalid"


@pytest.mark.parametrize("mutation", ["wrong-key", "changed-signature-byte"])
def test_bootstrap_validator_rejects_canonical_invalid_signatures(mutation: str) -> None:
    signing_key = Ed25519PrivateKey.generate()
    envelope = _sign(signing_key, _payload())
    trusted_key = signing_key
    if mutation == "wrong-key":
        trusted_key = Ed25519PrivateKey.generate()
    else:
        signature = bytearray(base64.urlsafe_b64decode(str(envelope["signature"]) + "=="))
        assert len(signature) == 64
        signature[0] ^= 1
        envelope["signature"] = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")

    result = _run_bootstrap_validator(envelope, trusted_key)

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "signed_plan_signature_invalid"


def test_bootstrap_validator_rejects_noncanonical_signature_encodings() -> None:
    signing_key = Ed25519PrivateKey.generate()
    envelope = _sign(signing_key, _payload())
    signature = str(envelope["signature"])
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    final_index = alphabet.index(signature[-1])
    alias = signature[:-1] + alphabet[final_index + 1]
    assert base64.urlsafe_b64decode(signature + "==") == base64.urlsafe_b64decode(alias + "==")

    for mutated_signature in (signature + "==", alias):
        mutated = {**envelope, "signature": mutated_signature}
        result = _run_bootstrap_validator(mutated, signing_key)

        assert result["plan_valid"] == "false"
        assert result["fallback"] == "true"
        assert result["reason"] == "signed_plan_signature_invalid"


def test_bootstrap_validator_routes_each_selected_profile_to_its_static_job() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    payload = _payload(registry=registry)
    _append_second_profile(payload, registry)

    result = _run_bootstrap_validator(
        _sign(signing_key, payload),
        signing_key,
        registry=registry,
        static_job_ids=("selected-python-linux", "selected-python-postgres"),
    )

    assert result["plan_valid"] == "true"
    assert result["fallback"] == "false"
    assert json.loads(result["selected_jobs"]) == [
        "selected-python-linux",
        "selected-python-postgres",
    ]
    assert set(json.loads(result["matrices"])) == {
        "selected-python-linux",
        "selected-python-postgres",
    }


def test_bootstrap_validator_rejects_a_shard_identity_shared_by_two_profiles() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    payload = _payload(registry=registry)
    _append_second_profile(payload, registry, shard_id=_SHARD_ID)

    _assert_full_ci(
        _run_bootstrap_validator(_sign(signing_key, payload), signing_key, registry=registry),
        _SHARD_INVALID,
    )


def test_bootstrap_validator_rejects_selected_profiles_out_of_canonical_order() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    payload = _payload(registry=registry)
    _append_second_profile(payload, registry)
    _sequence(payload["execution"]["profiles"]).reverse()

    _assert_full_ci(
        _run_bootstrap_validator(_sign(signing_key, payload), signing_key, registry=registry),
        _IDENTITY_INVALID,
    )


@pytest.mark.parametrize("execution_kind", ["witness-shards", "native-job-set"])
def test_bootstrap_validator_rejects_a_profile_of_another_registered_workflow(
    execution_kind: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    workflow = _mapping(_sequence(registry["workflows"])[0])
    linux_job, postgres_job = _sequence(workflow["executionJobs"])
    other_path = ".github/workflows/zz-other.yml"
    registry["workflows"] = [
        {**workflow, "executionJobs": [linux_job]},
        {**workflow, "executionJobs": [postgres_job], "workflowPath": other_path},
    ]
    registry["adapterFiles"].append({"path": other_path, "sha256": "0" * 64})
    registry["profiles"][1]["workflowPath"] = other_path
    native = execution_kind == "native-job-set"
    if native:
        for binding in (*registry["workflows"], *registry["profiles"]):
            binding["executionKind"] = execution_kind
        for binding in registry["workflows"]:
            binding["fallbackJobId"] = None
    payload = _payload(registry=registry)
    _append_second_profile(payload, registry)
    if native:
        _use_native_profiles(payload)

    _assert_full_ci(
        _run_bootstrap_validator(
            _sign(signing_key, payload),
            signing_key,
            registry=registry,
            static_job_ids=("selected-python-linux",),
        ),
        _NATIVE_INVALID if native else _PROFILE_INVALID,
    )


@pytest.mark.parametrize(
    ("second_witness_id", "reason"),
    [("python-postgres", None), ("python-quality", _NATIVE_INVALID)],
    ids=("disjoint", "shared"),
)
def test_bootstrap_validator_assigns_each_native_witness_to_one_profile(
    second_witness_id: str,
    reason: str | None,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry, _single_profile_payload = _native_selection()
    payload = _payload(registry=registry, workflow_path=_NATIVE_WORKFLOW_PATH)
    _append_second_profile(payload, registry)
    _use_native_profiles(payload)
    _replace(payload, "execution.profiles.1.witnessIds", [second_witness_id])

    result = _run_bootstrap_validator(
        _sign(signing_key, payload),
        signing_key,
        registry=registry,
        workflow_path=_NATIVE_WORKFLOW_PATH,
    )

    if reason is None:
        assert (result["plan_valid"], result["fallback"]) == ("true", "false"), result
    else:
        _assert_full_ci(result, reason)


@pytest.mark.parametrize(
    ("constraint", "limit", "expected_reason"),
    [
        ("max-shards", 2, None),
        ("max-shards", 1, "profile_execution_invalid"),
        ("max-items", 2, None),
        ("max-items", 1, "execution_shard_invalid"),
        ("shard-order", 2, "profile_execution_invalid"),
    ],
)
def test_bootstrap_validator_enforces_signed_shard_policy(
    constraint: str,
    limit: int,
    expected_reason: str | None,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    execution = _mapping(payload["execution"])
    profile = _mapping(_sequence(execution["profiles"])[0])
    policy = _mapping(_mapping(profile["profile"])["shardingPolicy"])
    first_shard = _mapping(_sequence(profile["shards"])[0])
    if constraint in {"max-shards", "shard-order"}:
        second_shard = deepcopy(first_shard)
        shard_id = (
            "ci_shard_0023456789abcdef0123456789abcdef"
            if constraint == "shard-order"
            else "ci_shard_1123456789abcdef0123456789abcdef"
        )
        second_shard["shardId"] = shard_id
        second_shard["testIds"] = ["backend/quality-secondary"]
        second_shard["providerSignal"] = ProviderSignal.derive(
            execution_profile_id="python-linux",
            shard_id=shard_id,
        ).to_identity_mapping()
        _sequence(profile["shards"]).append(second_shard)
        policy["maxShards"] = limit
        policy["maxParallel"] = limit
    else:
        first_shard["testIds"] = ["backend/quality-a", "backend/quality-b"]
        policy["maxItemsPerShard"] = limit

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    admitted = expected_reason is None
    assert result["plan_valid"] == ("true" if admitted else "false"), result
    assert result["fallback"] == ("false" if admitted else "true"), result
    if expected_reason is not None:
        assert result["reason"] == expected_reason


@pytest.mark.parametrize(("count", "admitted"), [(16, True), (17, False)])
def test_bootstrap_validator_uses_the_canonical_service_profile_bound(
    count: int,
    admitted: bool,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    service_profile_ids = [f"service-{index:02d}" for index in range(count)]
    registry_profile = _mapping(_sequence(registry["profiles"])[0])
    registry_profile["serviceProfileIds"] = service_profile_ids
    payload = _payload(registry=registry)
    signed_profile = _mapping(
        _mapping(_sequence(_mapping(payload["execution"])["profiles"])[0])["profile"]
    )
    signed_profile["serviceProfileIds"] = service_profile_ids

    result = _run_bootstrap_validator(
        _sign(signing_key, payload),
        signing_key,
        registry=registry,
    )

    assert result["plan_valid"] == ("true" if admitted else "false")
    assert result["fallback"] == ("false" if admitted else "true")
    if not admitted:
        assert result["reason"] == "target_registry_profile_invalid"


def test_bootstrap_validator_rejects_an_unselected_shard_job_dependency() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    workflow = _mapping(_sequence(registry["workflows"])[0])
    execution_job = next(
        _mapping(job)
        for job in _sequence(workflow["executionJobs"])
        if _mapping(job)["jobId"] == "selected-python-linux"
    )
    execution_job["needs"] = ["plan", "selected-python-postgres"]

    result = _run_bootstrap_validator(
        _sign(signing_key, _payload(registry=registry)),
        signing_key,
        registry=registry,
    )

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "selected_job_dependency_missing"


def test_bootstrap_validator_selects_native_jobs_without_synthetic_matrices() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry, payload = _native_selection()

    result = _run_bootstrap_validator(
        _sign(signing_key, payload),
        signing_key,
        registry=registry,
        workflow_path=_NATIVE_WORKFLOW_PATH,
    )

    assert result["plan_valid"] == "true"
    assert result["fallback"] == "false"
    assert json.loads(result["matrices"]) == {}
    assert json.loads(result["max_parallel_by_job"]) == {}
    assert json.loads(result["selected_jobs"]) == [
        "selected-python-linux",
        "selected-python-postgres",
    ]


def test_bootstrap_validator_falls_back_before_provider_output_overflow() -> None:
    signing_key = Ed25519PrivateKey.generate()
    payload = _payload()
    test_ids = [f"{index:04d}-" + "x" * 120 for index in range(4_000)]
    _replace(payload, f"{_SHARD}.testIds", test_ids[:1_000])
    for index in range(1, 4):
        _append_shard(
            payload,
            f"ci_shard_{index}" + "f" * 31,
            test_ids[index * 1_000 : (index + 1) * 1_000],
        )

    result = _run_bootstrap_validator(_sign(signing_key, payload), signing_key)

    _assert_full_ci(result, "provider_output_budget_exceeded")


def test_bootstrap_validator_falls_back_when_one_shard_exceeds_a_process_variable() -> None:
    signing_key = Ed25519PrivateKey.generate()
    test_ids = [f"{index:04d}-" + "x" * 93 for index in range(1_800)]
    oversized = _payload()
    _replace(oversized, f"{_SHARD}.testIds", test_ids)
    divided = _payload()
    _replace(divided, f"{_SHARD}.testIds", test_ids[:900])
    _append_shard(divided, _SECOND_SHARD_ID, test_ids[900:])

    rejected = _run_bootstrap_validator(_sign(signing_key, oversized), signing_key)
    admitted = _run_bootstrap_validator(_sign(signing_key, divided), signing_key)

    _assert_full_ci(rejected, "execution_shard_size_exceeded")
    assert (admitted["plan_valid"], admitted["reason"]) == ("true", "signed_plan_valid")
    assert [json.loads(document)["testIds"] for document in _shard_documents(admitted)] == [
        test_ids[:900],
        test_ids[900:],
    ]


def test_bootstrap_validator_admits_the_largest_shard_a_process_can_receive() -> None:
    signing_key = Ed25519PrivateKey.generate()
    smallest = _payload()
    _replace(smallest, f"{_SHARD}.testIds", ["x"])
    [document] = _shard_documents(
        _run_bootstrap_validator(_sign(signing_key, smallest), signing_key)
    )
    available = _MAX_SHARD_DOCUMENT_BYTES - (len(document) - len('["x"]'))
    largest = _payload()
    _replace(largest, f"{_SHARD}.testIds", _test_ids_encoded_in(available))
    oversized = _payload()
    _replace(oversized, f"{_SHARD}.testIds", _test_ids_encoded_in(available + 1))

    admitted = _run_bootstrap_validator(_sign(signing_key, largest), signing_key)
    rejected = _run_bootstrap_validator(_sign(signing_key, oversized), signing_key)

    assert admitted["reason"] == "signed_plan_valid"
    [document] = _shard_documents(admitted)
    assert len(document.encode()) == _MAX_SHARD_DOCUMENT_BYTES
    # The longest variable name that the adoption contract permits.
    name = "CI_COORDINATOR_SHARD_JSON".ljust(70, "_")
    received = subprocess.run(
        ["bash", "-c", f'printf %s "${{{name}}}"'],
        env={"PATH": os.environ["PATH"], name: document},
        check=True,
        capture_output=True,
    )
    assert received.stdout == document.encode()
    _assert_full_ci(rejected, "execution_shard_size_exceeded")


def test_bootstrap_validator_rejects_oversized_file_before_json_parsing() -> None:
    signing_key = Ed25519PrivateKey.generate()

    result = _run_bootstrap_validator_bytes(b"{" + b" " * 1_048_576, signing_key)

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "json_size_invalid"


def test_bootstrap_validator_rejects_symlinked_plan_input() -> None:
    signing_key = Ed25519PrivateKey.generate()
    envelope = _sign(signing_key, _payload())

    result = _run_bootstrap_validator_bytes(
        json.dumps(envelope, separators=(",", ":")).encode(),
        signing_key,
        plan_symlink=True,
    )

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "json_read_failed"


def test_bootstrap_validator_rejects_an_unadmitted_versioned_trust_root() -> None:
    signing_key = Ed25519PrivateKey.generate()

    result = _run_bootstrap_validator_bytes(
        json.dumps(_sign(signing_key, _payload()), separators=(",", ":")).encode(),
        signing_key,
        trust_root_bytes=b"{}\n",
    )

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "plan_trust_root_invalid"


def test_bootstrap_validator_requires_exact_static_job_set() -> None:
    signing_key = Ed25519PrivateKey.generate()

    result = _run_bootstrap_validator(
        _sign(signing_key, _payload()),
        signing_key,
        static_job_ids=("selected-python-linux",),
    )

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "static_job_set_mismatch"


def test_bootstrap_validator_falls_back_when_a_required_job_is_not_selected() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    workflow = _mapping(_sequence(registry["workflows"])[0])
    workflow["requiredJobIds"] = ["selected-python-postgres"]

    result = _run_bootstrap_validator(
        _sign(signing_key, _payload(registry=registry)),
        signing_key,
        registry=registry,
    )

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "required_target_job_missing"


def test_bootstrap_validator_rejects_job_ids_that_alias_in_github_expressions() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    workflow = _mapping(_sequence(registry["workflows"])[0])
    execution_jobs = _sequence(workflow["executionJobs"])
    first_job = _mapping(execution_jobs[0])
    first_job["jobId"] = "SELECTED-PYTHON-POSTGRES"
    first_profile = _mapping(_sequence(registry["profiles"])[0])
    first_profile["jobId"] = "SELECTED-PYTHON-POSTGRES"

    result = _run_bootstrap_validator(
        _sign(signing_key, _payload(registry=registry)),
        signing_key,
        registry=registry,
        static_job_ids=("SELECTED-PYTHON-POSTGRES", "selected-python-postgres"),
    )

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "target_registry_workflow_invalid"


def test_bootstrap_validator_rejects_execution_job_without_the_exact_plan_dependency() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    workflow = _mapping(_sequence(registry["workflows"])[0])
    first_job = _mapping(_sequence(workflow["executionJobs"])[0])
    first_job["needs"] = []

    result = _run_bootstrap_validator(
        _sign(signing_key, _payload(registry=registry)),
        signing_key,
        registry=registry,
    )

    assert result["plan_valid"] == "false"
    assert result["fallback"] == "true"
    assert result["reason"] == "target_registry_execution_jobs_invalid"


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("none", None),
        ("missing-adapter", "target_registry_local_requester_missing"),
        ("job-repository", "auth_job_workflow_ref_mismatch"),
        ("job-path", "auth_job_workflow_ref_mismatch"),
        ("job-ref", "auth_job_workflow_ref_mismatch"),
        ("job-sha", "auth_job_workflow_sha_mismatch"),
        ("opaque-ref", "auth_job_workflow_ref_mismatch"),
        ("empty-ref", "auth_job_workflow_ref_mismatch"),
        ("opaque-sha", "auth_job_workflow_sha_mismatch"),
        ("uppercase-sha", "auth_job_workflow_sha_mismatch"),
    ],
)
def test_bootstrap_validator_binds_local_requester_to_caller_and_adapter_closure(
    mutation: str,
    reason: str | None,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    registry["workflows"][0]["planRequestWorkflowRef"] = LOCAL_PLAN_REQUEST_WORKFLOW_REF
    registry["adapterFiles"].append(
        {
            "path": LOCAL_PLAN_REQUEST_WORKFLOW_PATH,
            "sha256": hashlib.sha256(render_plan_requester()).hexdigest(),
        }
    )
    registry["adapterFiles"].sort(key=lambda row: row["path"])
    if mutation == "missing-adapter":
        registry["adapterFiles"] = [
            row
            for row in registry["adapterFiles"]
            if row["path"] != LOCAL_PLAN_REQUEST_WORKFLOW_PATH
        ]
    workflow_sha = {"opaque-sha": "workflow-sha", "uppercase-sha": "A" * 40}.get(mutation, "1" * 40)
    payload = _payload(registry=registry, workflow_sha=workflow_sha)
    authenticated_run = payload["authenticatedRun"]
    if mutation == "job-repository":
        authenticated_run["jobWorkflowRef"] = authenticated_run["jobWorkflowRef"].replace(
            "example-org/sample-service/", "attacker/sample-service/"
        )
    elif mutation == "job-path":
        authenticated_run["jobWorkflowRef"] = authenticated_run["jobWorkflowRef"].replace(
            "trusted-plan-request.yml", "other-requester.yml"
        )
    elif mutation == "job-ref":
        authenticated_run["jobWorkflowRef"] = authenticated_run["jobWorkflowRef"].replace(
            "refs/heads/master", "refs/heads/other"
        )
    elif mutation == "job-sha":
        authenticated_run["jobWorkflowSha"] = "2" * 40
    elif mutation in {"opaque-ref", "empty-ref"}:
        invalid_ref = "1" * 40 if mutation == "opaque-ref" else "refs/"
        for field in ("jobWorkflowRef", "workflowRef"):
            authenticated_run[field] = authenticated_run[field].replace(
                "refs/heads/master", invalid_ref
            )

    result = _run_bootstrap_validator(
        _sign(signing_key, payload),
        signing_key,
        registry=registry,
        workflow_sha=workflow_sha,
        environment={"CI_WORKFLOW_REF": authenticated_run["workflowRef"]},
    )

    assert result["plan_valid"] == ("true" if reason is None else "false")
    assert result["fallback"] == ("false" if reason is None else "true")
    if reason is not None:
        assert result["reason"] == reason
        assert json.loads(result["selected_jobs"]) == []
    else:
        assert json.loads(result["selected_jobs"]) == ["selected-python-linux"]


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    _INVALID_REGISTRIES,
    ids=[f"{index}-{case[0]}" for index, case in enumerate(_INVALID_REGISTRIES)],
)
def test_bootstrap_validator_rejects_each_invalid_execution_registry(
    path: str,
    value: object,
    reason: str,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    payload = _payload(registry=registry)
    _replace(registry, path, value)
    _replace(payload, "execution.targetRegistryHash", hash_object(registry))

    _assert_full_ci(
        _run_bootstrap_validator(
            _sign(signing_key, payload), signing_key, registry=_canonical(registry)
        ),
        reason,
    )


@pytest.mark.parametrize(
    ("path", "value"),
    [("workflows.0.executionKind", "shell"), ("workflows.0.fallbackJobId", "full-ci")],
)
def test_bootstrap_validator_rejects_each_invalid_native_workflow_registry(
    path: str,
    value: object,
) -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry, payload = _native_selection()
    _replace(registry, path, value)
    _replace(payload, "execution.targetRegistryHash", hash_object(registry))

    _assert_full_ci(
        _run_bootstrap_validator(
            _sign(signing_key, payload),
            signing_key,
            registry=_canonical(registry),
            workflow_path=_NATIVE_WORKFLOW_PATH,
        ),
        _REGISTRY_WORKFLOW_INVALID,
    )


def test_bootstrap_validator_rejects_a_registry_without_the_running_workflow() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry, payload = _native_selection()

    _assert_full_ci(
        _run_bootstrap_validator(_sign(signing_key, payload), signing_key, registry=registry),
        "target_registry_workflow_unknown",
    )


def test_bootstrap_validator_rejects_a_noncanonical_execution_registry() -> None:
    signing_key = Ed25519PrivateKey.generate()
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    reordered = dict(reversed(registry.items()))
    assert reordered == registry

    _assert_full_ci(
        _run_bootstrap_validator(
            _sign(signing_key, _payload(registry=registry)), signing_key, registry=reordered
        ),
        "target_registry_not_canonical",
    )


@pytest.mark.parametrize("mutation", ["noncanonical-document", "other-key-algorithm"])
def test_bootstrap_validator_rejects_an_inexact_trust_root(mutation: str) -> None:
    signing_key = Ed25519PrivateKey.generate()
    public_key = (
        x25519.X25519PrivateKey.generate().public_key()
        if mutation == "other-key-algorithm"
        else signing_key.public_key()
    )
    trust_root = _trust_root(
        public_key.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    if mutation == "noncanonical-document":
        trust_root = b" " + trust_root

    result = _run_bootstrap_validator_bytes(
        json.dumps(_sign(signing_key, _payload()), separators=(",", ":")).encode(),
        signing_key,
        trust_root_bytes=trust_root,
    )

    _assert_full_ci(result, "plan_trust_root_invalid")


def _run_bootstrap_validator(
    envelope: dict[str, Any],
    signing_key: Ed25519PrivateKey,
    *,
    event_name: str = "pull_request",
    registry: dict[str, Any] | None = None,
    static_job_ids: tuple[str, ...] = ("selected-python-linux", "selected-python-postgres"),
    workflow_path: str = _WORKFLOW_PATH,
    workflow_sha: str = "workflow-sha",
    environment: dict[str, str] | None = None,
) -> dict[str, str]:
    return _run_bootstrap_validator_bytes(
        json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode(),
        signing_key,
        event_name=event_name,
        registry=registry,
        static_job_ids=static_job_ids,
        workflow_path=workflow_path,
        workflow_sha=workflow_sha,
        environment_overrides=environment,
    )


def _run_bootstrap_validator_bytes(
    plan_bytes: bytes,
    signing_key: Ed25519PrivateKey,
    *,
    event_name: str = "pull_request",
    registry: dict[str, Any] | None = None,
    static_job_ids: tuple[str, ...] = ("selected-python-linux", "selected-python-postgres"),
    workflow_path: str = _WORKFLOW_PATH,
    workflow_sha: str = "workflow-sha",
    plan_symlink: bool = False,
    trust_root_bytes: bytes | None = None,
    environment_overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    workflow = _read_workflow(_BOOTSTRAP_PATH)
    steps = _sequence(_mapping(_mapping(workflow["jobs"])["plan"])["steps"])
    script = next(step["run"] for step in steps if step.get("id") == "validate")
    public_key_der = signing_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    with TemporaryDirectory(prefix="ci-coordinator-bootstrap-") as directory:
        plan_path = Path(directory) / "plan.json"
        registry_path = Path(directory) / "execution-registry.v1.json"
        trust_root_path = Path(directory) / "plan-trust-root.v1.json"
        output_path = Path(directory) / "github-output"
        if plan_symlink:
            plan_target = Path(directory) / "plan-target.json"
            plan_target.write_bytes(plan_bytes)
            plan_path.symlink_to(plan_target)
        else:
            plan_path.write_bytes(plan_bytes)
        if registry is None:
            registry_path.write_bytes(_REGISTRY_PATH.read_bytes())
        else:
            registry_path.write_text(
                json.dumps(registry, ensure_ascii=False, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
        trust_root_path.write_bytes(
            trust_root_bytes if trust_root_bytes is not None else _trust_root(public_key_der)
        )
        output_path.write_text("", encoding="utf-8")
        environment = {
            **os.environ,
            "CI_COORDINATOR_PLAN_OIDC_AUDIENCE": "ci-coordinator",
            "CI_COORDINATOR_PLAN_TRUST_ROOT_PATH": str(trust_root_path),
            "CI_INSTALLATION_ID": "100",
            "CI_OWNER": "example-org",
            "CI_REPO": "sample-service",
            "CI_REPOSITORY_ID": "200",
            "CI_RUN_ATTEMPT": "1",
            "CI_RUN_ID": "300",
            "CI_WORKFLOW_REF": f"example-org/sample-service/{workflow_path}@refs/heads/master",
            "CI_WORKFLOW_PATH": workflow_path,
            "CI_WORKFLOW_SHA": workflow_sha,
            "GITHUB_OUTPUT": str(output_path),
            "PLAN_PATH": str(plan_path),
            "CI_TARGET_REGISTRY_PATH": str(registry_path),
            "CI_STATIC_JOB_IDS_JSON": json.dumps(static_job_ids, separators=(",", ":")),
            **_event_binding(event_name),
            **(environment_overrides or {}),
        }
        subprocess.run(
            ["bash", "-c", script],
            cwd=_TARGET_REPOSITORY,
            env=environment,
            check=True,
            text=True,
            capture_output=True,
        )
        return dict(line.split("=", 1) for line in output_path.read_text().splitlines() if line)


def _trust_root(public_key_der: bytes) -> bytes:
    return (
        canonical_json(
            {
                "algorithm": "Ed25519",
                "keyId": "key-1",
                "publicKeySpkiBase64": base64.b64encode(public_key_der).decode("ascii"),
                "schemaVersion": "ci-coordinator-plan-trust-root/v1",
            }
        )
        + b"\n"
    )


def _assert_full_ci(result: dict[str, str], reason: str) -> None:
    assert result == {
        "plan_valid": "false",
        "fallback": "true",
        "reason": reason,
        "matrices": "{}",
        "max_parallel_by_job": "{}",
        "selected_jobs": "[]",
    }


def _canonical(document: dict[str, Any]) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(canonical_json(document))
    return value


def _replace(document: dict[str, Any], path: str, value: object) -> None:
    *parents, leaf = path.split(".")
    node: Any = document
    for key in parents:
        node = node[int(key)] if isinstance(node, list) else node[key]
    node[leaf] = value


def _append_shard(payload: dict[str, Any], shard_id: str, test_ids: list[str]) -> None:
    shards = _sequence(_mapping(_sequence(payload["execution"]["profiles"])[0])["shards"])
    shards.append(
        {
            **deepcopy(shards[0]),
            "shardId": shard_id,
            "testIds": test_ids,
            "providerSignal": ProviderSignal.derive(
                execution_profile_id="python-linux",
                shard_id=shard_id,
            ).to_identity_mapping(),
        }
    )


def _shard_documents(result: dict[str, str]) -> list[str]:
    rows = _sequence(json.loads(result["matrices"])["selected-python-linux"]["include"])
    return [str(row["shard_json"]) for row in rows]


def _test_ids_encoded_in(size: int) -> list[str]:
    """Return canonical test IDs whose compact JSON array takes exactly `size` bytes."""
    count = (size - 1) // 103
    lengths = [100] * (count - 1) + [size - 1 - 103 * (count - 1) - 3]
    test_ids = [f"{index:04d}-".ljust(length, "x") for index, length in enumerate(lengths)]
    assert len(json.dumps(test_ids, separators=(",", ":"))) == size
    return test_ids


def _append_second_profile(
    payload: dict[str, Any],
    registry: dict[str, Any],
    *,
    shard_id: str = _SECOND_SHARD_ID,
) -> None:
    second_binding = _mapping(_sequence(registry["profiles"])[1])
    execution = _mapping(payload["execution"])
    first_profile = _mapping(_sequence(execution["profiles"])[0])
    second_profile = deepcopy(first_profile)
    profile = _mapping(second_profile["profile"])
    for field in (
        "capacityClassId",
        "credentialProfileId",
        "fixtureProfileId",
        "permissionProfileId",
        "profileId",
        "runnerProfileId",
        "serviceProfileIds",
    ):
        profile[field] = second_binding[field]
    shard = _mapping(_sequence(second_profile["shards"])[0])
    shard["shardId"] = shard_id
    shard["executionProfileId"] = "python-postgres"
    shard["witnessIds"] = ["python-postgres"]
    shard["testIds"] = ["backend/persistence"]
    shard["providerSignal"] = ProviderSignal.derive(
        execution_profile_id="python-postgres",
        shard_id=shard_id,
    ).to_identity_mapping()
    execution["selectedWitnessIds"] = ["python-postgres", "python-quality"]
    execution["profiles"] = [first_profile, second_profile]


def _use_native_profiles(payload: dict[str, Any]) -> None:
    execution = _mapping(payload["execution"])
    execution["executionKind"] = "native-job-set"
    execution["testManifestId"] = None
    execution["profiles"] = [
        {
            "executionKind": "native-job-set",
            "profile": signed["profile"],
            "jobId": f"selected-{signed['profile']['profileId']}",
            "witnessIds": signed["shards"][0]["witnessIds"],
        }
        for signed in _sequence(execution["profiles"])
    ]


def _native_selection() -> tuple[dict[str, Any], dict[str, Any]]:
    registry = json.loads(_REGISTRY_PATH.read_bytes())
    workflow = _mapping(_sequence(registry["workflows"])[0])
    workflow["workflowPath"] = _NATIVE_WORKFLOW_PATH
    workflow["executionKind"] = "native-job-set"
    workflow["fallbackJobId"] = None
    execution_jobs = _sequence(workflow["executionJobs"])
    _mapping(execution_jobs[0])["needs"] = ["plan", "selected-python-postgres"]
    for binding in _sequence(registry["profiles"]):
        profile_binding = _mapping(binding)
        profile_binding["workflowPath"] = _NATIVE_WORKFLOW_PATH
        profile_binding["executionKind"] = "native-job-set"
    workflow_adapter = next(
        binding
        for binding in _sequence(registry["adapterFiles"])
        if str(binding["path"]).startswith(".github/workflows/")
    )
    workflow_adapter["path"] = _NATIVE_WORKFLOW_PATH
    payload = _payload(registry=registry, workflow_path=_NATIVE_WORKFLOW_PATH)
    _use_native_profiles(payload)
    return registry, payload


def _sign(signing_key: Ed25519PrivateKey, payload: dict[str, Any]) -> dict[str, Any]:
    issued_at = datetime.now(UTC)
    unsigned = {
        "schemaVersion": "dynamic-ci-signed-plan-envelope/v1",
        "keyId": "key-1",
        "algorithm": "Ed25519",
        "issuedAt": issued_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "expiresAt": (issued_at + timedelta(seconds=120))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "payload": payload,
    }
    signature = base64.urlsafe_b64encode(signing_key.sign(canonical_json(unsigned))).rstrip(b"=")
    return {**unsigned, "signature": signature.decode()}


def _payload(
    *,
    event_name: str = "pull_request",
    fallback: bool = False,
    head_sha: str | None = None,
    registry: dict[str, Any] | None = None,
    workflow_path: str = ".github/workflows/ci-coordinator-bootstrap.yml",
    workflow_sha: str = "workflow-sha",
) -> dict[str, Any]:
    binding = _event_binding(event_name)
    expected_head_sha = binding["CI_HEAD_SHA"] if head_sha is None else head_sha
    pull_request_number = binding["CI_PULL_REQUEST_NUMBER"]
    merge_group_head_ref = binding["CI_MERGE_GROUP_HEAD_REF"]
    plan_id = "fallback_plan_test" if fallback else "verified_plan_test"
    reason = "dynamic CI context is unavailable" if fallback else None
    shard_id = _SHARD_ID
    signal = ProviderSignal.derive(
        execution_profile_id="python-linux",
        shard_id=shard_id,
    )
    target_registry = json.loads(_REGISTRY_PATH.read_bytes()) if registry is None else registry
    workflow_binding = next(
        workflow
        for workflow in target_registry["workflows"]
        if workflow["workflowPath"] == workflow_path
    )
    plan_request_workflow_ref = str(workflow_binding["planRequestWorkflowRef"])
    local_requester = plan_request_workflow_ref == LOCAL_PLAN_REQUEST_WORKFLOW_REF
    requester_ref = (
        f"example-org/sample-service/{LOCAL_PLAN_REQUEST_WORKFLOW_PATH}@refs/heads/master"
        if local_requester
        else plan_request_workflow_ref
    )
    requester_sha = workflow_sha if local_requester else plan_request_workflow_ref.rsplit("@", 1)[1]
    execution: dict[str, Any] = (
        {"mode": "full-ci", "reason": reason}
        if fallback
        else {
            "mode": "selected",
            "executionKind": "witness-shards",
            "workflowPath": workflow_path,
            "gateProviderSignal": ProviderSignal.declared_native(
                workflow_path=workflow_path,
                job_id="bootstrap-gate",
                job_name="Dynamic CI Bootstrap",
            ).to_identity_mapping(),
            "verifiedPlanId": plan_id,
            "deterministicPlanId": "deterministic-plan-test",
            "catalogHash": "a" * 64,
            "targetRegistryHash": hash_object(target_registry),
            "selectedObligationIds": ["backend-tests"],
            "omittedObligationIds": ["docs-lint"],
            "selectedWitnessIds": ["python-quality"],
            "testManifestId": "test_manifest_0123456789abcdef0123456789abcdef",
            "profiles": [
                {
                    "executionKind": "witness-shards",
                    "profile": {
                        "profileId": "python-linux",
                        "runnerProfileId": "ubuntu-24-04",
                        "permissionProfileId": "contents-read",
                        "credentialProfileId": "no-credentials",
                        "fixtureProfileId": "no-fixtures",
                        "serviceProfileIds": [],
                        "capacityClassId": "self-hosted-default",
                        "shardingPolicy": {
                            "maxShards": 8,
                            "maxParallel": 8,
                            "maxItemsPerShard": 10000,
                            "setupSecondsPerShard": 1.0,
                            "cpuWeight": 1.0,
                            "wallWeight": 1.0,
                            "operatorWeight": 0.0,
                        },
                    },
                    "shards": [
                        {
                            "shardId": shard_id,
                            "manifestId": ("test_manifest_0123456789abcdef0123456789abcdef"),
                            "executionProfileId": "python-linux",
                            "witnessIds": ["python-quality"],
                            "testIds": ["backend/quality"],
                            "providerSignal": signal.to_identity_mapping(),
                        }
                    ],
                    "maxParallel": 1,
                    "capacityMode": "optimized",
                    "capacityReason": None,
                }
            ],
        }
    )
    return {
        "schemaVersion": "dynamic-ci-signed-plan-payload/v2",
        "planId": plan_id,
        "repository": {
            "installationId": 100,
            "repositoryId": 200,
            "owner": "example-org",
            "repository": "sample-service",
        },
        "request": {
            "schemaVersion": "dynamic-ci-plan-request/v2",
            "requestId": "200:300:1",
            "installationId": 100,
            "repositoryId": 200,
            "owner": "example-org",
            "repository": "sample-service",
            "eventName": event_name,
            "ref": binding["CI_REF"],
            "baseSha": binding["CI_BASE_SHA"],
            "headSha": expected_head_sha,
            "executionSha": binding["CI_EXECUTION_SHA"],
            "workflowRunId": 300,
            "runAttempt": 1,
            "pullRequestNumber": int(pull_request_number) if pull_request_number else None,
            "mergeGroupHeadRef": merge_group_head_ref or None,
        },
        "authenticatedRun": {
            "issuer": "https://token.actions.githubusercontent.com",
            "audience": "ci-coordinator",
            "repository": "example-org/sample-service",
            "repositoryId": 200,
            "ref": binding["CI_REF"],
            "executionSha": binding["CI_EXECUTION_SHA"],
            "runId": 300,
            "runAttempt": 1,
            "eventName": event_name,
            "workflowRef": f"example-org/sample-service/{workflow_path}@refs/heads/master",
            "workflowSha": workflow_sha,
            "jobWorkflowRef": requester_ref,
            "jobWorkflowSha": requester_sha,
            "checkRunId": None,
            "verifiedAt": "2026-07-15T00:00:00+00:00",
            "verifierVersion": "github-oidc/v1",
            "claimHash": None,
        },
        "verifiedPlanId": None if fallback else plan_id,
        "productionAdmissionReceiptId": (None if fallback else "production_admission_" + "a" * 32),
        "execution": execution,
        "verifierVersion": None if fallback else "verification-core/v1",
        "fallbackReason": reason,
    }


def _event_binding(event_name: str) -> dict[str, str]:
    if event_name == "pull_request":
        return {
            "CI_BASE_SHA": "base-sha",
            "CI_EVENT": event_name,
            "CI_EXECUTION_SHA": "execution-sha",
            "CI_HEAD_SHA": "head-sha",
            "CI_MERGE_GROUP_HEAD_REF": "",
            "CI_PULL_REQUEST_NUMBER": "42",
            "CI_REF": "refs/pull/42/merge",
        }
    if event_name == "push":
        return {
            "CI_BASE_SHA": "base-sha",
            "CI_EVENT": event_name,
            "CI_EXECUTION_SHA": "execution-sha",
            "CI_HEAD_SHA": "head-sha",
            "CI_MERGE_GROUP_HEAD_REF": "",
            "CI_PULL_REQUEST_NUMBER": "",
            "CI_REF": "refs/heads/master",
        }
    raise ValueError(f"unsupported test event: {event_name}")


def _read_workflow(path: Path) -> dict[str, Any]:
    parser = YAML(typ="safe")
    return _mapping(parser.load(path.read_text(encoding="utf-8")))


def _mapping(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    return value


def _sequence(value: object) -> list[dict[str, Any]]:
    assert isinstance(value, list)
    assert all(isinstance(item, dict) for item in value)
    return value

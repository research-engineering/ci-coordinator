from __future__ import annotations

import asyncio
import base64
import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from workflow_authority.factories import evidence as workflow_evidence

from ci_coordinator.config_control import (
    RepositoryScope,
    ValidatedEpochDraft,
    admit_policy_document,
)
from ci_coordinator.consumer_contract_lab.model import ConsumerRepository
from ci_coordinator.governance_observation import GovernanceRepository, GovernanceState
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.contracts import (
    GitHubPaginationEvidence,
    GitHubRequest,
    GitHubResponse,
)
from ci_coordinator.integrations.github.workflow_catalog_client import WorkflowCatalogClient
from ci_coordinator.integrations.github.workflow_inventory import GitHubWorkflowInventoryLoader
from ci_coordinator.kernel import canonical_json, sha256_hex
from ci_coordinator.repo_context import (
    ProviderWorkflowInventory,
    ProviderWorkflowInventoryEvidence,
    RevisionWorkflowCapability,
    parse_workflow_capability,
)
from ci_coordinator.target_authority_producers import (
    ObservationSources,
    ProviderAuthoritySources,
    TargetArtifactSources,
    TargetAuthorityProducerError,
    enumerate_observation_candidates,
    enumerate_registration_candidates,
)
from ci_coordinator.target_authority_relation import (
    AuthorityField,
    AuthorityIntroduction,
    TargetAuthorityKey,
    TargetAuthorityRow,
)
from ci_coordinator.workflow_authority import git_blob_oid
from ci_coordinator.workflow_discovery import (
    DiscoveryReport,
    RepositoryIdentity,
    WorkflowSource,
)
from ci_coordinator.workflow_discovery.parser import parse_workflow
from ci_coordinator.workflow_discovery.summary import WorkflowParseFailure

from .factories import (
    REPOSITORY,
    REVISION,
    SCOPE,
    WORKFLOW_DOCUMENT,
    WORKFLOW_PATH,
    digest,
    discovery_report,
    observation_sources,
)


def test_observation_enumerates_the_complete_source_domain_without_expected_keys() -> None:
    sources = observation_sources()

    result = enumerate_observation_candidates(sources)

    expected_ids = {
        "workflow_blob:.github/workflows/ci.yml",
        "workflow:.github/workflows/ci.yml",
        "job:.github/workflows/ci.yml#ci-invocation",
        "job:.github/workflows/ci.yml#gate",
        "job:.github/workflows/ci.yml#plan",
        "job:.github/workflows/ci.yml#plan-request",
        "job:.github/workflows/ci.yml#test",
        "target_policy:dynamic-ci",
        "validation_obligation:repository-quality",
        "validation_witness:python-quality",
        "validation_profile:python-linux",
        "target_registry_metadata:registry",
        "target_registry_workflow:.github/workflows/ci.yml",
        "target_registry_profile:python-linux",
        "consumer_contract_scenario:native-consumer#fallback-change",
        "consumer_contract_scenario:native-consumer#source-change",
        "provider_repository:example-org/consumer",
        ("provider_gate:Repository:example-org/consumer:41:required_status_checks"),
        *(
            f"target_registry_adapter:{item.path}"
            for item in sources.target_artifacts.registry.adapter_files
        ),
    }
    observed_ids = tuple(candidate.candidate_id for candidate in result.candidates)

    assert set(observed_ids) == expected_ids
    assert len(observed_ids) == len(expected_ids)
    assert result.source_commit_id == REVISION
    assert result.workflow_manifest_digest == sources.workflow_evidence.manifest.manifest_digest


def test_enumeration_rejects_provider_workflow_domain_omission() -> None:
    sources = observation_sources()
    workflow_evidence = sources.provider_authority.workflows
    provider = ProviderWorkflowInventory(
        workflow_evidence.inventory.revision_sha,
        (),
        workflow_evidence.inventory.revision_capabilities,
    )
    provider_authority = replace(
        sources.provider_authority,
        workflows=replace(workflow_evidence, inventory=provider),
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(replace(sources, provider_authority=provider_authority))

    assert raised.value.code == "provider_workflow_domain_mismatch"


def test_enumeration_rejects_discovery_and_manifest_content_disagreement() -> None:
    sources = observation_sources()
    changed = workflow_evidence(
        revision=REVISION,
        workflow_content=WORKFLOW_DOCUMENT.replace("name: CI", "name: Changed CI").encode(),
        workflow_path=WORKFLOW_PATH,
        scope=SCOPE,
        owner="example-org",
        name="consumer",
        default_branch="master",
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(replace(sources, workflow_evidence=changed))

    assert raised.value.code == "discovery_manifest_mismatch"


_FOREIGN_REPOSITORIES = {
    "installation": replace(REPOSITORY, scope=RepositoryScope(12, 22)),
    "repository-id": replace(REPOSITORY, scope=RepositoryScope(11, 23)),
    "owner": replace(REPOSITORY, owner="other-org"),
    "name": replace(REPOSITORY, name="other"),
    "default-branch": replace(REPOSITORY, default_branch="main"),
}


@pytest.mark.parametrize("foreign", _FOREIGN_REPOSITORIES.values(), ids=_FOREIGN_REPOSITORIES)
def test_enumeration_rejects_a_discovery_report_of_another_repository(
    foreign: RepositoryIdentity,
) -> None:
    sources = observation_sources()
    # The report describes the same workflow bytes at the same commit.
    report = discovery_report(WORKFLOW_DOCUMENT.encode(), revision=REVISION, repository=foreign)
    assert report.sources == sources.discovery_report.sources

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(replace(sources, discovery_report=report))

    assert raised.value.code == "discovery_source_mismatch"


@pytest.mark.parametrize("source", ["discovery", "provider"])
def test_enumeration_rejects_sources_of_another_commit(source: str) -> None:
    sources = observation_sources()
    # Both commits carry equal workflow bytes, so only the commit identity differs.
    other = observation_sources(revision="b" * 40)
    mixed, code = (
        (replace(sources, discovery_report=other.discovery_report), "discovery_source_mismatch")
        if source == "discovery"
        else (
            replace(sources, provider_authority=other.provider_authority),
            "provider_workflow_revision_mismatch",
        )
    )
    assert enumerate_observation_candidates(sources).source_commit_id == REVISION

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(mixed)

    assert raised.value.code == code


def test_enumeration_requires_a_closed_local_call_graph() -> None:
    document = WORKFLOW_DOCUMENT.replace(
        "jobs:\n", "jobs:\n  reuse:\n    uses: ./.github/workflows/missing.yml\n", 1
    )
    sources = observation_sources(workflow_document=document)
    assert sources.discovery_report.complete
    assert not sources.discovery_report.local_graph_closed

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(sources)

    assert raised.value.code == "discovery_incomplete"


def test_enumeration_rechecks_the_binding_between_commit_and_manifest() -> None:
    sources = observation_sources()
    evidence = sources.workflow_evidence
    unbound = _bypassing_construction(
        evidence,
        source_binding=replace(evidence.source_binding, manifest_digest="0" * 64),
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(replace(sources, workflow_evidence=unbound))

    assert raised.value.code == "source_binding_mismatch"


@pytest.mark.parametrize("foreign", _FOREIGN_REPOSITORIES.values(), ids=_FOREIGN_REPOSITORIES)
def test_enumeration_rechecks_the_repository_of_the_consumer_laboratory(
    foreign: RepositoryIdentity,
) -> None:
    sources = observation_sources()
    target = sources.target_artifacts
    repository = ConsumerRepository(
        foreign.scope.installation_id,
        foreign.scope.repository_id,
        foreign.owner,
        foreign.name,
        foreign.default_branch,
    )
    unbound = _bypassing_construction(
        target, lab_profile=replace(target.lab_profile, repository=repository)
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(replace(sources, target_artifacts=unbound))

    assert raised.value.code == "consumer_lab_source_mismatch"


def _bypassing_construction[T](value: T, **changes: object) -> T:
    """Change a sealed value so that only the enumerator can notice the mismatch."""

    changed = copy.copy(value)
    for name, item in changes.items():
        object.__setattr__(changed, name, item)
    return changed


def test_enumeration_rejects_cross_repository_governance() -> None:
    sources = observation_sources()
    provider = sources.provider_authority
    governance = GovernanceState(
        GovernanceRepository(
            SCOPE,
            101,
            "example-org",
            "other",
            "example-org/other",
            "master",
        ),
        provider.governance.api_version,
        provider.governance.rules,
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        ProviderAuthoritySources(provider.workflows, governance)

    assert raised.value.code == "provider_authority_subject_mismatch"


def test_same_revision_sha_cannot_mix_provider_evidence_across_repositories() -> None:
    sources = observation_sources()
    provider = sources.provider_authority
    workflows = replace(provider.workflows, name="other")
    governance = GovernanceState(
        GovernanceRepository(
            SCOPE,
            101,
            "example-org",
            "other",
            "example-org/other",
            "master",
        ),
        provider.governance.api_version,
        provider.governance.rules,
    )
    other_repository = ProviderAuthoritySources(workflows, governance)

    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(replace(sources, provider_authority=other_repository))

    assert raised.value.code == "provider_workflow_revision_mismatch"


def test_provider_workflow_evidence_rejects_unsafe_subject_text() -> None:
    evidence = observation_sources().provider_authority.workflows

    with pytest.raises(ValueError):
        replace(evidence, owner=".")
    with pytest.raises(ValueError):
        replace(evidence, name="bad/name")
    with pytest.raises(ValueError):
        replace(evidence, default_branch="bad..branch")
    with pytest.raises(ValueError):
        replace(evidence, api_version="v1\0x")


def test_enumeration_rejects_a_source_binding_of_another_manifest() -> None:
    sources = observation_sources()
    evidence = replace(sources.workflow_evidence)
    object.__setattr__(
        evidence,
        "source_binding",
        replace(evidence.source_binding, manifest_digest=digest("another-manifest")),
    )

    assert _enumeration_error(replace(sources, workflow_evidence=evidence)) == (
        "source_binding_mismatch"
    )


@pytest.mark.parametrize("field", ["owner", "name", "default_branch"])
def test_enumeration_rejects_discovery_of_another_repository(field: str) -> None:
    sources = observation_sources()
    report = sources.discovery_report
    change: dict[str, Any] = {field: "another"}
    foreign = _report(report, repository=replace(report.repository, **change))

    assert _enumeration_error(replace(sources, discovery_report=foreign)) == (
        "discovery_source_mismatch"
    )


def test_enumeration_rejects_discovery_or_provider_evidence_of_another_revision() -> None:
    sources = observation_sources()
    foreign = observation_sources(revision="b" * 40)

    assert _enumeration_error(replace(sources, discovery_report=foreign.discovery_report)) == (
        "discovery_source_mismatch"
    )
    assert _enumeration_error(replace(sources, provider_authority=foreign.provider_authority)) == (
        "provider_workflow_revision_mismatch"
    )


def test_enumeration_rejects_an_open_local_call_graph() -> None:
    sources = observation_sources(
        workflow_document=f"{WORKFLOW_DOCUMENT}  unresolved:\n"
        "    uses: ./.github/workflows/absent.yml\n"
    )
    assert sources.discovery_report.complete
    assert not sources.discovery_report.local_graph_closed

    assert _enumeration_error(sources) == "discovery_incomplete"


def test_enumeration_rejects_a_workflow_without_a_parsed_summary() -> None:
    sources = observation_sources()
    path = ".github/workflows/unparsed.yml"
    content = b"[]\n"
    source = WorkflowSource(path, git_blob_oid(content), len(content), content)
    failure = parse_workflow(source, scope=SCOPE, revision=REVISION, default_branch="master")
    assert isinstance(failure, WorkflowParseFailure)
    report = sources.discovery_report
    incomplete = _report(
        report,
        sources=(*report.sources, source.identity),
        unknowns=(*report.unknowns, failure.unknown),
        complete=False,
    )
    assert incomplete.local_graph_closed

    assert _enumeration_error(
        replace(
            sources,
            workflow_evidence=workflow_evidence(
                revision=REVISION,
                workflow_content=WORKFLOW_DOCUMENT.encode(),
                extra_workflows=((path, content),),
            ),
            discovery_report=incomplete,
        )
    ) == ("discovery_incomplete")


@pytest.mark.parametrize(
    ("identity", "code"),
    [
        ({"repositoryId": 99}, "policy_scope_mismatch"),
        ({"owner": "another"}, "consumer_lab_source_mismatch"),
        ({"name": "another"}, "consumer_lab_source_mismatch"),
        ({"defaultBranch": "another"}, "consumer_lab_source_mismatch"),
    ],
    ids=["scope", "owner", "name", "default-branch"],
)
def test_enumeration_rejects_target_artifacts_of_another_repository(
    identity: dict[str, object],
    code: str,
) -> None:
    sources = observation_sources()
    foreign = _target_artifacts_of(sources.target_artifacts, identity)

    assert _enumeration_error(replace(sources, target_artifacts=foreign)) == code


@pytest.mark.parametrize("defect", ["missing", "additional"])
def test_enumeration_rejects_an_inexact_revision_capability_domain(defect: str) -> None:
    sources = observation_sources()
    inventory = sources.provider_authority.workflows.inventory
    capabilities = (
        ()
        if defect == "missing"
        else (
            *inventory.revision_capabilities,
            _capability(WORKFLOW_DOCUMENT, path=".github/workflows/extra.yml"),
        )
    )

    assert _enumeration_error(_with_capabilities(sources, capabilities)) == (
        "workflow_domain_mismatch"
    )


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (
            lambda document: f"{document}  verify:\n    runs-on: ubuntu-latest\n    steps: []\n",
            "workflow_job_domain_mismatch",
        ),
        (
            lambda document: document.replace("needs: plan\n", "needs: [plan, plan-request]\n"),
            "workflow_needs_mismatch",
        ),
        (
            lambda document: document.replace("  push:\n", "  push:\n  pull_request:\n"),
            "workflow_trigger_mismatch",
        ),
    ],
    ids=["jobs", "needs", "triggers"],
)
def test_enumeration_rejects_parsers_that_disagree_on_one_workflow(
    change: Callable[[str], str],
    code: str,
) -> None:
    sources = observation_sources()
    changed = change(WORKFLOW_DOCUMENT)
    assert changed != WORKFLOW_DOCUMENT

    assert _enumeration_error(_with_capabilities(sources, (_capability(changed),))) == code


def test_target_artifact_epoch_requires_a_dynamic_policy() -> None:
    target = observation_sources().target_artifacts

    with pytest.raises(TargetAuthorityProducerError) as raised:
        _target_artifacts_of(target, {"dynamicCi": None})

    assert raised.value.code == "dynamic_policy_absent"


def test_target_artifact_epoch_rejects_a_registry_of_another_catalog() -> None:
    target = observation_sources().target_artifacts
    registry = replace(
        target.registry,
        profiles=(replace(target.registry.profiles[0], profile_id="another-profile"),),
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        replace(target, registry=registry)

    assert raised.value.code == "registry_catalog_mismatch"


@pytest.mark.parametrize(
    "change",
    [
        {"expected_coordinator_commit": "c" * 40},
        {"workflow_path": ".github/workflows/another.yml"},
    ],
    ids=["generator", "workflow"],
)
def test_target_artifact_epoch_rejects_a_profile_of_another_registry(
    change: dict[str, Any],
) -> None:
    target = observation_sources().target_artifacts

    with pytest.raises(TargetAuthorityProducerError) as raised:
        replace(target, lab_profile=replace(target.lab_profile, **change))

    assert raised.value.code == "consumer_registry_mismatch"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("installation_id", 99),
        ("repository_id", 99),
        ("owner", "another"),
        ("name", "another"),
        ("default_branch", "another"),
    ],
)
def test_target_artifact_epoch_rejects_a_profile_of_another_repository(
    field: str,
    value: Any,
) -> None:
    target = observation_sources().target_artifacts
    repository = replace(target.lab_profile.repository, **{field: value})

    with pytest.raises(TargetAuthorityProducerError) as raised:
        replace(target, lab_profile=replace(target.lab_profile, repository=repository))

    assert raised.value.code == "target_artifact_repository_mismatch"


def test_target_artifact_epoch_rejects_same_profile_with_changed_corpus() -> None:
    sources = observation_sources()
    target = sources.target_artifacts
    first = target.scenarios.scenarios[0]
    changed = replace(first, scenario_id=f"{first.scenario_id}-changed")
    corpus = replace(
        target.scenarios,
        scenarios=(changed, *target.scenarios.scenarios[1:]),
    )

    with pytest.raises(TargetAuthorityProducerError) as raised:
        TargetArtifactSources(target.policy, target.registry, target.lab_profile, corpus)

    assert raised.value.code == "consumer_contract_epoch_mismatch"


def test_safety_unknowns_remain_unknown_in_authority_fields() -> None:
    document = WORKFLOW_DOCUMENT.replace("on:\n  push:", "on: ${{ inputs.event }}")

    result = enumerate_observation_candidates(observation_sources(workflow_document=document))

    workflow = next(
        candidate
        for candidate in result.candidates
        if candidate.candidate_id == "workflow:.github/workflows/ci.yml"
    )
    semantic_projection = next(
        entry.field for entry in workflow.fields if entry.name == "semanticProjection"
    )
    trigger_surface = next(
        entry.field for entry in workflow.fields if entry.name == "triggerSurface"
    )
    assert semantic_projection.state == "unknown"
    assert trigger_surface.state == "unknown"


def test_builtin_enumeration_of_a_static_workflow_cannot_close_the_relation() -> None:
    document = WORKFLOW_DOCUMENT.replace("name: CI\n", "name: CI\npermissions: {}\n").replace(
        "runs-on: ubuntu-latest\n", "runs-on: ubuntu-24.04\n    timeout-minutes: 5\n"
    )

    result = enumerate_observation_candidates(observation_sources(workflow_document=document))

    unknown = {
        candidate
        for candidate in result.candidates
        if any(entry.field.state == "unknown" for entry in candidate.fields)
    }
    assert {candidate.candidate_id for candidate in unknown} == {
        candidate.candidate_id
        for candidate in result.candidates
        if candidate.projected_family in {"workflow", "job", "provider_gate", "provider_repository"}
    }
    assert unknown
    for candidate in unknown:
        row = TargetAuthorityRow(
            TargetAuthorityKey(candidate.projected_family, candidate.candidate_id),
            "authority",
            "target-owner",
            candidate.source_locator,
            candidate.fields,
        )
        with pytest.raises(ValueError, match="requires one complete exact row"):
            AuthorityIntroduction(row, "owner decision")


def test_provider_undisclosed_bypass_authority_remains_unknown() -> None:
    result = enumerate_observation_candidates(observation_sources())
    gate = next(
        candidate
        for candidate in result.candidates
        if candidate.projected_family == "provider_gate"
    )
    fields = {entry.name: entry.field for entry in gate.fields}

    assert fields["bypassActors"].state == "unknown"
    assert fields["checkAppBinding"].state == "present"
    assert fields["requiredCheckIdentity"].state == "present"


@pytest.mark.parametrize("effective_rules", [True, False])
def test_unread_classic_branch_protection_is_stated_for_every_repository(
    effective_rules: bool,
) -> None:
    sources = observation_sources()
    provider = sources.provider_authority
    if not effective_rules:
        provider = replace(provider, governance=replace(provider.governance, rules=()))

    result = enumerate_observation_candidates(replace(sources, provider_authority=provider))

    kinds = [candidate.kind for candidate in result.candidates]
    assert kinds.count("provider_gate") == (1 if effective_rules else 0)
    repository = next(item for item in result.candidates if item.kind == "provider_repository")
    fields = {entry.name: entry.field for entry in repository.fields}
    assert fields["classicBranchProtection"] == AuthorityField.unknown(
        "effective branch rules do not disclose classic branch protection"
    )
    assert {name for name, item in fields.items() if item.state != "unknown"} == {
        "apiVersion",
        "defaultBranch",
        "repositoryIdentity",
    }


def test_non_ci_revision_changes_provenance_but_not_authority_rows() -> None:
    first = enumerate_observation_candidates(observation_sources(revision="a" * 40))
    second = enumerate_observation_candidates(observation_sources(revision="b" * 40))

    assert first.source_binding_digest != second.source_binding_digest
    assert first.discovery_report_digest != second.discovery_report_digest
    assert first.candidate_set_digest != second.candidate_set_digest
    assert first.authority_domain_digest == second.authority_domain_digest
    assert first.workflow_manifest_digest == second.workflow_manifest_digest
    assert first.provider_authority_digest == second.provider_authority_digest
    assert tuple(item.evidence_digest for item in first.candidates) == tuple(
        item.evidence_digest for item in second.candidates
    )


def test_registration_and_observation_enumerate_target_declarations_independently() -> None:
    sources = observation_sources()

    registration = enumerate_registration_candidates(sources.target_artifacts)
    observation = enumerate_observation_candidates(sources)

    observed = {candidate.candidate_id: candidate for candidate in observation.candidates}
    assert registration.target_artifact_epoch_digest == (observation.target_artifact_epoch_digest)
    assert all(
        candidate.candidate_id in observed
        and candidate.evidence_digest == observed[candidate.candidate_id].evidence_digest
        for candidate in registration.candidates
    )


@pytest.mark.parametrize("include_platforms", [False, True])
@pytest.mark.parametrize("extra_source", [False, True])
def test_real_inventory_loader_preserves_the_complete_producer_authority_domain(
    include_platforms: bool, extra_source: bool
) -> None:
    sources = observation_sources()
    repository = sources.workflow_evidence.manifest.repository
    transport = _WorkflowPopulationTransport(include_platforms, extra_source)
    loader = GitHubWorkflowInventoryLoader(
        WorkflowCatalogClient(transport, api_version=GITHUB_API_VERSION)
    )
    inventory = asyncio.run(
        loader.load(repository, revision_sha=REVISION, required_paths=(WORKFLOW_PATH,))
    )
    assert inventory is not None, "actual catalogue and content decoding must succeed"
    assert [request.path for request in transport.requests] == [
        "/repos/example-org/consumer/actions/workflows",
        f"/repos/example-org/consumer/contents/{WORKFLOW_PATH}",
    ]
    assert [
        [(item.name, item.value) for item in request.query] for request in transport.requests
    ] == [[("page", "1"), ("per_page", "100")], [("ref", REVISION)]]
    actual_sources = replace(
        sources,
        provider_authority=ProviderAuthoritySources(
            inventory, sources.provider_authority.governance
        ),
    )
    if extra_source:
        assert len(inventory.inventory.default_branch_workflows) == 2
        with pytest.raises(TargetAuthorityProducerError) as raised:
            enumerate_observation_candidates(actual_sources)
        assert raised.value.code == "provider_workflow_domain_mismatch"
    else:
        assert inventory == sources.provider_authority.workflows
        expected = enumerate_observation_candidates(sources)
        actual = enumerate_observation_candidates(actual_sources)
        assert actual == expected
        assert actual.candidate_set_digest == expected.candidate_set_digest
        assert actual.authority_domain_digest == expected.authority_domain_digest
        assert actual.provider_authority_digest == expected.provider_authority_digest


def test_evidence_describes_a_disabled_workflow_that_activation_refuses() -> None:
    disabled = ".github/workflows/nightly.yml"
    sources = observation_sources(extra_workflows=((disabled, WORKFLOW_DOCUMENT.encode()),))
    repository = sources.workflow_evidence.manifest.repository

    def load(paths: tuple[str, ...], **mode: bool) -> ProviderWorkflowInventoryEvidence | None:
        transport = _WorkflowPopulationTransport(False, False, {disabled: "disabled_manually"})
        loader = GitHubWorkflowInventoryLoader(
            WorkflowCatalogClient(transport, api_version=GITHUB_API_VERSION)
        )
        return asyncio.run(
            loader.load(repository, revision_sha=REVISION, required_paths=paths, **mode)
        )

    def observe(inventory: ProviderWorkflowInventoryEvidence | None) -> ObservationSources:
        assert inventory is not None
        governance = sources.provider_authority.governance
        return replace(sources, provider_authority=ProviderAuthoritySources(inventory, governance))

    every_path = (WORKFLOW_PATH, disabled)
    assert load(every_path) is None
    assert _enumeration_error(observe(load((WORKFLOW_PATH,)))) == "workflow_domain_mismatch"
    missing = tuple(sorted((*every_path, ".github/workflows/absent.yml")))
    assert load(missing, include_disabled=True) is None

    result = enumerate_observation_candidates(observe(load(every_path, include_disabled=True)))

    states = {
        candidate.candidate_id: json.loads(entry.field.canonical_value or b"")["state"]
        for candidate in result.candidates
        if candidate.kind == "workflow"
        for entry in candidate.fields
        if entry.name == "activeState"
    }
    assert states == {f"workflow:{WORKFLOW_PATH}": "active", f"workflow:{disabled}": "disabled"}


def _enumeration_error(sources: ObservationSources) -> str:
    with pytest.raises(TargetAuthorityProducerError) as raised:
        enumerate_observation_candidates(sources)
    return raised.value.code


def _report(report: DiscoveryReport, **changes: object) -> DiscoveryReport:
    values: dict[str, object] = {
        name: getattr(report, name)
        for name in (
            "repository",
            "revision",
            "sources",
            "workflows",
            "call_edges",
            "facts",
            "unknowns",
            "complete",
            "local_graph_closed",
        )
    }
    return DiscoveryReport.create(**{**values, **changes})  # type: ignore[arg-type]


def _capability(document: str, *, path: str = WORKFLOW_PATH) -> RevisionWorkflowCapability:
    capability = parse_workflow_capability(document.encode(), path=path, revision_sha=REVISION)
    assert capability is not None
    return capability


def _with_capabilities(
    sources: ObservationSources,
    capabilities: tuple[RevisionWorkflowCapability, ...],
) -> ObservationSources:
    provider = sources.provider_authority
    inventory = replace(provider.workflows.inventory, revision_capabilities=capabilities)
    return replace(
        sources,
        provider_authority=replace(
            provider, workflows=replace(provider.workflows, inventory=inventory)
        ),
    )


def _target_artifacts_of(
    target: TargetArtifactSources,
    repository: dict[str, object],
) -> TargetArtifactSources:
    """Rebuild a self-consistent epoch whose policy document has changed repository members."""

    document = json.loads(target.policy.source_bytes)
    document["repository"].update(repository)
    for rule in document["repository"]["rules"]:
        rule["on"]["branches"] = [document["repository"]["defaultBranch"]]
    declared = {name: value for name, value in document["repository"].items() if value is not None}
    policy = admit_policy_document(canonical_json({**document, "repository": declared}), "json")
    assert isinstance(policy, ValidatedEpochDraft)
    profile = target.lab_profile
    return replace(
        target,
        policy=policy,
        lab_profile=replace(
            profile,
            repository=replace(
                profile.repository,
                repository_id=declared["repositoryId"],
                owner=declared["owner"],
                name=declared["name"],
                default_branch=declared["defaultBranch"],
            ),
            dynamic_policy=replace(profile.dynamic_policy, sha256=sha256_hex(policy.source_bytes)),
        ),
    )


@dataclass
class _WorkflowPopulationTransport:
    include_platforms: bool
    extra_source: bool
    other_states: dict[str, str] = field(default_factory=dict)
    requests: list[GitHubRequest] = field(default_factory=list)

    async def send(self, request: GitHubRequest) -> GitHubResponse:
        self.requests.append(request)
        total: int | None = None
        payload: dict[str, object]
        if request.operation == "workflow_catalog.list_workflows":
            rows = [{"id": 101, "path": WORKFLOW_PATH, "state": "active"}]
            if self.include_platforms:
                rows.extend(
                    {"id": identity, "path": path, "state": "active"}
                    for identity, path in (
                        (901, "dynamic/dependabot/update-graph"),
                        (902, "dynamic/github-code-scanning/codeql"),
                    )
                )
            if self.extra_source:
                rows.append({"id": 201, "path": ".github/workflows/extra.yml", "state": "active"})
            rows.extend(
                {"id": 301 + index, "path": path, "state": state}
                for index, (path, state) in enumerate(self.other_states.items())
            )
            total = len(rows)
            payload = {"total_count": total, "workflows": rows}
        elif request.operation == "workflow_catalog.get_content":
            content = WORKFLOW_DOCUMENT.encode()
            payload = {
                "type": "file",
                "path": request.path.partition("/contents/")[2],
                "encoding": "base64",
                "size": len(content),
                "content": base64.b64encode(content).decode("ascii"),
            }
        else:
            raise AssertionError(f"unexpected provider operation: {request.operation}")
        return GitHubResponse(
            status=200,
            api_version=GITHUB_API_VERSION,
            headers=(),
            body=json.dumps(payload, separators=(",", ":")).encode(),
            pagination=GitHubPaginationEvidence(True, 1, total, None, "not_paginated"),
        )

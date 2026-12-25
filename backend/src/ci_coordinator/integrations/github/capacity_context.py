"""Revision-bound GitHub inputs for runner-capacity optimization."""

from __future__ import annotations

from typing import Final

from ci_coordinator.execution_orchestration import (
    SHORTEST_JOB_LIMIT_MINUTES,
    FullCiJobLimits,
    ProviderSignal,
    TargetExecutionRegistry,
)
from ci_coordinator.integrations.github._routes import GitHubRepository
from ci_coordinator.integrations.github.adapter_snapshot import GitHubAdapterSnapshotLoader
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.git_snapshot import GitHubGitSnapshotReader
from ci_coordinator.integrations.github.transport import InstallationTransportFactory
from ci_coordinator.integrations.github.workflow_discovery_client import (
    WorkflowDiscoveryClient,
)
from ci_coordinator.integrations.github.workflow_discovery_decoding import (
    is_github_object_id,
)
from ci_coordinator.kernel import utf16_sort_key
from ci_coordinator.plan_issuance import PlanRequest
from ci_coordinator.repo_context.workflow_inventory import ProviderWorkflowInventory
from ci_coordinator.runner_capacity import (
    MAX_TEST_MANIFEST_BYTES,
    TrustedCapacityManifest,
    TrustedExecutionInputs,
    bind_capacity_class_selectors,
    parse_test_manifest,
)

CAPACITY_MANIFEST_PATH: Final = ".ci-coordinator/test-manifest.v1.json"


class GitHubCapacityInputsProvider:
    """Load exact-revision target authority and optional shard-capacity evidence."""

    def __init__(self, transport_factory: InstallationTransportFactory) -> None:
        self._transport_factory = transport_factory

    async def load(
        self,
        request: PlanRequest,
        execution_authority_sha: str,
        /,
    ) -> TrustedExecutionInputs | None:
        if type(request) is not PlanRequest:
            raise TypeError("capacity context requires exact request and authority revision")
        if not is_github_object_id(execution_authority_sha):
            return None
        transport = self._transport_factory.for_installation(
            request.installation_id, repository_id=request.repository_id
        )
        git_client = WorkflowDiscoveryClient(
            transport,
            api_version=GITHUB_API_VERSION,
        )
        repository = GitHubRepository(request.owner, request.repository)
        snapshot = await GitHubAdapterSnapshotLoader(git_client).load(
            repository,
            revision_sha=execution_authority_sha,
        )
        if snapshot is None:
            return None
        registry = snapshot.registry
        inventory = snapshot.workflow_inventory
        workflow_adapter_files = tuple(item for item in registry.adapter_files if item.is_workflow)
        required_paths = tuple(item.path for item in workflow_adapter_files)
        if (
            not inventory.admits_local_reusable_workflow_closure(
                root_paths=tuple(
                    sorted(
                        (item.workflow_path for item in registry.workflows),
                        key=utf16_sort_key,
                    )
                ),
                expected_paths=required_paths,
            )
            or any(
                not inventory.admits_static_gate(
                    workflow_path=item.workflow_path,
                    job_id=item.gate_job_id,
                    job_name=item.gate_signal_name,
                    required_dependencies=item.gate_dependencies,
                    require_default_branch_activation=False,
                )
                for item in registry.workflows
            )
            or any(
                not inventory.admits_exact_job_topology(
                    workflow_path=workflow.workflow_path,
                    expected=workflow.job_topology,
                    require_default_branch_activation=False,
                )
                for workflow in registry.workflows
            )
            or any(
                not inventory.admits_control_plane(
                    workflow_path=workflow.workflow_path,
                    execution_kind=workflow.execution_kind,
                    invocation_job_id=workflow.invocation_job_id,
                    plan_request_job_id=workflow.plan_request_job_id,
                    plan_request_workflow_ref=workflow.plan_request_workflow_ref,
                    plan_job_id=workflow.plan_job_id,
                    fallback_job_id=workflow.fallback_job_id,
                    gate_job_id=workflow.gate_job_id,
                    execution_job_ids=workflow.execution_job_ids,
                )
                for workflow in registry.workflows
            )
        ):
            return None
        selectors = bind_capacity_class_selectors(registry, inventory)
        native_jobs = _named_native_jobs(registry, inventory)
        full_ci_job_limits = _full_ci_job_limits(registry, inventory)
        target_only = TrustedExecutionInputs(
            target_registry=registry,
            capacity_manifest=None,
            capacity_selectors=selectors,
            native_jobs=native_jobs,
            full_ci_job_limits=full_ci_job_limits,
        )
        if all(workflow.execution_kind == "native-job-set" for workflow in registry.workflows):
            return target_only
        # Shards run on the executed tree, which may hold tests the head does not.
        manifest_content = await GitHubGitSnapshotReader(git_client).regular_file(
            repository,
            revision_sha=request.execution_sha,
            path=CAPACITY_MANIFEST_PATH,
            maximum_bytes=MAX_TEST_MANIFEST_BYTES,
        )
        if manifest_content is None:
            return target_only
        manifest = parse_test_manifest(manifest_content)
        if manifest is None:
            return target_only
        return TrustedExecutionInputs(
            target_registry=registry,
            capacity_manifest=TrustedCapacityManifest(
                tests=manifest.tests,
                duration_history=manifest.duration_history,
            ),
            capacity_selectors=selectors,
            native_jobs=native_jobs,
            full_ci_job_limits=full_ci_job_limits,
        )


def _named_native_jobs(
    registry: TargetExecutionRegistry,
    inventory: ProviderWorkflowInventory,
) -> tuple[ProviderSignal, ...]:
    """Project the jobs whose provider name is fixed by the admitted workflow revision."""
    names = {item.path: dict(item.provider_job_names) for item in inventory.revision_capabilities}
    return tuple(
        ProviderSignal.declared_native(
            workflow_path=workflow.workflow_path,
            job_id=job_id,
            job_name=names[workflow.workflow_path][job_id],
        )
        for workflow in registry.workflows
        if workflow.execution_kind == "native-job-set"
        for job_id in workflow.execution_job_ids
        if job_id in names[workflow.workflow_path]
    )


def _full_ci_job_limits(
    registry: TargetExecutionRegistry,
    inventory: ProviderWorkflowInventory,
) -> tuple[tuple[str, FullCiJobLimits], ...]:
    """Project when the provider stops each job that a FullCI run of a workflow executes."""
    capabilities = {item.path: item for item in inventory.revision_capabilities}
    projected: list[tuple[str, FullCiJobLimits]] = []
    for workflow in registry.workflows:
        capability = capabilities[workflow.workflow_path]
        names = dict(capability.provider_job_names)
        limits = dict(capability.job_timeout_minutes)
        executed = (
            workflow.execution_job_ids
            if workflow.fallback_job_id is None
            else (workflow.fallback_job_id,)
        )
        # One job with a hidden limit hides the limit of every job that shares its name.
        hidden = {names.get(job_id) for job_id in executed if job_id not in limits}
        named: dict[str, int] = {}
        others: list[int] = []
        for job_id in executed:
            name = names.get(job_id)
            minutes = limits.get(job_id, SHORTEST_JOB_LIMIT_MINUTES)
            if name is None or name in hidden:
                others.append(minutes)
                continue
            named[name] = min(minutes, named.get(name, minutes))
        projected.append(
            (
                workflow.workflow_path,
                FullCiJobLimits(
                    named=tuple(sorted(named.items(), key=lambda item: utf16_sort_key(item[0]))),
                    other_minutes=min(others, default=None),
                ),
            )
        )
    return tuple(projected)

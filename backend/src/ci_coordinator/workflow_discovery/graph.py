"""Deterministic same-snapshot reusable-workflow graph analysis."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from ci_coordinator.kernel import utf16_sort_key
from ci_coordinator.workflow_discovery._validation import (
    MAX_REMOTE_REF_BYTES,
    is_full_sha1,
    require_text,
    require_workflow_path,
)
from ci_coordinator.workflow_discovery.evidence import Fact, Provenance, Unknown
from ci_coordinator.workflow_discovery.graph_model import (
    CallEdge,
    CallKind,
    CallStatus,
    GraphAnalysis,
    call_graph_is_closed,
)
from ci_coordinator.workflow_discovery.summary import ParsedWorkflow

_MAX_LOCAL_CALL_DEPTH = 10
_MAX_UNIQUE_CALLED_WORKFLOWS = 50


@dataclass(frozen=True, slots=True)
class _EdgeDraft:
    caller_path: str
    caller_job_id: str
    uses: str
    kind: CallKind
    status: CallStatus
    target_path: str | None
    remote_ref: str | None
    remote_ref_immutable: bool | None
    provenance: Provenance


def analyze_call_graph(
    workflows: tuple[ParsedWorkflow, ...],
    source_paths: Iterable[str],
) -> GraphAnalysis:
    # A present source without a parsed workflow has no callable answer.
    callable_by_path: dict[str, bool | None] = dict.fromkeys(source_paths)
    callable_by_path.update(
        (workflow.summary.path, "workflow_call" in (workflow.summary.triggers or ()))
        for workflow in workflows
    )
    evidence = _uses_provenance(workflows)
    drafts = [
        _edge_draft(
            workflow.summary.path,
            job.job_id,
            job.uses,
            job.uses_dynamic,
            callable_by_path,
            evidence[job.subject_id],
        )
        for workflow in workflows
        for job in workflow.summary.jobs
        if job.uses is not None
    ]
    local_pairs = {
        (draft.caller_path, draft.target_path)
        for draft in drafts
        if draft.kind == "local" and draft.status == "resolved" and draft.target_path is not None
    }
    cycle_pairs = _cycle_pairs(local_pairs)
    depth_exceeded_pairs = _depth_exceeded_pairs(local_pairs - cycle_pairs)
    over_limit_callers = _over_limit_callers(drafts)
    classified = [
        replace(draft, status="cycle")
        if (draft.caller_path, draft.target_path) in cycle_pairs
        else replace(draft, status="depth_exceeded")
        if (draft.caller_path, draft.target_path) in depth_exceeded_pairs
        else replace(draft, status="unique_limit_exceeded")
        if draft.status in {"remote", "resolved"} and draft.caller_path in over_limit_callers
        else draft
        for draft in drafts
    ]
    edges = tuple(
        sorted(
            (
                CallEdge.create(
                    caller_workflow_path=draft.caller_path,
                    caller_job_id=draft.caller_job_id,
                    uses=draft.uses,
                    kind=draft.kind,
                    status=draft.status,
                    target_path=draft.target_path,
                    remote_ref=draft.remote_ref,
                    remote_ref_immutable=draft.remote_ref_immutable,
                    provenance=draft.provenance,
                )
                for draft in classified
            ),
            key=lambda item: utf16_sort_key(item.edge_id),
        )
    )
    facts, unknowns = _graph_evidence(edges)
    declared_unknowns = (unknown for workflow in workflows for unknown in workflow.unknowns)
    return GraphAnalysis(edges, facts, unknowns, call_graph_is_closed(edges, declared_unknowns))


def _uses_provenance(workflows: tuple[ParsedWorkflow, ...]) -> dict[str, Provenance]:
    result: dict[str, Provenance] = {}
    for workflow in workflows:
        for fact in workflow.facts:
            if fact.field == "job.uses":
                result[fact.subject_id] = fact.provenance
        for unknown in workflow.unknowns:
            if unknown.field == "job.uses":
                result[unknown.subject_id] = unknown.provenance
    return result


def _edge_draft(
    caller_path: str,
    job_id: str,
    uses: str,
    uses_dynamic: bool,
    callable_by_path: Mapping[str, bool | None],
    provenance: Provenance,
) -> _EdgeDraft:
    if uses_dynamic:
        return _EdgeDraft(
            caller_path, job_id, uses, "dynamic", "dynamic", None, None, None, provenance
        )
    if uses.startswith(("./", "$/")):
        target = uses[2:]
        if "@" in target:
            return _EdgeDraft(
                caller_path, job_id, uses, "unknown", "invalid", None, None, None, provenance
            )
        try:
            require_workflow_path(target)
        except ValueError:
            return _EdgeDraft(
                caller_path, job_id, uses, "unknown", "invalid", None, None, None, provenance
            )
        return _EdgeDraft(
            caller_path,
            job_id,
            uses,
            "local",
            _local_call_status(target, callable_by_path),
            target,
            None,
            None,
            provenance,
        )
    coordinate, separator, remote_ref = uses.rpartition("@")
    parts = coordinate.split("/")
    if (
        separator
        and _remote_ref_is_admitted(remote_ref)
        and len(parts) == 5
        and all(parts[index] for index in (0, 1, 4))
        and parts[2:4] == [".github", "workflows"]
        and parts[4].endswith((".yml", ".yaml"))
    ):
        return _EdgeDraft(
            caller_path,
            job_id,
            uses,
            "remote",
            "remote",
            None,
            remote_ref,
            is_full_sha1(remote_ref),
            provenance,
        )
    return _EdgeDraft(caller_path, job_id, uses, "unknown", "invalid", None, None, None, provenance)


def _local_call_status(target: str, callable_by_path: Mapping[str, bool | None]) -> CallStatus:
    if target not in callable_by_path:
        return "missing"
    is_callable = callable_by_path[target]
    if is_callable is None:
        return "not_analyzed"
    return "resolved" if is_callable else "not_callable"


def _remote_ref_is_admitted(value: str) -> bool:
    try:
        require_text(value, "remote ref", maximum_bytes=MAX_REMOTE_REF_BYTES)
    except ValueError:
        return False
    return True


def _graph_evidence(edges: tuple[CallEdge, ...]) -> tuple[tuple[Fact, ...], tuple[Unknown, ...]]:
    facts: list[Fact] = []
    unknowns: list[Unknown] = []
    for edge in edges:
        subject_id = f"call:{edge.edge_id.removeprefix('edge:')}"
        if edge.kind == "local" and edge.status == "resolved":
            facts.append(
                Fact.create(
                    subject_id=subject_id,
                    category="graph",
                    field="call.target",
                    value=edge.target_path,
                    criticality="safety",
                    provenance=edge.provenance,
                )
            )
            continue
        reason = {
            "cycle": "local_call_cycle",
            "depth_exceeded": "local_call_depth_exceeded",
            "dynamic": "dynamic_call_target",
            "invalid": "invalid_call_coordinate",
            "missing": "local_call_target_missing",
            "not_analyzed": "local_call_target_not_analyzed",
            "not_callable": "local_call_target_not_callable",
            "remote": "remote_call_not_fetched",
            "unique_limit_exceeded": "unique_called_workflow_limit_exceeded",
        }[edge.status]
        unknowns.append(
            Unknown.create(
                subject_id=subject_id,
                category="graph",
                field="call.target",
                reason=reason,
                criticality="safety",
                provenance=edge.provenance,
                observed_syntax=edge.uses,
            )
        )
    return (
        tuple(sorted(facts, key=lambda item: utf16_sort_key(item.fact_id))),
        tuple(sorted(unknowns, key=lambda item: utf16_sort_key(item.unknown_id))),
    )


def _over_limit_callers(drafts: list[_EdgeDraft]) -> frozenset[str]:
    """Return callers whose known call tree already has too many unique workflows to start."""
    targets: dict[str, set[str]] = {}
    for draft in drafts:
        if draft.kind in {"local", "remote"}:
            targets.setdefault(draft.caller_path, set()).add(draft.target_path or draft.uses)
    exceeded: set[str] = set()
    for caller in targets:
        reached: set[str] = set()
        pending = [caller]
        while pending:
            new = targets.get(pending.pop(), set()) - reached
            reached |= new
            pending.extend(new)
        if len(reached) > _MAX_UNIQUE_CALLED_WORKFLOWS:
            exceeded.add(caller)
    return frozenset(exceeded)


def _cycle_pairs(edges: set[tuple[str, str]]) -> set[tuple[str, str]]:
    successors: dict[str, set[str]] = {}
    predecessors: dict[str, set[str]] = {}
    for source, destination in edges:
        successors.setdefault(source, set()).add(destination)
        successors.setdefault(destination, set())
        predecessors.setdefault(destination, set()).add(source)
        predecessors.setdefault(source, set())

    # Kosaraju's finish order avoids enumerating distinct paths through a DAG.
    visited: set[str] = set()
    finished: list[str] = []
    for root in successors:
        pending = [(root, False)]
        while pending:
            node, exiting = pending.pop()
            if exiting:
                finished.append(node)
            elif node not in visited:
                visited.add(node)
                pending.append((node, True))
                pending.extend((child, False) for child in successors[node] if child not in visited)

    components: dict[str, str] = {}
    for root in reversed(finished):
        if root in components:
            continue
        members = [root]
        while members:
            node = members.pop()
            if node not in components:
                components[node] = root
                members.extend(parent for parent in predecessors[node] if parent not in components)

    return {pair for pair in edges if components[pair[0]] == components[pair[1]]}


def _depth_exceeded_pairs(edges: set[tuple[str, str]]) -> set[tuple[str, str]]:
    predecessors: dict[str, set[str]] = {}
    successors: dict[str, set[str]] = {}
    for source, destination in edges:
        predecessors.setdefault(destination, set()).add(source)
        predecessors.setdefault(source, set())
        successors.setdefault(source, set()).add(destination)
        successors.setdefault(destination, set())

    prefix_memo: dict[str, int] = {}
    suffix_memo: dict[str, int] = {}

    def prefix(node: str) -> int:
        if node not in prefix_memo:
            prefix_memo[node] = 1 + max(
                (prefix(parent) for parent in predecessors[node]),
                default=0,
            )
        return prefix_memo[node]

    def suffix(node: str) -> int:
        if node not in suffix_memo:
            suffix_memo[node] = 1 + max(
                (suffix(child) for child in successors[node]),
                default=0,
            )
        return suffix_memo[node]

    return {
        (source, destination)
        for source, destination in edges
        if prefix(source) + suffix(destination) > _MAX_LOCAL_CALL_DEPTH
    }

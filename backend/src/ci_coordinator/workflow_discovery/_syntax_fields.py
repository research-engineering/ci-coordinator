"""Pure bounded projections for supported GitHub Actions YAML fields."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import chain
from typing import Final

from ci_coordinator.kernel import utf16_sort_key
from ci_coordinator.workflow_discovery._validation import is_within_text_bound
from ci_coordinator.workflow_discovery._yaml_nodes import (
    YamlMapping,
    YamlNode,
    YamlScalar,
    YamlSequence,
    contains_expression,
    scalar_text,
)
from ci_coordinator.workflow_discovery.summary import (
    ConcurrencySummary,
    DeclaredPermissions,
    MatrixDimension,
    PermissionEntry,
    StepSummary,
)

_SECRET_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_EXPRESSION_TOKEN = re.compile(rf"'[^']*'|{_SECRET_NAME.pattern}|\S")
_LITERAL_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
PROPOSAL_EVENT_ACTIONS: Final = (
    ("merge_group", ("checks_requested",)),
    ("pull_request", ("opened", "reopened", "synchronize", "ready_for_review")),
    ("push", ()),
)
_PROPOSAL_EVENT_ACTIONS = dict(PROPOSAL_EVENT_ACTIONS)
_DEFAULT_EVENT_ACTIONS: Final = {
    "merge_group": ("checks_requested",),
    "pull_request": ("opened", "reopened", "synchronize"),
    "push": (),
}
# Declared keys with their own predicate or a plain value, with the admitted keys of each
# nested mapping. Every other declared key becomes an explicit unknown.
type ProjectedKeys = Mapping[str, frozenset[str] | None]
_CONCURRENCY_KEYS: Final = frozenset({"cancel-in-progress", "group"})
WORKFLOW_PROJECTED_KEYS: Final[ProjectedKeys] = {
    "concurrency": _CONCURRENCY_KEYS,
    **dict.fromkeys(("env", "jobs", "name", "on", "permissions", "run-name")),
}
JOB_PROJECTED_KEYS: Final[ProjectedKeys] = {
    "concurrency": _CONCURRENCY_KEYS,
    "container": frozenset({"env", "image"}),
    "environment": frozenset({"name", "url"}),
    "steps": frozenset({"env", "id", "if", "name", "run", "uses", "with"}),
    "strategy": frozenset({"matrix"}),
    **dict.fromkeys(("env", "if", "name", "needs", "outputs", "permissions", "runs-on")),
    **dict.fromkeys(("secrets", "services", "timeout-minutes", "uses", "with")),
}


@dataclass(frozen=True, slots=True)
class StepProjection:
    steps: tuple[StepSummary, ...] | None
    reason: str | None = None
    dynamic_uses: bool = False
    failed_node: YamlNode | None = None


def static_name(node: YamlNode | None) -> str | None:
    """Return the exact declared name, which may be empty or have surrounding whitespace."""
    value = scalar_text(node)
    if value is None or contains_expression(value) or not is_within_text_bound(value):
        return None
    return value


def _is_static_text(value: str) -> bool:
    return bool(value) and not contains_expression(value) and is_within_text_bound(value)


def _is_key_text(value: str) -> bool:
    return bool(value) and value == value.strip() and len(value.encode("utf-8")) <= 128


def triggers(node: YamlNode | None) -> tuple[tuple[str, ...] | None, str | None]:
    values: list[str]
    if isinstance(node, YamlScalar) and type(node.value) is str:
        values = [node.value]
    elif isinstance(node, YamlSequence):
        values = [
            item.value
            for item in node.items
            if isinstance(item, YamlScalar) and type(item.value) is str
        ]
        if len(values) != len(node.items):
            return None, "unsupported_trigger_syntax"
    elif isinstance(node, YamlMapping):
        values = [key for key, _ in node.entries]
    else:
        return None, "trigger_missing" if node is None else "unsupported_trigger_syntax"
    if not values or not all(map(_is_static_text, values)):
        return None, "dynamic_or_empty_trigger"
    return tuple(sorted(set(values), key=utf16_sort_key)), None


def default_branch_ci_events(
    node: YamlNode | None,
    *,
    default_branch: str,
) -> tuple[str, ...] | None:
    """Return the CI events proven to cover the complete default-branch input domain."""

    trigger_names, reason = triggers(node)
    if reason is not None or trigger_names is None:
        return None
    if not isinstance(node, YamlMapping):
        return tuple(
            event
            for event in _PROPOSAL_EVENT_ACTIONS
            if event in trigger_names and _event_actions_cover(event, None)
        )
    covered: list[str] = []
    for event, _ in PROPOSAL_EVENT_ACTIONS:
        event_node = node.get(event)
        if event_node is not None and _event_covers_default_branch(
            event,
            event_node,
            default_branch=default_branch,
        ):
            covered.append(event)
    return tuple(covered)


def _event_covers_default_branch(
    event: str,
    node: YamlNode,
    *,
    default_branch: str,
) -> bool:
    if isinstance(node, YamlScalar) and node.value is None:
        return _event_actions_cover(event, None)
    if not isinstance(node, YamlMapping):
        return False
    allowed_keys: set[str] = set()
    if event in {"pull_request", "push"}:
        allowed_keys.add("branches")
    required_actions = _PROPOSAL_EVENT_ACTIONS[event]
    if required_actions:
        allowed_keys.add("types")
    if any(key not in allowed_keys for key, _ in node.entries):
        return False
    branches_node = node.get("branches")
    if branches_node is not None and (
        _LITERAL_BRANCH.fullmatch(default_branch) is None
        or _static_texts(branches_node) != (default_branch,)
    ):
        return False
    return _event_actions_cover(event, node.get("types"))


def _event_actions_cover(event: str, types_node: YamlNode | None) -> bool:
    event_types = _DEFAULT_EVENT_ACTIONS[event] if types_node is None else _static_texts(types_node)
    return event_types is not None and set(_PROPOSAL_EVENT_ACTIONS[event]).issubset(event_types)


def _static_texts(node: YamlNode) -> tuple[str, ...] | None:
    values: tuple[str, ...]
    if isinstance(node, YamlScalar) and type(node.value) is str:
        values = (node.value,)
    elif isinstance(node, YamlSequence):
        values = tuple(
            item.value
            for item in node.items
            if isinstance(item, YamlScalar) and type(item.value) is str
        )
        if len(values) != len(node.items):
            return None
    else:
        return None
    if not values or any(not value or contains_expression(value) for value in values):
        return None
    return values


def permissions(
    node: YamlNode | None,
) -> tuple[DeclaredPermissions | None, str | None]:
    if node is None:
        return DeclaredPermissions("absent"), None
    if isinstance(node, YamlScalar) and type(node.value) is str:
        if node.value in {"read-all", "write-all"}:
            return DeclaredPermissions("all", all_level=node.value), None
        return None, "unsupported_permissions_syntax"
    if not isinstance(node, YamlMapping):
        return None, "unsupported_permissions_syntax"
    entries: list[PermissionEntry] = []
    for name, value in node.entries:
        level = scalar_text(value)
        if level not in {"none", "read", "write"} or not _is_key_text(name):
            return None, "dynamic_or_unsupported_permission"
        entries.append(PermissionEntry(name, level))
    return (
        DeclaredPermissions(
            "entries",
            entries=tuple(sorted(entries, key=lambda item: utf16_sort_key(item.name))),
        ),
        None,
    )


def concurrency(
    node: YamlNode | None,
) -> tuple[ConcurrencySummary | None, str | None]:
    if node is None:
        return ConcurrencySummary(None, None), None
    if isinstance(node, YamlScalar) and type(node.value) is str:
        if contains_expression(node.value):
            return None, "dynamic_concurrency"
        if not _is_static_text(node.value):
            return None, "dynamic_or_unsupported_concurrency"
        return ConcurrencySummary(node.value, None), None
    if not isinstance(node, YamlMapping):
        return None, "unsupported_concurrency_syntax"
    group_node = node.get("group")
    group = scalar_text(group_node)
    cancel_node = node.get("cancel-in-progress")
    cancel = cancel_node.value if isinstance(cancel_node, YamlScalar) else None
    if (
        group is None
        or not _is_static_text(group)
        or (cancel_node is not None and type(cancel) is not bool)
    ):
        return None, "dynamic_or_unsupported_concurrency"
    return ConcurrencySummary(group, cancel if type(cancel) is bool else None), None


def text_set(
    node: YamlNode | None,
    *,
    absent: tuple[str, ...] = (),
) -> tuple[tuple[str, ...] | None, str | None]:
    if node is None:
        return absent, None
    values: tuple[str, ...]
    if isinstance(node, YamlScalar) and type(node.value) is str:
        values = (node.value,)
    elif isinstance(node, YamlSequence):
        raw = tuple(
            item.value
            for item in node.items
            if isinstance(item, YamlScalar) and type(item.value) is str
        )
        if len(raw) != len(node.items):
            return None, "unsupported_sequence_syntax"
        values = raw
    else:
        return None, "unsupported_sequence_syntax"
    if not all(map(_is_static_text, values)):
        return None, "dynamic_sequence_value"
    return tuple(sorted(set(values), key=utf16_sort_key)), None


def matrix(
    node: YamlNode | None,
) -> tuple[tuple[MatrixDimension, ...] | None, str | None]:
    if node is None:
        return (), None
    if not isinstance(node, YamlMapping) or not node.entries:
        return None, "unsupported_matrix_syntax"
    dimensions: list[MatrixDimension] = []
    for name, value in node.entries:
        if name in {"include", "exclude"} or not isinstance(value, YamlSequence):
            return None, "matrix_include_exclude_or_expression_not_projected"
        scalars = tuple(
            item.value
            for item in value.items
            if isinstance(item, YamlScalar)
            and type(item.value) in {type(None), bool, int, float, str}
        )
        if len(scalars) != len(value.items) or any(
            type(item) is str and (contains_expression(item) or not is_within_text_bound(item))
            for item in scalars
        ):
            return None, "dynamic_or_structured_matrix_value"
        if not _is_key_text(name) or not 1 <= len(scalars) <= 256:
            return None, "unsupported_matrix_dimension"
        dimensions.append(MatrixDimension(name, scalars))
    return tuple(sorted(dimensions, key=lambda item: utf16_sort_key(item.name))), None


def steps(node: YamlNode | None) -> StepProjection:
    if node is None:
        return StepProjection(())
    if not isinstance(node, YamlSequence):
        return StepProjection(None, "unsupported_steps_syntax", failed_node=node)
    result: list[StepSummary] = []
    dynamic_uses = False
    for index, item in enumerate(node.items):
        if not isinstance(item, YamlMapping):
            return StepProjection(None, "unsupported_step_syntax", failed_node=item)
        name_node = item.get("name")
        name = scalar_text(name_node)
        if name_node is not None and (name is None or not is_within_text_bound(name)):
            return StepProjection(None, "unsupported_step_name", failed_node=name_node)
        uses_node = item.get("uses")
        uses = scalar_text(uses_node)
        if uses_node is not None and (not uses or not is_within_text_bound(uses)):
            return StepProjection(None, "unsupported_step_uses", failed_node=uses_node)
        uses_dynamic = uses is not None and contains_expression(uses)
        dynamic_uses = dynamic_uses or uses_dynamic
        condition_node = item.get("if")
        condition = scalar_text(condition_node)
        if condition_node is not None and (
            condition is None or not is_within_text_bound(condition)
        ):
            return StepProjection(None, "unsupported_step_condition", failed_node=condition_node)
        result.append(
            StepSummary(
                index=index,
                name=name,
                uses=uses,
                uses_dynamic=uses_dynamic,
                has_run=item.get("run") is not None,
                condition=condition,
            )
        )
    return StepProjection(tuple(result), dynamic_uses=dynamic_uses)


def environment(node: YamlNode | None) -> tuple[str | None, str | None]:
    if node is None:
        return None, None
    value = scalar_text(node)
    if isinstance(node, YamlMapping):
        value = scalar_text(node.get("name"))
    if value is None or not _is_static_text(value):
        return None, "dynamic_or_unsupported_environment"
    return value, None


def container(node: YamlNode | None) -> tuple[str | None, str | None]:
    if node is None:
        return None, None
    value = scalar_text(node.get("image") if isinstance(node, YamlMapping) else node)
    if value is None or not _is_static_text(value):
        return None, "dynamic_or_unsupported_container"
    return value, None


def unprojected_keys(
    node: YamlMapping,
    projected: ProjectedKeys,
) -> tuple[tuple[str, YamlNode], ...]:
    """Return each declared key without a predicate as its dotted path and first location."""
    found: dict[str, YamlNode] = {}
    for key, value in node.entries:
        if key not in projected:
            found[key] = value
        elif (admitted := projected[key]) is not None:
            for item in value.items if isinstance(value, YamlSequence) else (value,):
                for nested_key, nested in item.entries if isinstance(item, YamlMapping) else ():
                    if nested_key not in admitted:
                        found.setdefault(f"{key}.{nested_key}", nested)
    return tuple(sorted(found.items(), key=lambda item: utf16_sort_key(item[0])))


def service_ids(node: YamlNode | None) -> tuple[tuple[str, ...] | None, str | None]:
    if node is None:
        return (), None
    if not isinstance(node, YamlMapping) or not all(
        _is_static_text(key) for key, _ in node.entries
    ):
        return None, "unsupported_services_syntax"
    return tuple(sorted((key for key, _ in node.entries), key=utf16_sort_key)), None


def secret_names(
    node: YamlNode,
    *,
    jobs: tuple[YamlNode, ...],
) -> tuple[tuple[str, ...] | None, str | None]:
    """Prove the names only if every use of the context by the node and its jobs is static."""
    names: set[str] = set()
    unresolved = any(
        isinstance(job, YamlMapping) and scalar_text(job.get("secrets")) == "inherit"
        for job in jobs
    )
    for expression in chain(_expressions(node), *map(_bare_conditions, jobs)):
        for name in (None,) if expression is None else _secret_references(expression):
            if name is None:
                unresolved = True
            else:
                names.add(name)
    if unresolved:
        return None, "dynamic_or_inherited_secret_names"
    return tuple(sorted(names, key=utf16_sort_key)), None


def _expressions(node: YamlNode) -> Iterator[str | None]:
    """Yield each delimited expression source below a node, or None where one is not closed."""
    if isinstance(node, YamlScalar):
        if type(node.value) is str:
            yield from _delimited_expressions(node.value)
    elif isinstance(node, YamlSequence):
        for item in node.items:
            yield from _expressions(item)
    elif isinstance(node, YamlMapping):
        for key, value in node.entries:
            yield from _delimited_expressions(key)
            yield from _expressions(value)


def _bare_conditions(job: YamlNode) -> Iterator[str]:
    """Yield the conditions of a job and its steps, which are expressions without delimiters."""
    steps = job.get("steps") if isinstance(job, YamlMapping) else None
    for owner in (job, *(steps.items if isinstance(steps, YamlSequence) else ())):
        condition = scalar_text(owner.get("if")) if isinstance(owner, YamlMapping) else None
        if condition is not None and not contains_expression(condition):
            yield condition


def _delimited_expressions(text: str) -> Iterator[str | None]:
    start = text.find("${{")
    while start >= 0:
        end = start + 3
        quoted = False
        while quoted or not text.startswith("}}", end):
            if end >= len(text):
                yield None
                return
            quoted ^= text[end] == "'"
            end += 1
        yield text[start + 3 : end]
        start = text.find("${{", end + 2)


def _secret_references(expression: str) -> Iterator[str | None]:
    """Yield the static name of each secrets-context use, or None for any other use."""
    tokens = ("", *_EXPRESSION_TOKEN.findall(expression), "", "", "")
    for index, token in enumerate(tokens):
        if token.lower() != "secrets" or tokens[index - 1] == ".":
            continue
        name = ""
        if tokens[index + 1] == ".":
            name = tokens[index + 2]
        elif tokens[index + 1] == "[" and tokens[index + 3] == "]":
            literal = tokens[index + 2]
            name = literal[1:-1] if literal.startswith("'") else ""
        yield name if _SECRET_NAME.fullmatch(name) else None

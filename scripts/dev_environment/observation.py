from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from scripts.dev_environment.compose import (
    ComposeError,
    ComposeProject,
    ProviderCommandFailed,
    ServiceStatus,
)
from scripts.dev_environment.diagnostics import FailedCommand, Reason
from scripts.dev_environment.identity import InstanceIdentity

_ENDPOINT_SERVICES = {"api": "backend", "ui": "frontend", "postgres": "postgres"}
_INTERRUPTIONS = frozenset(
    {
        Reason.PROVIDER_COMMAND_FAILED.value,
        Reason.PROVIDER_TIMEOUT.value,
        Reason.PROVIDER_UNAVAILABLE.value,
    }
)


@dataclass(frozen=True, slots=True)
class Observation:
    payload: dict[str, object]
    reason: Reason | None = None
    failed_command: FailedCommand | None = None


@dataclass(frozen=True, slots=True)
class _Collection:
    """One service list and its endpoints; a later provider failure must not discard them."""

    statuses: tuple[ServiceStatus, ...]
    endpoints: dict[str, str]
    reasons: list[dict[str, str]]


def unavailable_observation(identity: InstanceIdentity, error: ComposeError) -> Observation:
    reason = error.reason
    return Observation(
        {
            "projectName": identity.project_name,
            "rootDigest": identity.root_digest,
            "state": "missing" if reason == Reason.MISSING_STATE else "unavailable",
            "endpoints": {},
            "services": [],
            "observation": _metadata("unavailable", [{"reason": reason.value}]),
        },
        reason,
        error.failed_command,
    )


def observe(identity: InstanceIdentity, project: ComposeProject) -> Observation:
    changed = ComposeError("services changed", reason=Reason.STALE_OBSERVATION)
    newest: tuple[ServiceStatus, ...] | None = None
    collected: _Collection | None = None
    failure = changed
    with project.observation_budget():
        for _attempt in range(2):
            failure = changed
            try:
                newest = project.diagnostic_status()
                before = project.observation_signature(newest)
                current = _collect(project, newest)
                collected = _retain(collected, current)
                newest = project.diagnostic_status()
                if before == project.observation_signature(newest):
                    return Observation(
                        _payload(identity, current, "stable"),
                        Reason.PARTIAL_OBSERVATION if current.reasons else None,
                    )
            except ComposeError as error:
                if error.reason == Reason.FOREIGN_STATE:
                    raise
                failure = error
            if newest is not None and (collected is None or collected.statuses != newest):
                collected = _retain(collected, _collect(project, newest))
        cause = _failure_cause(project, failure)
    if collected is None:
        return unavailable_observation(identity, cause)
    # A replaced container fails the same command as a broken provider step.
    changed_container = isinstance(cause, ProviderCommandFailed)
    reason = Reason.STALE_OBSERVATION if changed_container else cause.reason
    collected.reasons.append({"reason": reason.value})
    return Observation(_payload(identity, collected, "changing"), reason)


def _collect(project: ComposeProject, statuses: tuple[ServiceStatus, ...]) -> _Collection:
    endpoints: dict[str, str] = {}
    reasons: list[dict[str, str]] = []
    running = {item.service for item in statuses if item.state == "running"}
    for endpoint, service in _ENDPOINT_SERVICES.items():
        if service not in running:
            reasons.append({"service": service, "reason": Reason.SERVICE_UNAVAILABLE.value})
            continue
        try:
            endpoints[endpoint] = project.endpoint(service)
        except ComposeError as error:
            if error.reason == Reason.FOREIGN_STATE:
                raise
            reasons.append({"service": service, "reason": error.reason.value})
    return _Collection(statuses, endpoints, reasons)


def _retain(earlier: _Collection | None, current: _Collection) -> _Collection:
    """Keep an endpoint of the same container when only its repeated query was interrupted."""
    if earlier is None:
        return current
    containers = {(item.service, item.container_id) for item in earlier.statuses}
    same = {
        item.service for item in current.statuses if (item.service, item.container_id) in containers
    }
    interrupted = {item["service"] for item in current.reasons if item["reason"] in _INTERRUPTIONS}
    retained = {
        endpoint: url
        for endpoint, url in earlier.endpoints.items()
        if _ENDPOINT_SERVICES[endpoint] in same & interrupted
    }
    services = {_ENDPOINT_SERVICES[endpoint] for endpoint in retained}
    return _Collection(
        current.statuses,
        current.endpoints | retained,
        [item for item in current.reasons if item["service"] not in services],
    )


def _failure_cause(project: ComposeProject, failure: ComposeError) -> ComposeError:
    """A stopped daemon fails the same commands as a changed or broken step."""
    if isinstance(failure, ProviderCommandFailed):
        try:
            project.assert_provider_responds()
        except ComposeError as error:
            return error
    return failure


def _payload(
    identity: InstanceIdentity, collected: _Collection, consistency: str
) -> dict[str, object]:
    return {
        "projectName": identity.project_name,
        "rootDigest": identity.root_digest,
        "state": "observed",
        "endpoints": collected.endpoints,
        "services": [_service(item) for item in collected.statuses],
        "observation": _metadata(consistency, collected.reasons),
    }


def _metadata(consistency: str, reasons: list[dict[str, str]]) -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "observedAt": datetime.now(UTC).isoformat(),
        "consistency": consistency,
        "completeness": "complete" if consistency == "stable" and not reasons else "partial",
        "reasons": reasons,
    }


def _service(status: ServiceStatus) -> dict[str, object]:
    return {
        "health": status.health,
        "service": status.service,
        "state": status.state,
        "exitCode": status.exit_code,
    }


def render_human(payload: dict[str, object]) -> str:
    lines = [
        f"{payload.get('projectName', 'Development environment')}: "
        f"{payload.get('state', 'observed')}"
    ]
    services = payload.get("services", [])
    if isinstance(services, list):
        lines.extend(
            f"  {item['service']}: {item['state']} {item.get('health', '')} "
            f"(exit {item.get('exitCode', '?')})"
            for item in services
            if isinstance(item, dict)
        )
    endpoints = payload.get("endpoints", {})
    if isinstance(endpoints, dict):
        lines.extend(f"  {name}: {url}" for name, url in sorted(endpoints.items()))
    metadata = payload.get("observation")
    if isinstance(metadata, dict):
        lines.append(f"Observation: {metadata['consistency']}, {metadata['completeness']}")
    debugger = payload.get("debugger")
    if isinstance(debugger, dict):
        lines.append(
            "Attach using this configuration; interrupt this command to restore ordinary mode:"
        )
        lines.append(json.dumps(debugger, sort_keys=True, indent=2))
    return "\n".join(lines) + "\n"

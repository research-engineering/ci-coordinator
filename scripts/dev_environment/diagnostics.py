from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

OutputFormat = Literal["human", "json"]


class Reason(StrEnum):
    INVALID_ARGUMENT = "invalid_argument"
    UNSUPPORTED_TOOL = "unsupported_tool"
    DEPENDENCIES_MISSING = "dependencies_missing"
    MISSING_STATE = "missing_state"
    INVALID_STATE = "invalid_state"
    FOREIGN_STATE = "foreign_state"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_TIMEOUT = "provider_timeout"
    PROVIDER_COMMAND_FAILED = "provider_command_failed"
    INVALID_PROVIDER_RESPONSE = "invalid_provider_response"
    PARTIAL_OBSERVATION = "partial_observation"
    STALE_OBSERVATION = "stale_observation"
    OPERATION_BUSY = "operation_busy"
    PREPARATION_IN_PROGRESS = "preparation_in_progress"
    ENVIRONMENT_STALE = "environment_stale"
    WATCH_BLOCKED = "watch_blocked"
    SERVICE_UNAVAILABLE = "service_unavailable"


class Remedy(StrEnum):
    """The remedy of a known cause that the usual remedy of its reason cannot repair."""

    PREPARE_FRONTEND = "prepare_frontend"
    REPLACE_BACKEND_ENVIRONMENT = "replace_backend_environment"
    WAIT_FOR_OPERATION = "wait_for_operation"
    CHOOSE_STATE_HOME = "choose_state_home"


_CAUSE_REMEDIES: dict[Remedy, str] = {
    Remedy.PREPARE_FRONTEND: (
        "Run mise run install:frontend to prepare locked frontend dependencies."
    ),
    Remedy.REPLACE_BACKEND_ENVIRONMENT: (
        "backend/.venv was not prepared by this repository and its Python does not match. "
        "Remove it, then run mise run install:backend."
    ),
    Remedy.WAIT_FOR_OPERATION: (
        "Another command is changing this instance. Wait for it to finish, then retry."
    ),
    Remedy.CHOOSE_STATE_HOME: (
        "Set CI_COORDINATOR_DEV_STATE_HOME to an absolute path outside every worktree, "
        "without '$' or control characters."
    ),
}
_REMEDIES: dict[Reason, tuple[str, str, bool]] = {
    Reason.INVALID_ARGUMENT: (
        "command_help",
        "Read the command's --help and correct its arguments.",
        False,
    ),
    Reason.UNSUPPORTED_TOOL: (
        "supported_tools",
        "Install the tool versions declared by this repository.",
        False,
    ),
    Reason.DEPENDENCIES_MISSING: (
        "prepare_backend",
        "Run mise run install:backend to prepare locked Python dependencies.",
        False,
    ),
    Reason.MISSING_STATE: (
        "prepare_instance",
        "Run mise run dev:prepare before using this instance.",
        False,
    ),
    Reason.INVALID_STATE: (
        "inspect_state",
        "Run mise run dev:doctor; preserve state while resolving its admission failure.",
        False,
    ),
    Reason.FOREIGN_STATE: (
        "inspect_ownership",
        "Resolve the foreign identity without deleting another instance's resources.",
        False,
    ),
    Reason.PROVIDER_UNAVAILABLE: (
        "start_docker",
        "Start the selected Docker daemon and check its context, then retry.",
        True,
    ),
    Reason.PROVIDER_TIMEOUT: (
        "inspect_provider",
        "Inspect Docker availability and retry the bounded operation.",
        True,
    ),
    Reason.PROVIDER_COMMAND_FAILED: (
        "inspect_command",
        "The command ran but did not succeed. Correct its cause, for example an invalid "
        "compose.yaml, a failed image build or an unhealthy service, then retry.",
        False,
    ),
    Reason.INVALID_PROVIDER_RESPONSE: (
        "inspect_provider_version",
        "Check the supported Docker/Compose version and instance configuration.",
        False,
    ),
    Reason.PARTIAL_OBSERVATION: (
        "inspect_services",
        "Inspect the reported services with dev:logs; use dev:up when ready to reconcile.",
        True,
    ),
    Reason.STALE_OBSERVATION: (
        "repeat_observation",
        "Repeat the observation after the lifecycle operation settles.",
        True,
    ),
    Reason.OPERATION_BUSY: (
        "stop_watch",
        "Wait for the owned operation or explicitly use dev:down --stop-watch.",
        True,
    ),
    Reason.PREPARATION_IN_PROGRESS: (
        "retry_preparation",
        "Retry after dependency preparation or the current environment user finishes.",
        True,
    ),
    Reason.ENVIRONMENT_STALE: (
        "refresh_backend",
        "Stop watch if needed, then run mise run install:backend explicitly.",
        False,
    ),
    Reason.WATCH_BLOCKED: (
        "inspect_watch",
        "Run dev:doctor and resolve the abandoned owned watch session before further mutations.",
        False,
    ),
    Reason.SERVICE_UNAVAILABLE: (
        "inspect_services",
        "Inspect dev:status and select an available owned service.",
        True,
    ),
}


@dataclass(frozen=True, slots=True)
class FailedCommand:
    """A command named by its owner; its arguments and output stay private."""

    name: str
    exit_status: int | None = None


@dataclass(frozen=True, slots=True)
class Diagnostic:
    reason: Reason
    operation: str
    phase: str = "admission"
    service: str | None = None
    failed_command: FailedCommand | None = None
    remedy: Remedy | None = None

    @classmethod
    def from_projection(
        cls, value: Mapping[str, object], operation: str, phase: str = "admission"
    ) -> Diagnostic:
        """Report another owner's projection as the failure of this operation."""
        failed = value.get("failedCommand")
        remedy = value.get("remedy")
        return cls(
            Reason(str(value["reason"])),
            operation,
            phase,
            failed_command=(
                FailedCommand(str(failed["name"]), failed["exitStatus"])
                if isinstance(failed, dict)
                else None
            ),
            remedy=next((known for known in Remedy if known == remedy), None),
        )

    def projection(self) -> dict[str, object]:
        remedy, _, retryable = _REMEDIES[self.reason]
        result: dict[str, object] = {
            "schemaVersion": 1,
            "reason": self.reason.value,
            "operation": self.operation,
            "phase": self.phase,
            "retryable": retryable,
            "remedy": remedy if self.remedy is None else self.remedy.value,
        }
        if self.service is not None:
            result["service"] = self.service
        if self.failed_command is not None:
            result["failedCommand"] = {
                "name": self.failed_command.name,
                "exitStatus": self.failed_command.exit_status,
            }
        return result

    def envelope(self) -> dict[str, object]:
        return {
            "code": "development_environment_unavailable",
            "diagnostic": self.projection(),
        }

    def human(self) -> str:
        failed = ""
        if self.failed_command is not None:
            status = self.failed_command.exit_status
            failed = f" ({self.failed_command.name}"
            failed += ")" if status is None else f", exit status {status})"
        remedy = _REMEDIES[self.reason][1] if self.remedy is None else _CAUSE_REMEDIES[self.remedy]
        return f"{self.operation}: {self.reason.value}{failed}\nNext: {remedy}\n"


def write_json(output: object, value: object) -> None:
    if not hasattr(output, "write"):
        raise TypeError("output must provide write")
    output.write(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")


def write_diagnostic(output: object, diagnostic: Diagnostic, output_format: OutputFormat) -> None:
    if output_format == "json":
        write_json(output, diagnostic.envelope())
    elif hasattr(output, "write"):
        output.write(diagnostic.human())
    else:
        raise TypeError("output must provide write")

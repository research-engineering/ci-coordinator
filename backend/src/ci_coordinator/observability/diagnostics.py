"""Private bounded diagnostics that never alter authoritative outcomes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, Literal

from ci_coordinator.observability.logging import StructuredEventLogger
from ci_coordinator.observability.readiness import (
    DATABASE_READINESS_REASONS,
    LEDGER_INTEGRITY_REASONS,
)

type RuntimeDiagnosticStage = Literal[
    "activity_cleanup",
    "active_config_epoch",
    "browser_oauth_callback",
    "candidate_context",
    "capacity_inputs",
    "capacity_projection",
    "ci_economics_collection",
    "ci_economics_expiry",
    "ci_economics_observation_cleanup",
    "ci_economics_tombstone_purge",
    "ci_observation_discovery",
    "ci_observation_gap_cleanup",
    "ci_history_collection",
    "ci_history_delivery",
    "ci_history_detail_cleanup",
    "http_request",
    "identity_provider_prepare",
    "metrics_exposition",
    "planning_override",
    "production_authorization",
    "production_preauthorization",
    "reconciliation_loop",
    "reconciliation_registration",
    "reconciliation_round",
    "reconciliation_startup",
    "readiness_database",
    "readiness_dependency",
    "resource_prepare",
    "runner_snapshot",
]

_STAGES: Final = frozenset(
    {
        "activity_cleanup",
        "active_config_epoch",
        "browser_oauth_callback",
        "candidate_context",
        "capacity_inputs",
        "capacity_projection",
        "ci_economics_collection",
        "ci_economics_expiry",
        "ci_economics_observation_cleanup",
        "ci_economics_tombstone_purge",
        "ci_observation_discovery",
        "ci_observation_gap_cleanup",
        "ci_history_collection",
        "ci_history_delivery",
        "ci_history_detail_cleanup",
        "http_request",
        "identity_provider_prepare",
        "metrics_exposition",
        "planning_override",
        "production_authorization",
        "production_preauthorization",
        "reconciliation_loop",
        "reconciliation_registration",
        "reconciliation_round",
        "reconciliation_startup",
        "readiness_database",
        "readiness_dependency",
        "resource_prepare",
        "runner_snapshot",
    }
)


def _exception_type(error: BaseException) -> str:
    """Name the class; a metaclass can run code here and must not reach the caller."""
    try:
        return type(error).__name__
    except Exception:
        return "unavailable"


class RuntimeDiagnosticObserver:
    """Project exception classes without messages, arguments, or tracebacks.

    A failure without an explicit correlation identity belongs to the request that
    ``current_correlation_id`` reports, and outside a request it receives a fresh identity.
    """

    def __init__(
        self,
        logger: StructuredEventLogger,
        *,
        current_correlation_id: Callable[[], str | None] | None = None,
    ) -> None:
        if type(logger) is not StructuredEventLogger:
            raise TypeError("runtime diagnostics require an exact structured logger")
        self._logger = logger
        self._current_correlation_id = current_correlation_id

    def unexpected_failure(
        self,
        stage: RuntimeDiagnosticStage,
        error: BaseException,
        *,
        correlation_id: str | None = None,
    ) -> None:
        admitted_stage = stage if stage in _STAGES else "diagnostic_contract"
        if correlation_id is None and self._current_correlation_id is not None:
            correlation_id = self._current_correlation_id()
        self._logger.emit(
            {
                "event": "unexpected_failure",
                "exceptionType": _exception_type(error),
                "reason": "unexpected_exception",
                "stage": admitted_stage,
            },
            correlation_id=correlation_id,
            severity="ERROR",
        )

    def database_readiness_changed(self, reason: str) -> None:
        """Report the closed reason code of a database readiness result that differs."""
        admitted_reason = reason if reason in DATABASE_READINESS_REASONS else "diagnostic_contract"
        self._logger.emit(
            {
                "event": "database_readiness_changed",
                "reason": admitted_reason,
                "stage": "readiness_database",
            },
            severity=(
                "ERROR"
                if admitted_reason in LEDGER_INTEGRITY_REASONS
                else "INFO"
                if admitted_reason in {"ready", "audit_verification_in_progress"}
                else "WARNING"
            ),
        )

"""Typed semantic outcomes from one exact-subject provider poll."""

from __future__ import annotations

from dataclasses import dataclass

from ci_coordinator.execution_orchestration import ProviderSignal
from ci_coordinator.reconciliation.findings import ReconciliationFinding, ReconciliationResult
from ci_coordinator.reconciliation.observation import ProviderJobOutcome, SignalObservation


@dataclass(frozen=True, slots=True)
class ProviderAttemptObservation:
    """Durable signal observations plus the in-memory job view they were read from."""

    observations: tuple[SignalObservation, ...]
    job_outcomes: tuple[ProviderJobOutcome, ...]

    def __post_init__(self) -> None:
        if type(self.observations) is not tuple or any(
            type(item) is not SignalObservation for item in self.observations
        ):
            raise TypeError("provider attempt observations must be exact")
        if type(self.job_outcomes) is not tuple or any(
            type(item) is not ProviderJobOutcome for item in self.job_outcomes
        ):
            raise TypeError("provider attempt job outcomes must be exact")


@dataclass(frozen=True, slots=True)
class ProviderSignalAmbiguity:
    subject_id: str
    signal: ProviderSignal

    def __post_init__(self) -> None:
        if (
            type(self.subject_id) is not str
            or len(self.subject_id) != 64
            or any(character not in "0123456789abcdef" for character in self.subject_id)
        ):
            raise ValueError("provider signal ambiguity requires a subject digest")
        if type(self.signal) is not ProviderSignal:
            raise TypeError("provider signal ambiguity requires an exact signal")


type ReconciliationPollOutcome = ProviderAttemptObservation | ProviderSignalAmbiguity


def provider_signal_ambiguity_failure(
    ambiguity: ProviderSignalAmbiguity,
) -> ReconciliationResult:
    if type(ambiguity) is not ProviderSignalAmbiguity:
        raise TypeError("provider signal ambiguity failure requires an exact outcome")
    return ReconciliationResult(
        subject_id=ambiguity.subject_id,
        state="failure",
        findings=(
            ReconciliationFinding(
                kind="ambiguous_provider_signal",
                signal_id=ambiguity.signal.signal_id,
                observation_ids=(),
                message="more than one provider job matched the expected derived signal",
            ),
        ),
    )

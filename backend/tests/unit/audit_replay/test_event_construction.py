from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

import ci_coordinator.audit_replay as audit_replay
from ci_coordinator.audit_replay import (
    AuditEventError,
    AuditEventInput,
    AuditEventRecord,
    build_audit_event,
    verify_audit_chain,
)
from ci_coordinator.audit_replay.chain import audit_chain_verification_to_mapping
from ci_coordinator.audit_replay.event import (
    audit_event_input_from_mapping,
    audit_event_to_mapping,
)
from ci_coordinator.audit_replay.json_resources import AUDIT_JSON_MAX_NODES
from ci_coordinator.audit_replay.replay import (
    AllAuditReplayFilter,
    audit_replay_report_to_mapping,
    replay_audit_evidence,
)
from ci_coordinator.kernel import canonical_json

from ._event_test_support import (
    MAX_SAFE_JSON_INTEGER,
    audit_replay_oracle,
    scalar_event_input,
)

_SCALAR_PAYLOADS: dict[str, tuple[str, dict[str, Any]]] = {
    "arrayOrder": ("array-order", {"values": [1, 2, 3]}),
    "finiteFraction": ("finite-fraction", {"value": 1e-7}),
    "lowSurrogateKey": ("low-surrogate-key", {"\udc00": 1}),
    "lowSurrogateValue": ("low-surrogate-value", {"value": "\udc00"}),
    "negativeFiniteFraction": ("negative-finite-fraction", {"value": -1e-7}),
    "negativeNonFinite": ("negative-non-finite", {"value": -math.inf}),
    "negativeSubnormal": ("negative-subnormal", {"value": -5e-324}),
    "negativeZero": ("negative-zero", {"value": -0.0}),
    "nestedProtoKey": ("nested-proto-key", {"nested": {"__proto__": "evidence"}}),
    "nonFinite": ("non-finite", {"value": math.inf}),
    "positiveSubnormal": ("positive-subnormal", {"value": 5e-324}),
    "protoKey": ("proto-key", {"__proto__": "evidence"}),
    "safeIntegerMaximum": ("safe-integer", {"value": MAX_SAFE_JSON_INTEGER}),
    "safeIntegerMinimum": ("safe-negative-integer", {"value": -MAX_SAFE_JSON_INTEGER}),
    "surrogateKey": ("surrogate-key", {"\ud800": 1}),
    "surrogateValue": ("surrogate-value", {"value": "\ud800"}),
    "unsafeInteger": ("unsafe-integer", {"value": MAX_SAFE_JSON_INTEGER + 1}),
    "unsafeMagnitude": ("unsafe-magnitude", {"value": 1e21}),
    "unsafeNegativeInteger": ("unsafe-negative-integer", {"value": -MAX_SAFE_JSON_INTEGER - 1}),
}
_TIMESTAMPS = {
    "invalidLeapDay": ("invalid-leap-day", "2026-02-29T00:00:00.000Z"),
    "maximumYear": ("maximum-year", "9999-12-31T23:59:59.999Z"),
    "minimumYear": ("minimum-year", "0001-01-01T00:00:00.000Z"),
    "missingMilliseconds": ("missing-milliseconds", "2026-07-09T00:00:00Z"),
    "negativeExtendedYear": ("negative-extended-year", "-000001-01-01T00:00:00.000Z"),
    "offsetUtc": ("offset-utc", "2026-07-09T00:00:00.000+00:00"),
    "positiveExtendedYear": ("positive-extended-year", "+010000-01-01T00:00:00.000Z"),
    "yearZero": ("year-zero", "0000-01-01T00:00:00.000Z"),
}


def _scalar_outcome(
    event_input: AuditEventInput, *, previous: AuditEventRecord | None = None
) -> dict[str, object]:
    try:
        record = build_audit_event(event_input, previous)
    except AuditEventError:
        return {"accepted": False}
    return {
        "accepted": True,
        "canonicalPayloadJson": canonical_json(record.payload).decode(),
        "event": audit_event_to_mapping(record),
    }


def _sequence_outcome(record: dict[str, object]) -> dict[str, object]:
    verification = verify_audit_chain([record])
    if not verification.valid:
        assert verification.reason == "sequence must be a positive safe integer"
    return {"accepted": verification.valid}


def test_package_facade_excludes_unadmitted_verifier_stages() -> None:
    assert {
        "normalize_and_verify_audit_chain",
        "verify_normalized_audit_chain",
    }.isdisjoint(audit_replay.__all__)


def test_build_audit_event_matches_requirement_owned_audit_replay_vector() -> None:
    oracle = audit_replay_oracle()["validChain"]
    first = build_audit_event(audit_event_input_from_mapping(oracle["events"][0]), None)
    second = build_audit_event(audit_event_input_from_mapping(oracle["events"][1]), first)

    assert audit_event_to_mapping(first) == oracle["events"][0]
    assert audit_event_to_mapping(second) == oracle["events"][1]
    assert (
        audit_chain_verification_to_mapping(verify_audit_chain([first, second]))
        == oracle["verification"]
    )


def test_scalar_domain_matches_every_requirement_owned_vector() -> None:
    oracle = audit_replay_oracle()["scalarDomain"]
    text = scalar_event_input({})
    first = build_audit_event(scalar_event_input({}), None)
    sequences = {
        "boolean": True,
        "fraction": 1.5,
        "integralFloatOne": 1.0,
        "negative": -1,
        "unsafeInteger": MAX_SAFE_JSON_INTEGER + 1,
        "zero": 0,
    }

    observed = {
        "payload": {
            name: _scalar_outcome(
                scalar_event_input(payload, idempotency_key=f"audit-scalar-{key}")
            )
            for name, (key, payload) in _SCALAR_PAYLOADS.items()
        },
        "timestamp": {
            name: _scalar_outcome(
                scalar_event_input({}, created_at=created_at, idempotency_key=f"audit-scalar-{key}")
            )
            for name, (key, created_at) in _TIMESTAMPS.items()
        },
        "auditText": {
            "lowSurrogateActor": _scalar_outcome(replace(text, actor="\udc00")),
            "surrogateActor": _scalar_outcome(replace(text, actor="\ud800")),
            "surrogateEventType": _scalar_outcome(replace(text, event_type="\ud800")),
            "surrogateIdempotencyKey": _scalar_outcome(replace(text, idempotency_key="\ud800")),
            "surrogateSubjectId": _scalar_outcome(replace(text, subject_id="\ud800")),
        },
        "sequence": {
            **{
                name: _sequence_outcome({**audit_event_to_mapping(first), "sequence": sequence})
                for name, sequence in sequences.items()
            },
            "successorAfterMaximum": _scalar_outcome(
                text, previous=replace(first, sequence=MAX_SAFE_JSON_INTEGER)
            ),
        },
    }

    assert observed == oracle


def test_tampered_records_match_every_requirement_owned_vector() -> None:
    oracle = audit_replay_oracle()
    first, second = oracle["validChain"]["events"]
    exhausted = {**first, "payload": [None] * AUDIT_JSON_MAX_NODES}
    tampered = {
        "corruptedPayload": [
            first,
            {**second, "payload": {"status": "corrupted", "sequence": 2}},
        ],
        "tamperedAuditEventId": [{**first, "auditEventId": f"audit_{'0' * 32}"}],
        "tamperedEventHash": [{**first, "eventHash": "0" * 64}],
        "resourceExhaustedRecord": [exhausted],
        "resourceAndInvalidMetadataRecord": [{**exhausted, "idempotencyKey": ""}],
    }

    for name, records in tampered.items():
        verification = audit_chain_verification_to_mapping(verify_audit_chain(records))
        assert verification == oracle[name]["verification"], name
        if "replay" in oracle[name]:
            report = replay_audit_evidence(records, AllAuditReplayFilter())
            assert audit_replay_report_to_mapping(report) == oracle[name]["replay"], name


def test_build_audit_event_stores_payload_snapshot() -> None:
    nested = {"fallback": False}
    payload: dict[str, Any] = {"planId": "plan-1", "nested": nested}
    record = build_audit_event(
        AuditEventInput(
            idempotency_key="dynamic-ci-plan:plan-1:canonical-copy",
            subject_type="dynamic-ci-plan",
            subject_id="plan-1",
            event_type="dynamic-ci-plan.verified",
            created_at="2026-06-06T00:00:00.000Z",
            actor="ci-coordinator",
            payload=payload,
        ),
        None,
    )

    nested["fallback"] = True

    assert record.payload == {"planId": "plan-1", "nested": {"fallback": False}}
    assert verify_audit_chain([record]).valid is True

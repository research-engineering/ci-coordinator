from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from ci_coordinator.capacity_qualification.cli import main
from ci_coordinator.kernel import FixedClock, sha256_hex

from ._support import (
    CAPACITY_KEY_ID,
    CAPACITY_PUBLIC_KEY_PEM,
    NOW,
    make_capacity_receipt,
    sign_capacity_receipt,
)

_RECEIPT = make_capacity_receipt()
_ENVELOPE = sign_capacity_receipt(_RECEIPT)
_EXPECTATION: dict[str, object] = {
    "budgetSetDigest": _RECEIPT.budget_set_digest,
    "identity": _RECEIPT.identity.to_mapping(),
    "schemaVersion": "ci-coordinator-capacity-expectation/v1",
}
_OTHER_KEY_PEM = (
    Ed25519PrivateKey.generate()
    .public_key()
    .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
)
_ELLIPTIC_KEY_PEM = (
    ec.generate_private_key(ec.SECP256R1())
    .public_key()
    .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
)
# The valid key with the algorithm identifier 1.2.3.4, which names no key algorithm.
_UNSUPPORTED_KEY_PEM = CAPACITY_PUBLIC_KEY_PEM.replace(b"K2Vw", b"KgME", 1)


@pytest.fixture
def arguments(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "receipt.json").write_bytes(_ENVELOPE)
    (tmp_path / "key.pem").write_bytes(CAPACITY_PUBLIC_KEY_PEM)
    (tmp_path / "expectation.json").write_text(json.dumps(_EXPECTATION, indent=2))
    return {
        "--receipt": str(tmp_path / "receipt.json"),
        "--public-key": str(tmp_path / "key.pem"),
        "--key-id": CAPACITY_KEY_ID,
        "--expectation": str(tmp_path / "expectation.json"),
    }


def _run(
    arguments: dict[str, str],
    capsysbinary: pytest.CaptureFixture[bytes],
    now: datetime = NOW,
) -> tuple[int, dict[str, object]]:
    exit_code = main([item for pair in arguments.items() for item in pair], clock=FixedClock(now))
    captured = capsysbinary.readouterr()
    assert captured.err == b""
    assert captured.out.count(b"\n") == 1
    return exit_code, json.loads(captured.out)


def test_command_reports_the_digest_and_samples_of_an_admitted_receipt(
    arguments: dict[str, str], capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    assert _run(arguments, capsysbinary) == (
        0,
        {
            "code": "capacity_receipt_admitted",
            "receiptDigest": sha256_hex(_ENVELOPE),
            "sampleCounts": {item.metric_id: item.sample_count for item in _RECEIPT.measurements},
            "status": "qualified",
        },
    )


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        ("missing", "capacity_evidence_missing"),
        ("tampered", "capacity_signature_invalid"),
        ("oversized", "capacity_evidence_invalid"),
        ("other-key", "capacity_signature_invalid"),
        ("other-key-id", "capacity_key_mismatch"),
        ("other-deployment", "capacity_evidence_foreign"),
        ("expired", "capacity_evidence_expired"),
    ],
)
def test_command_reports_the_fixed_code_of_a_rejected_receipt(
    arguments: dict[str, str],
    capsysbinary: pytest.CaptureFixture[bytes],
    damage: str,
    code: str,
) -> None:
    receipt = Path(arguments["--receipt"])
    now = NOW
    if damage == "missing":
        receipt.unlink()
    elif damage == "tampered":
        receipt.write_bytes(_ENVELOPE.replace(b'"observedValue":100', b'"observedValue":101', 1))
    elif damage == "oversized":
        receipt.write_bytes(_ENVELOPE + b" " * 262_144)
    elif damage == "other-key":
        Path(arguments["--public-key"]).write_bytes(_OTHER_KEY_PEM)
    elif damage == "other-key-id":
        arguments["--key-id"] = "another-owner"
    elif damage == "other-deployment":
        identity = {**_RECEIPT.identity.to_mapping(), "environmentId": "another-environment"}
        Path(arguments["--expectation"]).write_text(
            json.dumps({**_EXPECTATION, "identity": identity})
        )
    else:
        now += timedelta(days=1)

    assert _run(arguments, capsysbinary, now) == (
        2,
        {"code": code, "status": "not_qualified"},
    )


@pytest.mark.parametrize(
    "expectation",
    [
        "{}",
        "not JSON",
        json.dumps({**_EXPECTATION, "schemaVersion": "ci-coordinator-capacity-expectation/v2"}),
        json.dumps({**_EXPECTATION, "budgetSetDigest": "short"}),
        json.dumps({**_EXPECTATION, "unknown": 1}),
    ],
)
def test_command_rejects_an_invalid_expectation(
    arguments: dict[str, str], capsysbinary: pytest.CaptureFixture[bytes], expectation: str
) -> None:
    Path(arguments["--expectation"]).write_text(expectation)
    assert _run(arguments, capsysbinary) == (
        2,
        {"code": "capacity_expectation_invalid", "status": "rejected"},
    )


@pytest.mark.parametrize(
    "public_key",
    [
        b"",
        b"not a key",
        _ELLIPTIC_KEY_PEM,
        _UNSUPPORTED_KEY_PEM,
        CAPACITY_PUBLIC_KEY_PEM + b"\n" * 262_144,
    ],
    ids=["empty", "text", "other-algorithm", "unsupported-algorithm", "oversized"],
)
def test_command_rejects_an_unusable_public_key(
    arguments: dict[str, str], capsysbinary: pytest.CaptureFixture[bytes], public_key: bytes
) -> None:
    Path(arguments["--public-key"]).write_bytes(public_key)
    assert _run(arguments, capsysbinary) == (
        2,
        {"code": "public_key_invalid", "status": "rejected"},
    )


def test_command_rejects_unreadable_inputs_and_incomplete_arguments(
    arguments: dict[str, str], capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    unavailable = {**arguments, "--public-key": arguments["--public-key"] + ".missing"}
    assert _run(unavailable, capsysbinary) == (
        2,
        {"code": "input_unavailable", "status": "rejected"},
    )
    del arguments["--key-id"]
    assert _run(arguments, capsysbinary) == (
        2,
        {"code": "arguments_rejected", "status": "rejected"},
    )

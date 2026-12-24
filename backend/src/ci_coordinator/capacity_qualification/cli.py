"""Offline command that checks one signed capacity receipt against a pinned deployment."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from ci_coordinator.capacity_qualification.admission import (
    CapacityNotQualified,
    admit_capacity_receipt,
)
from ci_coordinator.capacity_qualification.codec import decode_capacity_expectation
from ci_coordinator.capacity_qualification.profile import CAPACITY_QUALIFICATION_PROFILE
from ci_coordinator.kernel import (
    Clock,
    SystemClock,
    admit_ed25519_public_key,
    canonical_json,
)

_MAXIMUM_INPUT_BYTES = CAPACITY_QUALIFICATION_PROFILE.limits.maximum_envelope_bytes


class _CommandRejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _RedactedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        del message
        raise _CommandRejected("arguments_rejected")


def main(argv: Sequence[str] | None = None, *, clock: Clock | None = None) -> int:
    parser = _RedactedArgumentParser(
        prog="ci-coordinator-capacity-qualification",
        description="Check one signed capacity receipt against its pinned deployment.",
    )
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--public-key", required=True, type=Path)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--expectation", required=True, type=Path)
    try:
        arguments = parser.parse_args(argv)
        try:
            expectation = decode_capacity_expectation(_read(arguments.expectation))
        except (TypeError, ValueError) as error:
            raise _CommandRejected("capacity_expectation_invalid") from error
        public_key_pem = _read(arguments.public_key)
        if admit_ed25519_public_key(public_key_pem) is None:
            raise _CommandRejected("public_key_invalid")
        result = admit_capacity_receipt(
            _read_receipt(arguments.receipt),
            public_key_pem=public_key_pem,
            expected_key_id=arguments.key_id,
            expectation=expectation,
            clock=SystemClock() if clock is None else clock,
        )
    except _CommandRejected as error:
        return _write({"code": error.code, "status": "rejected"}, exit_code=2)
    except OSError:
        return _write({"code": "input_unavailable", "status": "rejected"}, exit_code=2)
    except Exception:
        return _write({"code": "internal_error", "status": "rejected"}, exit_code=70)
    if isinstance(result, CapacityNotQualified):
        return _write({"code": result.code, "status": "not_qualified"}, exit_code=2)
    return _write(
        {
            "code": "capacity_receipt_admitted",
            "receiptDigest": result.receipt_digest,
            "sampleCounts": dict(result.sample_counts),
            "status": "qualified",
        },
        exit_code=0,
    )


def _read_receipt(path: Path) -> bytes | None:
    try:
        return _read(path)
    except FileNotFoundError:
        return None


def _read(path: Path) -> bytes:
    """Read one byte past the bound, so that the decoder rejects an oversized file itself."""
    with path.open("rb") as stream:
        return stream.read(_MAXIMUM_INPUT_BYTES + 1)


def _write(value: dict[str, object], *, exit_code: int) -> int:
    sys.stdout.buffer.write(canonical_json(value) + b"\n")
    return exit_code

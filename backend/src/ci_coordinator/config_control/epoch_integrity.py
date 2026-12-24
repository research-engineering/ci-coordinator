"""Re-admission proof for a durable config-epoch boundary."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import fields
from hashlib import sha256
from typing import Final

from ci_coordinator.config_control._admission import admit_policy_document
from ci_coordinator.config_control.contracts import ValidatedEpochDraft

# Admission is a pure function of the draft, so one process proves a draft once. Only
# fixed-size digests are retained: the bound limits memory for any policy size.
MAX_PROVED_EPOCH_DRAFTS: Final = 1_024
_proved_drafts: OrderedDict[bytes, None] = OrderedDict()


class EpochDraftIntegrityError(ValueError):
    """A caller-supplied draft is not exactly reproducible by policy admission."""


def assert_admitted_epoch_draft(value: object) -> ValidatedEpochDraft:
    """Return an exact draft only when bounded pure admission reproduces it byte-for-byte.

    Admission runs unless this process has already proved a draft equal in every field.
    """
    if type(value) is not ValidatedEpochDraft:
        raise EpochDraftIntegrityError("config epoch registration requires an exact admitted draft")
    fingerprint = _fingerprint(value)
    if fingerprint not in _proved_drafts:
        replayed = admit_policy_document(value.source_bytes, value.source_format)
        if type(replayed) is not ValidatedEpochDraft or replayed != value:
            raise EpochDraftIntegrityError("config epoch draft does not match policy admission")
    _retain_proof(fingerprint)
    return value


def record_admitted_epoch_draft(admitted: ValidatedEpochDraft) -> None:
    """Retain the proof carried by a draft that `admit_policy_document` just returned.

    Only an adapter that itself executed the admission may call this.
    """
    if type(admitted) is not ValidatedEpochDraft:
        raise EpochDraftIntegrityError("config epoch proof requires an exact admitted draft")
    _retain_proof(_fingerprint(admitted))


def _retain_proof(fingerprint: bytes) -> None:
    _proved_drafts[fingerprint] = None
    _proved_drafts.move_to_end(fingerprint)
    if len(_proved_drafts) > MAX_PROVED_EPOCH_DRAFTS:
        _proved_drafts.popitem(last=False)


def _fingerprint(draft: ValidatedEpochDraft) -> bytes:
    """Digest every field; several stored columns are not bound by the epoch identity."""
    digest = sha256()
    for field in fields(draft):
        value = getattr(draft, field.name)
        encoded = value if type(value) is bytes else repr(value).encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.digest()

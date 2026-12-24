"""Re-admission proof for a durable config-epoch boundary."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import fields
from hashlib import sha256
from typing import Final

from ci_coordinator.config_control._admission import admit_policy_document
from ci_coordinator.config_control._compiler import config_epoch_id
from ci_coordinator.config_control.contracts import RepositoryScope, ValidatedEpochDraft

# Admission is a pure function of the draft, so one process decides a draft once, whether
# it is admitted or rejected. Only fixed-size digests are retained: the bound limits
# memory for any policy size.
MAX_DECIDED_EPOCH_DRAFTS: Final = 1_024
_admission_by_draft: OrderedDict[bytes, bool] = OrderedDict()


class EpochDraftIntegrityError(ValueError):
    """A caller-supplied draft is not exactly reproducible by policy admission."""


def assert_admitted_epoch_draft(value: object) -> ValidatedEpochDraft:
    """Return an exact draft only when bounded pure admission reproduces it byte-for-byte.

    Admission runs unless this process has already decided a draft equal in every field.
    """
    if type(value) is not ValidatedEpochDraft:
        raise EpochDraftIntegrityError("config epoch registration requires an exact admitted draft")
    fingerprint = _fingerprint(value)
    admitted = _admission_by_draft.get(fingerprint)
    if admitted is None:
        replayed = admit_policy_document(value.source_bytes, value.source_format)
        admitted = type(replayed) is ValidatedEpochDraft and replayed == value
    _retain_decision(fingerprint, admitted)
    if not admitted:
        raise EpochDraftIntegrityError("config epoch draft does not match policy admission")
    return value


def assert_config_epoch_identity(
    epoch_id: str,
    *,
    scope: RepositoryScope,
    source_hash: str,
    document_hash: str,
    epoch_hash: str,
) -> None:
    """Reject retained epoch metadata whose identifier does not bind its scope and hashes."""
    if epoch_id != config_epoch_id(
        scope=scope,
        source_hash=source_hash,
        document_hash=document_hash,
        epoch_hash=epoch_hash,
    ):
        raise EpochDraftIntegrityError("config epoch identifier does not match its scope")


def record_admitted_epoch_draft(admitted: ValidatedEpochDraft) -> None:
    """Retain the proof carried by a draft that `admit_policy_document` just returned.

    Only an adapter that itself executed the admission may call this.
    """
    if type(admitted) is not ValidatedEpochDraft:
        raise EpochDraftIntegrityError("config epoch proof requires an exact admitted draft")
    _retain_decision(_fingerprint(admitted), True)


def _retain_decision(fingerprint: bytes, admitted: bool) -> None:
    _admission_by_draft[fingerprint] = admitted
    _admission_by_draft.move_to_end(fingerprint)
    if len(_admission_by_draft) > MAX_DECIDED_EPOCH_DRAFTS:
        _admission_by_draft.popitem(last=False)


def _fingerprint(draft: ValidatedEpochDraft) -> bytes:
    """Digest every field; several stored columns are not bound by the epoch identity."""
    digest = sha256()
    for field in fields(draft):
        value = getattr(draft, field.name)
        encoded = value if type(value) is bytes else repr(value).encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.digest()

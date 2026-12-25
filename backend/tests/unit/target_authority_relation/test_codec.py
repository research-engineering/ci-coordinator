from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace

import pytest

from ci_coordinator.kernel import canonical_json
from ci_coordinator.target_authority_relation import (
    AuthorityField,
    AuthorityFieldEntry,
    TargetAuthorityKey,
    TargetAuthorityRow,
    UnactivatedRelationClosure,
    close_target_authority_relation,
    decode_baseline,
    decode_expected_relation,
    decode_inventory,
    decode_projection_ledger,
    decode_raw_candidate_domain,
    decode_row,
    decode_transition_delta,
    decode_unactivated_closure,
    encode_baseline,
    encode_expected_relation,
    encode_inventory,
    encode_projection_ledger,
    encode_raw_candidate_domain,
    encode_row,
    encode_transition_delta,
    encode_unactivated_closure,
    row_field_names,
)

from .factories import relation_fixture


class RowSubclass(TargetAuthorityRow):
    pass


def _assert_round_trip[T](
    value: T,
    encoder: Callable[[T], bytes],
    decoder: Callable[[bytes], T],
) -> None:
    encoded = encoder(value)
    assert decoder(encoded) == value
    assert encoder(decoder(encoded)) == encoded


def test_every_public_artifact_codec_is_an_exact_round_trip() -> None:
    fixture = relation_fixture()
    closure = close_target_authority_relation(
        fixture.baseline,
        fixture.delta,
        fixture.registration,
        fixture.observation,
        fixture.raw_domain,
        fixture.projection_ledger,
    )
    assert isinstance(closure, UnactivatedRelationClosure)
    _assert_round_trip(fixture.baseline, encode_baseline, decode_baseline)
    _assert_round_trip(fixture.delta, encode_transition_delta, decode_transition_delta)
    _assert_round_trip(fixture.expected, encode_expected_relation, decode_expected_relation)
    _assert_round_trip(fixture.registration, encode_inventory, decode_inventory)
    _assert_round_trip(
        fixture.raw_domain,
        encode_raw_candidate_domain,
        decode_raw_candidate_domain,
    )
    _assert_round_trip(
        fixture.projection_ledger,
        encode_projection_ledger,
        decode_projection_ledger,
    )
    _assert_round_trip(closure, encode_unactivated_closure, decode_unactivated_closure)
    _assert_round_trip(fixture.expected.rows[0], encode_row, decode_row)


@pytest.mark.parametrize(
    ("mutate", "reason"),
    (
        (lambda body: b" " + body, "must already be canonical"),
        (lambda body: body + b"\n", "must already be canonical"),
        (
            lambda body: body.replace(b'"schemaVersion"', b'"unknown":null,"schemaVersion"', 1),
            "keys are not exact",
        ),
        (
            lambda body: body.replace(b'"schemaVersion"', b'"schemaKind":null,"schemaVersion"', 1),
            "keys are not exact",
        ),
        (
            lambda body: body.replace(
                b'"schemaVersion"', b'"schemaVersion":"bad","schemaVersion"', 1
            ),
            "not strict bounded JSON",
        ),
    ),
    ids=[
        "leading-space",
        "trailing-newline",
        "misplaced-unknown-key",
        "canonical-unknown-key",
        "duplicate-key",
    ],
)
def test_decoder_rejects_noncanonical_unknown_and_duplicate_input(
    mutate: Callable[[bytes], bytes],
    reason: str,
) -> None:
    body = encode_row(relation_fixture().expected.rows[0])

    with pytest.raises(ValueError, match=reason):
        decode_row(mutate(body))


@pytest.mark.parametrize(
    ("version", "omitted", "reason"),
    [
        ("v1", "classicBranchProtection", "document schema is not admitted"),
        ("v1", None, "document schema is not admitted"),
        ("v2", "classicBranchProtection", "do not match the family schema"),
    ],
    ids=["first-format", "relabelled", "first-fields"],
)
def test_first_row_format_is_not_read_as_the_current_one(
    version: str, omitted: str | None, reason: str
) -> None:
    row = TargetAuthorityRow(
        TargetAuthorityKey("provider_repository", "example-org/consumer"),
        "authority",
        "target-owner",
        "github:repositories/22",
        tuple(
            AuthorityFieldEntry(name, AuthorityField.present(name))
            for name in row_field_names("provider_repository")
        ),
    )
    mapping = json.loads(encode_row(row))
    earlier = {
        **mapping,
        "schemaVersion": f"ci-coordinator.target-authority-row/{version}",
        "fields": [entry for entry in mapping["fields"] if entry["name"] != omitted],
    }

    assert decode_row(encode_row(row)) == row
    with pytest.raises(ValueError, match=reason):
        decode_row(canonical_json(earlier))


def test_inventory_rejects_a_nested_row_of_the_first_schema_version() -> None:
    body = encode_inventory(relation_fixture().registration)
    earlier = body.replace(b"target-authority-row/v2", b"target-authority-row/v1", 1)

    assert earlier != body
    with pytest.raises(ValueError, match="row schema is not admitted"):
        decode_inventory(earlier)


def test_unactivated_closure_codec_rejects_authority_escalation() -> None:
    fixture = relation_fixture()
    closure = close_target_authority_relation(
        fixture.baseline,
        fixture.delta,
        fixture.registration,
        fixture.observation,
        fixture.raw_domain,
        fixture.projection_ledger,
    )
    assert isinstance(closure, UnactivatedRelationClosure)
    body = encode_unactivated_closure(closure)
    escalated = body.replace(b'"unactivated"', b'"activated"', 1)

    with pytest.raises(ValueError, match="activation"):
        decode_unactivated_closure(escalated)


def test_exact_type_boundary_rejects_dataclass_subclasses() -> None:
    fixture = relation_fixture()

    subclass = RowSubclass(
        fixture.expected.rows[0].key,
        fixture.expected.rows[0].disposition,
        fixture.expected.rows[0].semantic_owner,
        fixture.expected.rows[0].source_locator,
        fixture.expected.rows[0].fields,
    )

    with pytest.raises(TypeError, match="exact TargetAuthorityRow"):
        encode_row(subclass)


def test_digest_changes_when_full_row_bytes_change() -> None:
    value = relation_fixture().expected.rows[0]
    mutant = replace(value, semantic_owner="different-owner")

    assert encode_row(value) != encode_row(mutant)
    assert value.row_digest != mutant.row_digest


def test_decoder_rejects_noncanonical_member_order_and_number_spelling() -> None:
    value = replace(
        relation_fixture().expected.rows[0],
        fields=tuple(
            replace(entry, field=AuthorityField.present({"count": 1}))
            for entry in relation_fixture().expected.rows[0].fields
        ),
    )
    body = encode_row(value)
    assert decode_row(body) == value
    reordered = json.dumps(
        dict(reversed(json.loads(body).items())), ensure_ascii=False, separators=(",", ":")
    ).encode()

    for mutant in (reordered, body.replace(b'"count":1', b'"count":1.0', 1)):
        assert mutant != body
        with pytest.raises(ValueError, match="must already be canonical"):
            decode_row(mutant)

from __future__ import annotations

import pytest

from ci_coordinator.persistence.catalog_definitions import canonical_definition, definition_rows


@pytest.mark.parametrize(
    ("restored", "original"),
    (
        (
            "CHECK (kind::text = ANY (ARRAY['a'::character varying::text, "
            "'b''s, ]'::character varying::text]))",
            "CHECK (kind::text = ANY (ARRAY['a'::character varying, "
            "'b''s, ]'::character varying]::text[]))",
        ),
        (
            "CREATE INDEX i ON s.t USING btree (at) WHERE ((state)::text = "
            "ANY (ARRAY[('a'::character varying)::text, ('b'::character varying)::text]))",
            "CREATE INDEX i ON s.t USING btree (at) WHERE ((state)::text = "
            "ANY ((ARRAY['a'::character varying, 'b'::character varying])::text[]))",
        ),
    ),
)
def test_restored_text_arrays_have_the_original_spelling(restored: str, original: str) -> None:
    assert canonical_definition(restored) == original
    assert canonical_definition(original) == original
    assert definition_rows([("t", restored, True, None)]) == (("t", original, True, None),)


@pytest.mark.parametrize(
    "definition",
    (
        "CHECK (kind::text = ANY (ARRAY['a'::text, 'b'::text]))",
        "CHECK (kind::text = ANY (ARRAY['a'::character varying::text, 'b'::text]))",
        "CHECK (kind::text = ANY (ARRAY[other::character varying::text]))",
        "CHECK (kind::text = 'a'::character varying::text)",
    ),
)
def test_other_definitions_are_left_unchanged(definition: str) -> None:
    assert canonical_definition(definition) == definition

"""One spelling for catalog definitions that PostgreSQL prints in two equivalent ways."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any, Final

# A logical restore parses the text pg_dump printed for `varchar_column IN (...)`. PostgreSQL then
# casts each element to text instead of the whole array and prints that form from then on.
_TEXT: Final = r"'(?:[^']|'')*'::character varying"
_RESTORED_ARRAY: Final = re.compile(
    rf"ARRAY\[(?P<pretty>{_TEXT}::text(?:, {_TEXT}::text)*)\]"
    rf"|ARRAY\[(?P<plain>\({_TEXT}\)::text(?:, \({_TEXT}\)::text)*)\]"
)
_ELEMENT: Final = re.compile(_TEXT)


def canonical_definition(definition: str) -> str:
    """Return the spelling printed for the original DDL, leaving every other definition as is."""
    return _RESTORED_ARRAY.sub(_cast_whole_array, definition)


def definition_rows(rows: Iterable[Sequence[Any]]) -> tuple[tuple[Any, ...], ...]:
    """Detach catalog rows and give their definition text one spelling."""
    return tuple(
        tuple(canonical_definition(value) if type(value) is str else value for value in row)
        for row in rows
    )


def _cast_whole_array(match: re.Match[str]) -> str:
    array = f"ARRAY[{', '.join(_ELEMENT.findall(match[0]))}]"
    return f"{array}::text[]" if match["pretty"] is not None else f"({array})::text[]"

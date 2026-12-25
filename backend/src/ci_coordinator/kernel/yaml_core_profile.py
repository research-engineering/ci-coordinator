"""YAML 1.2 core schema and separation whitespace for readers of provider workflow files.

The library reads YAML 1.2 documents with additional YAML 1.1 scalar types and rejects
tabs that YAML admits between tokens. Workflow files are read by a core-schema parser at
the provider, so every reader of the same file must select the same scalar types.
"""

from __future__ import annotations

import re
from typing import Any, Final

from ruamel.yaml import YAML
from ruamel.yaml.resolver import VersionedResolver
from ruamel.yaml.scanner import Scanner

_TAG_PREFIX: Final = "tag:yaml.org,2002:"
_DIGITS: Final = "0123456789"
_LINE_BREAKS: Final = "\r\n\x85\u2028\u2029"
_TABBED_BLOCK_HEADER: Final = re.compile(r"(?:[-+]?[1-9]?|[1-9][-+])(?=\t)")
# YAML 1.2.2, section 10.3.2, as (tag, pattern, first characters). The merge key is not part
# of the core schema; it keeps its own tag so that each reader decides about it explicitly.
_CORE_SCALARS: Final = (
    ("null", re.compile(r"(?:null|Null|NULL|~|)\Z"), ("n", "N", "~", "")),
    ("bool", re.compile(r"(?:true|True|TRUE|false|False|FALSE)\Z"), "tTfF"),
    ("int", re.compile(r"(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)\Z"), "-+" + _DIGITS),
    (
        "float",
        re.compile(
            r"(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
            r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))\Z"
        ),
        "-+." + _DIGITS,
    ),
    ("merge", re.compile(r"<<\Z"), "<"),
)


def use_yaml_core_profile(yaml: YAML) -> None:
    """Select the shared profile before the instance reads its first document."""
    yaml.Resolver = _CoreSchemaResolver
    yaml.Scanner = _TabSeparationScanner


class _CoreSchemaResolver(VersionedResolver):
    def __init__(self, version: Any = None, loader: Any = None, loadumper: Any = None) -> None:
        super().__init__(version, loader, loadumper)
        # Rules that exist for a version replace the library rules of that version.
        for tag, pattern, first_characters in _CORE_SCALARS:
            self.add_version_implicit_resolver((1, 2), _TAG_PREFIX + tag, pattern, first_characters)


class _TabSeparationScanner(Scanner):
    def scan_to_next_token(self) -> Any:
        # Where a block key may start, a tab could only be indentation, which YAML forbids.
        if not self.flow_level and not self.allow_simple_key:
            self._skip_whitespace()
        return super().scan_to_next_token()

    def scan_plain_spaces(self, indent: Any, start_mark: Any) -> Any:
        whitespace = self._skip_whitespace()
        if self.reader.peek() not in _LINE_BREAKS:
            return [whitespace] if whitespace else []
        first = self.scan_line_break()
        self.allow_simple_key = True
        breaks: list[str] = []
        while not self._at_document_marker():
            while self.reader.peek() == " ":
                self.reader.forward()
            if self.reader.column >= indent:
                self._skip_whitespace()
            if self.reader.peek() not in _LINE_BREAKS:
                folded = [first] if first != "\n" else [] if breaks else [" "]
                return folded + breaks
            breaks.append(self.scan_line_break())
        return []

    def scan_block_scalar_indicators(self, start_mark: Any) -> Any:
        # The library admits only a space or a line break after the indicators.
        header = _TABBED_BLOCK_HEADER.match(self.reader.prefix(3))
        if header is None:
            return super().scan_block_scalar_indicators(start_mark)
        self.reader.forward(header.end())
        chomping, increment = header.group().strip(_DIGITS), header.group().strip("-+")
        return (chomping == "+") if chomping else None, int(increment) if increment else None

    def scan_block_scalar_ignored_line(self, start_mark: Any) -> Any:
        self._skip_whitespace()
        return super().scan_block_scalar_ignored_line(start_mark)

    def _skip_whitespace(self) -> str:
        length = 0
        while self.reader.peek(length) in " \t":
            length += 1
        whitespace: str = self.reader.prefix(length)
        self.reader.forward(length)
        return whitespace

    def _at_document_marker(self) -> bool:
        return self.reader.prefix(3) in {"---", "..."} and self.reader.peek(3) in (
            "\0 \t" + _LINE_BREAKS
        )

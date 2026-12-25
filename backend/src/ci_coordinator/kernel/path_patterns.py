from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Final, Literal, TypeGuard

# Bounds one synchronous pass to about a second even for the costliest admitted patterns.
MAX_PATH_MATCH_STEPS: Final = 4_000_000
_SEARCHED_CHARACTERS_PER_STEP: Final = 64
_COMPARED_CHARACTERS_PER_STEP: Final = 256
_MAX_PATH_PATTERN_CHARACTERS = 512
_MAX_REPOSITORY_PATH_CHARACTERS = 4_096
type _TokenKind = Literal["literal", "single", "segment", "recursive", "recursive_directories"]


@dataclass(frozen=True, slots=True)
class _PatternToken:
    kind: _TokenKind
    alternatives: tuple[str, ...] = ()


def is_unicode_scalar_string(value: object) -> TypeGuard[str]:
    return type(value) is str and not any(0xD800 <= ord(character) <= 0xDFFF for character in value)


def is_safe_relative_path(value: object) -> TypeGuard[str]:
    if not is_unicode_scalar_string(value):
        return False
    if not value or "\x00" in value:
        return False
    return not (value.startswith(("/", "./")) or "\\" in value or ".." in value.split("/"))


def validate_path_pattern(pattern: object) -> str | None:
    if type(pattern) is not str:
        return "unsafe relative path pattern"
    if len(pattern) > _MAX_PATH_PATTERN_CHARACTERS:
        return "path pattern exceeds admitted size"
    if not is_safe_relative_path(pattern):
        return "unsafe relative path pattern"
    if not pattern.strip():
        return "empty path pattern"
    if any(character in pattern for character in "[]!()+@"):
        return "unsupported glob operator"

    index = 0
    while index < len(pattern):
        character = pattern[index]
        if character == "}":
            return "unmatched closing brace"
        if character != "{":
            index += 1
            continue
        end = pattern.find("}", index + 1)
        if end == -1:
            return "unclosed brace expansion"
        alternatives = pattern[index + 1 : end].split(",")
        if len(alternatives) < 2 or any(
            not alternative or any(token in alternative for token in "*?{}")
            for alternative in alternatives
        ):
            return "unsupported brace expansion"
        index = end + 1
    return None


def matches_path_pattern(pattern: str, path: str) -> bool:
    return (
        validate_path_pattern(pattern) is None
        and _is_matchable_path(path)
        and _tokens_reach_end(_tokenize(pattern), path)
    )


class PathMatchLimitExceeded(Exception):
    """The requested matching needs more work than one pass may spend."""


class PathPatternMatcher:
    """Match many patterns against many paths within one deterministic work limit.

    Each distinct pattern is parsed once and each distinct path is checked once. Work
    is counted in steps instead of time, so equal input has the same outcome everywhere.
    """

    __slots__ = ("_path_admission", "_remaining_steps", "_tokens")

    def __init__(self, max_steps: int = MAX_PATH_MATCH_STEPS) -> None:
        self._remaining_steps = max_steps
        self._tokens: dict[str, tuple[_PatternToken, ...] | None] = {}
        self._path_admission: dict[str, bool] = {}

    def matches(self, pattern: str, paths: Collection[str]) -> Iterator[str]:
        """Yield matching paths in their order, or raise PathMatchLimitExceeded."""

        if pattern not in self._tokens:
            self._tokens[pattern] = (
                _tokenize(pattern) if validate_path_pattern(pattern) is None else None
            )
        tokens = self._tokens[pattern]
        if tokens is None:
            return
        candidates = paths
        if tokens[0].kind == "literal":
            prefixes = tokens[0].alternatives
            self._spend_on_end_tests(prefixes, candidates)
            candidates = [path for path in candidates if path.startswith(prefixes)]
        if tokens[-1].kind == "literal":
            suffixes = tokens[-1].alternatives
            self._spend_on_end_tests(suffixes, candidates)
            candidates = [path for path in candidates if path.endswith(suffixes)]
        for token in tokens[1:-1]:
            if token.kind == "literal":
                self._spend_on_searches(token.alternatives, candidates)
                candidates = _containing_any(token.alternatives, candidates)
        positions = sum(max(1, len(token.alternatives)) for token in tokens)
        for path in candidates:
            self._spend(positions * (len(path) + 1))
            if self._is_admitted(path) and _tokens_reach_end(tokens, path):
                yield path

    def _is_admitted(self, path: str) -> bool:
        if path not in self._path_admission:
            self._path_admission[path] = _is_matchable_path(path)
        return self._path_admission[path]

    def _spend_on_end_tests(self, texts: tuple[str, ...], paths: Collection[str]) -> None:
        for text in texts:
            self._spend(len(paths) + len(paths) * len(text) // _COMPARED_CHARACTERS_PER_STEP)

    def _spend_on_searches(self, texts: tuple[str, ...], paths: Collection[str]) -> None:
        characters = sum(map(len, paths))
        for text in texts:
            self._spend(len(paths) + characters // _SEARCHED_CHARACTERS_PER_STEP)
            # Substring search tests the last character of the literal first, and may
            # compare the whole literal again wherever that character occurs.
            last_character = text[-1]
            occurrences = sum(path.count(last_character) for path in paths)
            self._spend(occurrences * len(text) // _COMPARED_CHARACTERS_PER_STEP)

    def _spend(self, steps: int) -> None:
        self._remaining_steps -= steps
        if self._remaining_steps < 0:
            raise PathMatchLimitExceeded("path matching exceeds the admitted work limit")


def _containing_any(alternatives: tuple[str, ...], paths: Collection[str]) -> list[str]:
    if len(alternatives) == 1:
        text = alternatives[0]
        return [path for path in paths if text in path]
    return [path for path in paths if any(text in path for text in alternatives)]


def _is_matchable_path(path: object) -> TypeGuard[str]:
    return (
        type(path) is str
        and len(path) <= _MAX_REPOSITORY_PATH_CHARACTERS
        and is_safe_relative_path(path)
    )


def _tokens_reach_end(tokens: tuple[_PatternToken, ...], path: str) -> bool:
    reachable = frozenset({0})
    for token in tokens:
        reachable = _advance(token, path, reachable)
        if not reachable:
            return False
    return len(path) in reachable


def _tokenize(pattern: str) -> tuple[_PatternToken, ...]:
    tokens: list[_PatternToken] = []
    index = 0
    while index < len(pattern):
        character = pattern[index]
        if character == "*" and index + 1 < len(pattern) and pattern[index + 1] == "*":
            if index + 2 < len(pattern) and pattern[index + 2] == "/":
                tokens.append(_PatternToken("recursive_directories"))
                index += 3
                continue
            tokens.append(_PatternToken("recursive"))
            index += 2
            continue
        if character == "*":
            tokens.append(_PatternToken("segment"))
            index += 1
            continue
        if character == "?":
            tokens.append(_PatternToken("single"))
            index += 1
            continue
        if character == "{":
            end = pattern.find("}", index + 1)
            if end == -1:
                raise ValueError("path pattern contains an unclosed brace expansion")
            tokens.append(
                _PatternToken(
                    "literal",
                    tuple(pattern[index + 1 : end].split(",")),
                )
            )
            index = end + 1
            continue
        end = index + 1
        while end < len(pattern) and pattern[end] not in "*?{":
            end += 1
        tokens.append(_PatternToken("literal", (pattern[index:end],)))
        index = end
    return tuple(tokens)


def _advance(
    token: _PatternToken,
    path: str,
    reachable: frozenset[int],
) -> frozenset[int]:
    if token.kind == "literal":
        return frozenset(
            start + len(alternative)
            for start in reachable
            for alternative in token.alternatives
            if path.startswith(alternative, start)
        )
    if token.kind == "single":
        return frozenset(
            start + 1 for start in reachable if start < len(path) and path[start] != "/"
        )
    if token.kind == "recursive":
        return frozenset(range(min(reachable), len(path) + 1))
    if token.kind == "recursive_directories":
        minimum = min(reachable)
        return reachable | frozenset(
            index + 1 for index in range(minimum, len(path)) if path[index] == "/"
        )

    advanced: set[int] = set()
    active = False
    for index in range(len(path) + 1):
        if index in reachable:
            active = True
        if active:
            advanced.add(index)
        if index < len(path) and path[index] == "/":
            active = False
    return frozenset(advanced)

"""Independently owned copies of one GitHub identity grammar must not drift apart."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from ci_coordinator.consumer_contract_lab import model as consumer_model
from ci_coordinator.execution_orchestration import adapter_bundle, provider_signal, target_registry
from ci_coordinator.identity_admission import actions_oidc
from ci_coordinator.repo_context import workflow_syntax
from ci_coordinator.runtime_settings import contracts as runtime_contracts

_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
_REPOSITORY = r"[A-Za-z0-9_.-]{1,100}"
_WORKFLOW_PATH = r"\.github/workflows/[^/\\]+\.ya?ml"
# These published versions also admit a backslash and keep their domain; their decoders reject it.
_WIDER_PUBLISHED_WORKFLOW_PATH = r"\.github/workflows/[^/]+\.ya?ml"
_WIDER_PUBLISHED_SCHEMAS = (
    "target-artifacts-source.schema.v1.json",
    "target-execution-registry.schema.v1.json",
)
_SCHEMA_DIRECTORY = Path(__file__).resolve().parents[3] / "docs/specs/ci-coordinator-runtime"


@pytest.mark.parametrize(
    ("expected", "copies"),
    [
        (
            _OWNER,
            (
                actions_oidc._GITHUB_OWNER,
                consumer_model._OWNER,
                runtime_contracts._GITHUB_OWNER,
                target_registry._GITHUB_OWNER,
                workflow_syntax._GITHUB_OWNER,
            ),
        ),
        (
            _REPOSITORY,
            (
                actions_oidc._GITHUB_REPOSITORY,
                consumer_model._REPOSITORY,
                runtime_contracts._GITHUB_REPOSITORY,
                target_registry._GITHUB_REPOSITORY,
                workflow_syntax._GITHUB_REPOSITORY,
            ),
        ),
        (
            _WORKFLOW_PATH,
            (
                actions_oidc._WORKFLOW_PATH,
                adapter_bundle._WORKFLOW_PATH,
                consumer_model._WORKFLOW_PATH,
                provider_signal._WORKFLOW_PATH,
                runtime_contracts._WORKFLOW_FILE_PATH,
                target_registry._WORKFLOW_PATH,
            ),
        ),
    ],
    ids=["owner", "repository", "workflow-path"],
)
def test_package_local_grammars_are_identical(
    expected: str, copies: tuple[re.Pattern[str], ...]
) -> None:
    assert {(copy.pattern, copy.flags) for copy in copies} == {(expected, re.UNICODE)}


def test_workflow_path_schemas_use_the_decoder_grammar_or_their_published_one() -> None:
    schemas = {
        path.name: tuple(
            pattern
            for pattern in _patterns(json.loads(path.read_bytes()))
            if ".github/workflows/" in pattern
        )
        for path in _SCHEMA_DIRECTORY.glob("*.schema.v*.json")
    }

    assert all(schemas[name] for name in _WIDER_PUBLISHED_SCHEMAS)
    for name, patterns in schemas.items():
        grammar = (
            _WIDER_PUBLISHED_WORKFLOW_PATH if name in _WIDER_PUBLISHED_SCHEMAS else _WORKFLOW_PATH
        )
        for pattern in patterns:
            assert grammar in pattern, name


def _patterns(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "pattern" and isinstance(item, str):
                yield item
            else:
                yield from _patterns(item)
    elif isinstance(value, list):
        for item in value:
            yield from _patterns(item)

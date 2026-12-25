from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ci_coordinator.config_control._resources import (
    CONTRACT_IDENTITIES,
    ContractResource,
    contract_bytes,
    contract_document,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
CANONICAL_ROOT = REPOSITORY_ROOT / "docs/specs/ci-coordinator-core"


@pytest.mark.parametrize("resource", tuple(ContractResource))
def test_packaged_contract_is_byte_exact_canonical_projection(
    resource: ContractResource,
) -> None:
    canonical = (CANONICAL_ROOT / resource.value).read_bytes()
    packaged = contract_bytes(resource)

    assert packaged == canonical
    assert sha256(packaged).digest() == sha256(canonical).digest()


@pytest.mark.parametrize("resource", tuple(ContractResource))
def test_contract_loader_verifies_machine_identity(resource: ContractResource) -> None:
    document = contract_document(resource)
    identity = CONTRACT_IDENTITIES[resource]

    assert document[identity.field] == identity.expected


def test_contract_loader_does_not_share_mutable_documents() -> None:
    first = contract_document(ContractResource.DOCUMENT_PROFILE)
    first["profileId"] = "mutated"

    second = contract_document(ContractResource.DOCUMENT_PROFILE)
    assert second["profileId"] == "ci-config-document/v1"


def test_every_schema_default_is_valid_against_its_effective_subschema() -> None:
    schema = contract_document(ContractResource.DOCUMENT_SCHEMA)
    validator = Draft202012Validator(schema)
    annotated = [candidate for candidate in _schema_objects(schema) if "default" in candidate]

    assert len(annotated) == 22
    assert all(
        validator.evolve(schema=candidate).is_valid(candidate["default"]) for candidate in annotated
    )


def test_profile_states_the_exact_node_maximum_of_the_schema() -> None:
    schema = contract_document(ContractResource.DOCUMENT_SCHEMA)
    profile = contract_document(ContractResource.DOCUMENT_PROFILE)
    limits = profile["collectionLimits"]
    algebra = profile["documentAlgebra"]
    assert isinstance(limits, dict)
    assert isinstance(algebra, dict)

    maximum = _maximum_nodes(schema, schema)

    assert limits["derivedMaximumNormalizedNodes"] == maximum
    assert limits["nodeLimitSlack"] == algebra["maxNodes"] - maximum


def _maximum_nodes(schema: dict[str, object], node: object) -> int:
    """Count every value once, as the kernel does, in the largest document of the schema."""
    assert isinstance(node, dict)
    if "$ref" in node:
        target: object = schema
        for part in str(node["$ref"]).removeprefix("#/").split("/"):
            assert isinstance(target, dict)
            target = target[part]
        return _maximum_nodes(schema, target)
    for composition in ("oneOf", "allOf"):
        if composition in node:
            return max(_maximum_nodes(schema, item) for item in node[composition])
    if "properties" in node:
        assert node["additionalProperties"] is False
        return 1 + sum(_maximum_nodes(schema, item) for item in node["properties"].values())
    if "items" in node:
        return 1 + int(node["maxItems"]) * _maximum_nodes(schema, node["items"])
    assert node.get("type") not in {"object", "array"}
    return 1


def _schema_objects(value: object) -> list[dict[str, object]]:
    if isinstance(value, dict):
        descendants = [value]
        for child in value.values():
            descendants.extend(_schema_objects(child))
        return descendants
    if isinstance(value, list):
        descendants = []
        for child in value:
            descendants.extend(_schema_objects(child))
        return descendants
    return []

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from typing import Literal

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

from ci_coordinator.persistence.compatibility_contracts import (
    CapabilityDeclaration,
    CompatibilityContractError,
    RevisionDeclaration,
    build_declaration,
)
from ci_coordinator.persistence.compatibility_profile import (
    CompatibilityProfile,
    load_bundled_profile,
)
from ci_coordinator.persistence.errors import DatabaseCompatibilityError
from ci_coordinator.persistence.migration_protocol import (
    ForwardDeclarationOutcome,
    apply_forward_declaration,
    validate_pre_retention_downgrade,
)

from .conftest import alembic_config

pytestmark = pytest.mark.persistence


def test_forward_append_exact_replay_and_pre_retention_selection_are_atomic(
    postgres_database_url: str,
) -> None:
    profile = load_bundled_profile()
    engine = create_engine(postgres_database_url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                current = _current_declaration(connection, profile)
                successor = _successor(profile, current)
                declaration_count = _declaration_count(connection)
                assert (
                    apply_forward_declaration(
                        connection,
                        profile,
                        previous_revision_id=current.revision_id,
                        proposed=successor,
                        attest_resulting_capabilities=_attest_resulting_capabilities,
                    )
                    is ForwardDeclarationOutcome.APPENDED
                )
                assert _declaration_count(connection) == declaration_count + 1
                assert (
                    apply_forward_declaration(
                        connection,
                        profile,
                        previous_revision_id=current.revision_id,
                        proposed=successor,
                        attest_resulting_capabilities=_attest_resulting_capabilities,
                    )
                    is ForwardDeclarationOutcome.REPLAY_VALIDATED
                )
                with pytest.raises(CompatibilityContractError, match="differs"):
                    apply_forward_declaration(
                        connection,
                        profile,
                        previous_revision_id=current.revision_id,
                        proposed=replace(successor, declaration_hash="0" * 64),
                        attest_resulting_capabilities=_attest_resulting_capabilities,
                    )
                connection.execute(
                    text("UPDATE public.alembic_version SET version_num = :revision_id"),
                    {"revision_id": successor.revision_id},
                )
                validate_pre_retention_downgrade(connection, profile, target=current)
                assert _declaration_count(connection) == declaration_count + 1
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_protocol_rejects_a_stale_forward_predecessor_and_non_ancestor_target(
    postgres_database_url: str,
) -> None:
    profile = load_bundled_profile()
    engine = create_engine(postgres_database_url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                current = _current_declaration(connection, profile)
                successor = _successor(profile, current)
                declaration_count = _declaration_count(connection)
                with pytest.raises(
                    DatabaseCompatibilityError,
                    match="does not match the declared migration predecessor",
                ):
                    apply_forward_declaration(
                        connection,
                        profile,
                        previous_revision_id="20990101_0001",
                        proposed=successor,
                        attest_resulting_capabilities=_attest_resulting_capabilities,
                    )
                assert _declaration_count(connection) == declaration_count
                with pytest.raises(CompatibilityContractError, match="strict ancestor"):
                    validate_pre_retention_downgrade(connection, profile, target=current)
                assert _declaration_count(connection) == declaration_count
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_failed_resulting_capability_attestation_appends_zero_rows(
    unmigrated_database_url: str,
) -> None:
    # A later released revision changes its schema inside this attestation. The first revision
    # does not, so only the outcome of the protocol itself can decide this test.
    command.upgrade(alembic_config(unmigrated_database_url), "20260716_0001")
    profile = load_bundled_profile()
    engine = create_engine(unmigrated_database_url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                current = _current_declaration(connection, profile)
                successor = _successor(profile, current)
                declaration_count = _declaration_count(connection)
                with pytest.raises(RuntimeError, match="resulting capability attestation failed"):
                    apply_forward_declaration(
                        connection,
                        profile,
                        previous_revision_id=current.revision_id,
                        proposed=successor,
                        attest_resulting_capabilities=_reject_resulting_capabilities,
                    )
                assert _declaration_count(connection) == declaration_count
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


@pytest.fixture
def protocol(postgres_database_url: str) -> Iterator[_Migration]:
    engine = create_engine(postgres_database_url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                yield _Migration(connection, load_bundled_profile())
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


@dataclass(frozen=True)
class _Migration:
    """One uncommitted migration transaction on the released head."""

    connection: Connection
    profile: CompatibilityProfile

    def declared(self, revision_id: str | None = None) -> RevisionDeclaration:
        return _current_declaration(self.connection, self.profile, revision_id)

    def move_head(self, revision_id: str) -> None:
        self.connection.execute(
            text("UPDATE public.alembic_version SET version_num = :revision_id"),
            {"revision_id": revision_id},
        )

    def successor(
        self,
        previous: RevisionDeclaration,
        revision_id: str,
        capabilities: tuple[CapabilityDeclaration, ...],
        kind: Literal["expand", "contract"],
    ) -> RevisionDeclaration:
        return build_declaration(
            self.profile,
            generation=previous.generation + 1,
            revision_id=revision_id,
            parent_revision_id=previous.revision_id,
            transition_kind=kind,
            capabilities=capabilities,
        )

    def apply(
        self,
        previous_revision_id: str,
        proposed: RevisionDeclaration,
        attest: Callable[[RevisionDeclaration], None] = lambda _declaration: None,
    ) -> ForwardDeclarationOutcome:
        outcome = apply_forward_declaration(
            self.connection,
            self.profile,
            previous_revision_id=previous_revision_id,
            proposed=proposed,
            attest_resulting_capabilities=attest,
        )
        self.move_head(proposed.revision_id)
        return outcome

    def corrupt_hash(self, declaration: RevisionDeclaration) -> None:
        """Change retained history as only a superuser with suspended triggers can."""
        self.connection.execute(text("SET LOCAL session_replication_role = replica"))
        self.connection.execute(
            text(
                "UPDATE ci_coordinator.database_compatibility_declarations "
                "SET declaration_hash = repeat('0', 64) WHERE revision_id = :revision_id"
            ),
            {"revision_id": declaration.revision_id},
        )
        self.connection.execute(text("SET LOCAL session_replication_role = origin"))

    def assert_declares(self, count: int) -> None:
        assert _declaration_count(self.connection) == count


def test_a_retired_capability_returns_only_with_its_original_descriptor(
    protocol: _Migration,
) -> None:
    current = protocol.declared()
    *retained, retired = current.capabilities
    contracted = protocol.successor(current, "20991231_0001", tuple(retained), "contract")
    protocol.apply(current.revision_id, contracted)
    count = _declaration_count(protocol.connection)

    rewritten = protocol.successor(
        contracted,
        "20991231_0002",
        (*retained, CapabilityDeclaration(retired.capability_id, "0" * 64)),
        "expand",
    )
    with pytest.raises(CompatibilityContractError, match="retired capability identifier") as error:
        protocol.apply(contracted.revision_id, rewritten)
    assert error.value.code == "database_capability_descriptor_rewritten"
    protocol.assert_declares(count)

    restored = protocol.successor(contracted, "20991231_0002", current.capabilities, "expand")
    assert protocol.apply(contracted.revision_id, restored) is ForwardDeclarationOutcome.APPENDED
    protocol.assert_declares(count + 1)


def test_new_declaration_cannot_fork_or_skip_retained_history(protocol: _Migration) -> None:
    current = protocol.declared()
    count = _declaration_count(protocol.connection)
    assert current.parent_revision_id is not None
    ancestor = protocol.declared(current.parent_revision_id)
    addition = CapabilityDeclaration("migration-protocol-test/v1", "1" * 64)

    protocol.move_head(ancestor.revision_id)
    fork = protocol.successor(
        ancestor, "20991231_0001", (*ancestor.capabilities, addition), "expand"
    )
    with pytest.raises(DatabaseCompatibilityError, match="cannot fork retained"):
        protocol.apply(ancestor.revision_id, fork)

    protocol.move_head("20991231_0000")
    bootstrap = build_declaration(
        protocol.profile,
        generation=1,
        revision_id="20991231_0001",
        parent_revision_id=None,
        transition_kind="bootstrap",
        capabilities=(addition,),
    )
    with pytest.raises(DatabaseCompatibilityError, match="undeclared migration predecessor"):
        protocol.apply("20991231_0000", bootstrap)

    protocol.move_head(current.revision_id)
    skipped = build_declaration(
        protocol.profile,
        generation=current.generation + 2,
        revision_id="20991231_0001",
        parent_revision_id=current.revision_id,
        transition_kind="expand",
        capabilities=(*current.capabilities, addition),
    )
    with pytest.raises(CompatibilityContractError, match="increment by one"):
        protocol.apply(current.revision_id, skipped)
    protocol.assert_declares(count)


def test_replay_requires_the_declared_parent_and_a_passing_attestation(
    protocol: _Migration,
) -> None:
    current = protocol.declared()
    count = _declaration_count(protocol.connection)
    assert current.parent_revision_id is not None
    parent = protocol.declared(current.parent_revision_id)
    assert parent.parent_revision_id is not None

    protocol.move_head(parent.parent_revision_id)
    with pytest.raises(CompatibilityContractError, match="increment by one"):
        protocol.apply(parent.parent_revision_id, current)

    protocol.move_head(parent.revision_id)
    with pytest.raises(RuntimeError, match="resulting capability attestation failed"):
        protocol.apply(parent.revision_id, current, _reject_resulting_capabilities)
    replayed = protocol.apply(parent.revision_id, current)
    assert replayed is ForwardDeclarationOutcome.REPLAY_VALIDATED
    protocol.assert_declares(count)


def test_forward_append_rejects_a_corrupted_predecessor(protocol: _Migration) -> None:
    current = protocol.declared()
    successor = _successor(protocol.profile, current)
    protocol.corrupt_hash(current)
    with pytest.raises(DatabaseCompatibilityError, match="declaration chain is invalid"):
        protocol.apply(current.revision_id, successor)


def test_downgrade_requires_an_exact_declared_target(protocol: _Migration) -> None:
    current = protocol.declared()
    count = _declaration_count(protocol.connection)
    assert current.parent_revision_id is not None
    target = protocol.declared(current.parent_revision_id)
    connection, profile = protocol.connection, protocol.profile

    undeclared = protocol.successor(
        target,
        "20991231_0001",
        (*target.capabilities, CapabilityDeclaration("migration-protocol-test/v1", "1" * 64)),
        "expand",
    )
    with pytest.raises(DatabaseCompatibilityError, match="downgrade target has no compatibility"):
        validate_pre_retention_downgrade(connection, profile, target=undeclared)
    with pytest.raises(CompatibilityContractError, match="differs from the proposed replay"):
        validate_pre_retention_downgrade(
            connection, profile, target=replace(target, declaration_hash="0" * 64)
        )
    validate_pre_retention_downgrade(connection, profile, target=target)

    protocol.move_head(undeclared.revision_id)
    with pytest.raises(DatabaseCompatibilityError, match="current Alembic revision has no"):
        validate_pre_retention_downgrade(connection, profile, target=target)
    protocol.move_head(current.revision_id)
    protocol.assert_declares(count)


@pytest.mark.parametrize("corrupted", ["current", "target"])
def test_downgrade_rejects_corrupted_retained_history(protocol: _Migration, corrupted: str) -> None:
    current = protocol.declared()
    parent = protocol.declared(current.parent_revision_id)
    target = protocol.declared(parent.parent_revision_id)
    validate_pre_retention_downgrade(protocol.connection, protocol.profile, target=target)
    protocol.corrupt_hash(current if corrupted == "current" else target)
    if corrupted == "target":
        target = replace(target, declaration_hash="0" * 64)
    with pytest.raises(DatabaseCompatibilityError, match="declaration chain is invalid"):
        validate_pre_retention_downgrade(protocol.connection, protocol.profile, target=target)


def _current_declaration(
    connection: Connection,
    profile: CompatibilityProfile,
    revision_id: str | None = None,
) -> RevisionDeclaration:
    if revision_id is None:
        revision_id = connection.scalar(text("SELECT version_num FROM public.alembic_version"))
    assert type(revision_id) is str
    declaration = (
        connection.execute(
            text(
                "SELECT generation, parent_revision_id, transition_kind, declaration_hash "
                "FROM ci_coordinator.database_compatibility_declarations "
                "WHERE revision_id = :revision_id"
            ),
            {"revision_id": revision_id},
        )
        .mappings()
        .one()
    )
    capability_rows = connection.execute(
        text(
            "SELECT capability_id, descriptor_hash "
            "FROM ci_coordinator.database_compatibility_capabilities "
            "WHERE revision_id = :revision_id ORDER BY capability_id"
        ),
        {"revision_id": revision_id},
    ).mappings()
    current = build_declaration(
        profile,
        generation=declaration["generation"],
        revision_id=revision_id,
        parent_revision_id=declaration["parent_revision_id"],
        transition_kind=declaration["transition_kind"],
        capabilities=tuple(
            CapabilityDeclaration(row["capability_id"], row["descriptor_hash"])
            for row in capability_rows
        ),
    )
    assert current.declaration_hash == declaration["declaration_hash"]
    return current


def _successor(
    profile: CompatibilityProfile,
    current: RevisionDeclaration,
) -> RevisionDeclaration:
    return build_declaration(
        profile,
        generation=current.generation + 1,
        revision_id="20991231_9999",
        parent_revision_id=current.revision_id,
        transition_kind="expand",
        capabilities=(
            *current.capabilities,
            CapabilityDeclaration("migration-protocol-test/v1", "1" * 64),
        ),
    )


def _declaration_count(connection: Connection) -> int:
    count = connection.scalar(
        text("SELECT count(*) FROM ci_coordinator.database_compatibility_declarations")
    )
    assert type(count) is int
    return count


def _attest_resulting_capabilities(_declaration: RevisionDeclaration) -> None:
    return None


def _reject_resulting_capabilities(_declaration: RevisionDeclaration) -> None:
    raise RuntimeError("resulting capability attestation failed")

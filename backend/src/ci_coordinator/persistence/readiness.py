from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import func, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ci_coordinator.audit_replay import (
    AuditEventRecord,
    verify_audit_chain_extension,
)
from ci_coordinator.persistence.audit_repository import (
    load_audit_records_after as load_audit_records_after,
)
from ci_coordinator.persistence.compatibility_admission import admit_schema_dependent_operation
from ci_coordinator.persistence.compatibility_contracts import (
    CapabilityDeclaration,
    capabilities_cover,
)
from ci_coordinator.persistence.compatibility_fence import (
    CompatibilityFenceMode,
    acquire_compatibility_fence,
)
from ci_coordinator.persistence.compatibility_profile import load_bundled_profile
from ci_coordinator.persistence.connection import configure_read_committed, verify_read_committed
from ci_coordinator.persistence.errors import (
    DatabaseCapabilityUnavailable,
    DatabaseCompatibilityError,
    PersistenceError,
    PersistenceInvariantViolation,
)
from ci_coordinator.persistence.schema import audit_events, audit_ledger_head
from ci_coordinator.persistence.schema_capabilities import audit_ledger_requirements

MAXIMUM_DATABASE_READINESS_WAITERS = 16
READINESS_AUDIT_BATCH_SIZE = 4_096
# One page is decoded without yielding and is lost if it outlasts its wave, so it stays short.
ENFORCING_READINESS_AUDIT_BATCH_SIZE = 64
READINESS_CATCH_UP_SECONDS = 1.0


@dataclass(frozen=True)
class DatabaseReadiness:
    """Ledger verification state plus the declaration check of the complete runtime."""

    ready: bool
    reason: str
    verified_revision: int | None = None
    runtime_capabilities_declared: bool = True

    @property
    def runtime_reason(self) -> str:
        """Reason for the complete runtime, which needs more than a verified ledger."""
        if self.ready and not self.runtime_capabilities_declared:
            return "database_capability_unavailable"
        return self.reason


@dataclass(frozen=True)
class _LedgerHead:
    revision: int
    event_hash: str | None


class DatabaseReadinessProbe:
    """Verify one immutable ledger prefix and only its later extensions."""

    def __init__(
        self,
        engine: AsyncEngine,
        alembic_config_path: Path,
        *,
        timeout_ms: int = 5_000,
        audit_batch_size: int = READINESS_AUDIT_BATCH_SIZE,
        managed: bool = False,
        runtime_requirements: tuple[CapabilityDeclaration, ...] = (),
        observe_reason: Callable[[str], None] | None = None,
    ) -> None:
        if type(timeout_ms) is not int or timeout_ms < 1:
            raise ValueError("readiness timeout must be positive milliseconds")
        if (
            type(audit_batch_size) is not int
            or not 1 <= audit_batch_size <= READINESS_AUDIT_BATCH_SIZE
        ):
            raise ValueError("readiness audit batch size must be an integer in 1..4096")
        self._engine = engine
        self._alembic_config_path = alembic_config_path
        self._timeout_ms = timeout_ms
        self._audit_batch_size: Final[int] = audit_batch_size
        self._runtime_requirements: Final = runtime_requirements
        self._observe_reason: Final = observe_reason
        self._inflight: asyncio.Task[tuple[DatabaseReadiness, AuditEventRecord | None]] | None = (
            None
        )
        self._active_waiters = 0
        self._verified = False
        self._last_record: AuditEventRecord | None = None
        self._integrity_failure: DatabaseReadiness | None = None
        self._managed: Final[bool] = managed
        self._active = not managed
        self._stopped = False
        self._connection_finalizer: asyncio.Task[None] | None = None
        self._close_failed = False

    @property
    def audit_batch_size(self) -> int:
        return self._audit_batch_size

    def activate(self) -> None:
        if self._stopped:
            raise RuntimeError("database readiness cannot be restarted")
        self._active = True

    def stop(self) -> None:
        if self._stopped:
            return
        self._active = False
        self._stopped = True
        if self._inflight is not None and not self._inflight.done():
            self._inflight.cancel()

    async def drain(self) -> None:
        self.stop()
        task = self._inflight
        cancellation: asyncio.CancelledError | None = None
        if task is not None:
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError as error:
                    cancellation = cancellation or error
            if not task.cancelled():
                task.exception()
        if self._close_failed:
            if cancellation is None:
                raise RuntimeError("database readiness cleanup failed") from None
            cancellation.add_note("database readiness cleanup also failed")
        if cancellation is not None:
            raise cancellation

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[AsyncConnection]:
        connection = await self._engine.connect()
        primary_error: BaseException | None = None
        try:
            yield connection
        except BaseException as error:
            primary_error = error
            raise
        finally:
            finalizer = asyncio.create_task(connection.close())
            self._connection_finalizer = finalizer
            cancellation: asyncio.CancelledError | None = None
            while not finalizer.done():
                try:
                    await asyncio.wait({finalizer})
                except asyncio.CancelledError as error:
                    cancellation = cancellation or error
            if finalizer.cancelled() or finalizer.exception() is not None:
                self._close_failed = True
                if primary_error is not None:
                    primary_error.add_note("database readiness connection cleanup also failed")
                elif cancellation is not None:
                    cancellation.add_note("database readiness connection cleanup also failed")
                else:
                    raise SQLAlchemyError("readiness connection cleanup failed") from None
            if cancellation is not None:
                if primary_error is None:
                    raise cancellation
                primary_error.add_note("additional cancellation during database readiness cleanup")

    async def check(self) -> DatabaseReadiness:
        if not self._active:
            return DatabaseReadiness(False, "readiness_stopped")
        if self._close_failed:
            return DatabaseReadiness(False, "store_unavailable_or_invalid")
        if self._active_waiters >= MAXIMUM_DATABASE_READINESS_WAITERS:
            return DatabaseReadiness(False, "readiness_overloaded")
        self._active_waiters += 1
        try:
            task = self._inflight
            if task is None or task.done():
                task = self._start_wave()
            try:
                async with asyncio.timeout(self._timeout_ms / 1_000):
                    result, _last_record = await asyncio.shield(task)
                    if not self._active:
                        return DatabaseReadiness(False, "readiness_stopped")
                    return result
            except TimeoutError:
                return DatabaseReadiness(False, "readiness_timeout")
        finally:
            self._active_waiters -= 1

    def _start_wave(self) -> asyncio.Task[tuple[DatabaseReadiness, AuditEventRecord | None]]:
        deadline = asyncio.get_running_loop().time() + self._timeout_ms / 1_000
        self._inflight = asyncio.create_task(self._run_wave(deadline))
        return self._inflight

    async def _run_wave(self, deadline: float) -> tuple[DatabaseReadiness, AuditEventRecord | None]:
        outcome = await self._check_and_update(deadline)
        result, _last_record = outcome
        # The wave owns this signal: a failure found without a waiter has no other reporter.
        if self._observe_reason is not None and result.reason != "readiness_stopped":
            self._observe_reason(result.runtime_reason)
        return outcome

    async def _check_and_update(
        self,
        deadline: float,
    ) -> tuple[DatabaseReadiness, AuditEventRecord | None]:
        prefix_verified, previous_record = self._verified, self._last_record
        timeout = asyncio.timeout_at(deadline)
        try:
            async with timeout:
                result, last_record = await _check_database_readiness(
                    self._connect,
                    self._alembic_config_path,
                    prefix_verified=prefix_verified,
                    previous_record=previous_record,
                    audit_batch_size=self._audit_batch_size,
                    deadline=deadline,
                    runtime_requirements=self._runtime_requirements,
                )
        except TimeoutError:
            return DatabaseReadiness(False, "readiness_timeout"), None
        if (
            not self._active
            or asyncio.current_task() is not self._inflight
            or self._verified != prefix_verified
            or self._last_record is not previous_record
        ):
            return DatabaseReadiness(False, "readiness_stopped"), None
        if timeout.expired() or asyncio.get_running_loop().time() >= deadline:
            return DatabaseReadiness(False, "readiness_timeout"), None
        if result.ready or result.reason == "audit_verification_in_progress":
            self._verified = True
            self._last_record = last_record
            if result.ready:
                self._integrity_failure = None
            elif self._managed and self._integrity_failure is None:
                # stop() and drain() own a managed probe, so its catch-up needs no further demand.
                # While a failure is retained, each demand pays for one wave: a pass over a ledger
                # that is still damaged fails again, so autonomous passes would never settle.
                self._start_wave()
            if self._integrity_failure is not None:
                # A new pass is not ordinary catch-up until it verifies the ledger that failed.
                return self._integrity_failure, last_record
            result = replace(
                result, verified_revision=0 if last_record is None else last_record.sequence
            )
        elif result.reason in {"audit_chain_invalid", "audit_head_invalid"}:
            # Every other failure says nothing about the verified rows: the next wave admits the
            # database again and compares this checkpoint with its head before using it.
            self._verified = False
            self._last_record = None
            self._integrity_failure = result
        return result, last_record


def bundled_alembic_config_path() -> Path:
    return Path(__file__).resolve().parents[3] / "alembic.ini"


def migration_heads(alembic_config_path: Path) -> tuple[str, ...]:
    config = Config(str(alembic_config_path))
    return tuple(sorted(ScriptDirectory.from_config(config).get_heads()))


async def check_database_readiness(
    engine: AsyncEngine,
    alembic_config_path: Path,
    *,
    timeout_ms: int = 5_000,
) -> DatabaseReadiness:
    return await DatabaseReadinessProbe(
        engine,
        alembic_config_path,
        timeout_ms=timeout_ms,
    ).check()


async def _check_database_readiness(
    connect: Callable[[], AbstractAsyncContextManager[AsyncConnection]],
    alembic_config_path: Path,
    *,
    prefix_verified: bool,
    previous_record: AuditEventRecord | None,
    audit_batch_size: int,
    deadline: float,
    runtime_requirements: tuple[CapabilityDeclaration, ...],
) -> tuple[DatabaseReadiness, AuditEventRecord | None]:
    try:
        code_heads = migration_heads(alembic_config_path)
    except Exception:
        return DatabaseReadiness(False, "code_migration_unavailable"), None
    if len(code_heads) != 1:
        return DatabaseReadiness(False, "code_migration_heads_not_unique"), None
    profile = load_bundled_profile()
    try:
        async with connect() as raw_connection:
            connection = await configure_read_committed(raw_connection, profile)
            async with connection.begin():
                await verify_read_committed(connection, profile)
                await acquire_compatibility_fence(
                    connection,
                    profile,
                    CompatibilityFenceMode.PARTICIPANT,
                )
                head_row = await _load_head_row(connection)
                if head_row is None:
                    return DatabaseReadiness(False, "database_capability_unavailable"), None
                current = await admit_schema_dependent_operation(
                    connection,
                    profile,
                    audit_ledger_requirements(profile),
                )
                runtime_declared = capabilities_cover(
                    runtime_requirements, current.declaration.capabilities
                )
                head = _decode_head(dict(head_row))
                if head is None:
                    return DatabaseReadiness(False, "audit_head_invalid"), None
                checkpoint_sequence = previous_record.sequence if previous_record is not None else 0
                checkpoint_hash = (
                    previous_record.event_hash if previous_record is not None else None
                )
                if prefix_verified and head.revision == checkpoint_sequence:
                    if head.event_hash != checkpoint_hash:
                        return DatabaseReadiness(False, "audit_head_invalid"), None
                    return DatabaseReadiness(
                        True, "ready", runtime_capabilities_declared=runtime_declared
                    ), previous_record
                if prefix_verified and head.revision < checkpoint_sequence:
                    return DatabaseReadiness(False, "audit_head_invalid"), None
                result, last_record = await _extend_verified_prefix(
                    connection,
                    head,
                    previous_record,
                    audit_batch_size=audit_batch_size,
                    deadline=deadline,
                )
                return replace(result, runtime_capabilities_declared=runtime_declared), last_record
    except TimeoutError:
        return DatabaseReadiness(False, "readiness_timeout"), None
    except DatabaseCapabilityUnavailable:
        return DatabaseReadiness(False, "database_capability_unavailable"), None
    except DatabaseCompatibilityError:
        return DatabaseReadiness(False, "database_compatibility_invalid"), None
    except (SQLAlchemyError, PersistenceError):
        return DatabaseReadiness(False, "store_unavailable_or_invalid"), None


async def _extend_verified_prefix(
    connection: AsyncConnection,
    head: _LedgerHead,
    last_record: AuditEventRecord | None,
    *,
    audit_batch_size: int,
    deadline: float,
) -> tuple[DatabaseReadiness, AuditEventRecord | None]:
    """Verify bounded pages until the current head or the wave's catch-up budget is reached."""
    loop = asyncio.get_running_loop()
    now = loop.time()
    # Half of the remaining wave stays free for publishing the progress before its deadline.
    catch_up_until = now + min(READINESS_CATCH_UP_SECONDS, (deadline - now) / 2)
    while True:
        verified_sequence = 0 if last_record is None else last_record.sequence
        try:
            records = await load_audit_records_after(
                connection,
                verified_sequence,
                through_sequence=head.revision,
                limit=audit_batch_size,
            )
        except PersistenceInvariantViolation:
            # The store answered, but one of its rows is not an admissible event.
            return DatabaseReadiness(False, "audit_chain_invalid"), None
        if not verify_audit_chain_extension(last_record, records).valid:
            return DatabaseReadiness(False, "audit_chain_invalid"), None
        if records:
            last_record = records[-1]
            verified_sequence = last_record.sequence
        if verified_sequence < head.revision:
            if not records:
                return DatabaseReadiness(False, "audit_head_invalid"), None
        else:
            if not _head_matches_record(head, last_record):
                return DatabaseReadiness(False, "audit_head_invalid"), None
            current_head_row = await _load_head_row(connection, include_maximum_sequence=True)
            if current_head_row is None:
                return DatabaseReadiness(False, "database_capability_unavailable"), None
            current_head = _decode_head(dict(current_head_row))
            if current_head is None:
                return DatabaseReadiness(False, "audit_head_invalid"), None
            if current_head == head:
                if current_head_row["maximum_sequence"] != (head.revision or None):
                    return DatabaseReadiness(False, "audit_head_invalid"), None
                return DatabaseReadiness(True, "ready"), last_record
            if current_head.revision <= verified_sequence:
                return DatabaseReadiness(False, "audit_head_invalid"), None
            head = current_head
        if loop.time() >= catch_up_until:
            return DatabaseReadiness(False, "audit_verification_in_progress"), last_record


async def _load_head_row(
    connection: AsyncConnection, *, include_maximum_sequence: bool = False
) -> RowMapping | None:
    statement = select(
        audit_ledger_head.c.revision,
        audit_ledger_head.c.last_sequence,
        audit_ledger_head.c.last_event_hash,
    ).where(audit_ledger_head.c.head_id == 1)
    if include_maximum_sequence:
        statement = statement.add_columns(
            select(func.max(audit_events.c.sequence)).scalar_subquery().label("maximum_sequence")
        )
    result = await connection.execute(statement)
    return result.mappings().one_or_none()


def _decode_head(row: dict[str, object]) -> _LedgerHead | None:
    revision = row["revision"]
    last_sequence = row["last_sequence"]
    last_event_hash = row["last_event_hash"]
    if type(revision) is not int or revision < 0:
        return None
    if revision == 0:
        return _LedgerHead(0, None) if last_sequence is None and last_event_hash is None else None
    if type(last_sequence) is not int or last_sequence != revision:
        return None
    stored_hash = (
        last_event_hash.tobytes() if isinstance(last_event_hash, memoryview) else last_event_hash
    )
    if type(stored_hash) is not bytes or len(stored_hash) != 32:
        return None
    return _LedgerHead(revision, stored_hash.hex())


def _head_matches_record(
    head: _LedgerHead,
    record: AuditEventRecord | None,
) -> bool:
    if record is None:
        return head == _LedgerHead(0, None)
    return head.revision == record.sequence and head.event_hash == record.event_hash

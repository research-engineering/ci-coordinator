from __future__ import annotations

import asyncio
import inspect
import re
import traceback
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

import ci_coordinator.persistence.readiness as readiness_module
from ci_coordinator.audit_replay import AuditEventInput, AuditEventRecord, build_audit_event
from ci_coordinator.observability.readiness import DATABASE_READINESS_REASONS
from ci_coordinator.persistence import (
    DatabaseReadiness,
    DatabaseReadinessProbe,
    check_database_readiness,
)
from ci_coordinator.persistence.errors import PersistenceInvariantViolation


@pytest.mark.parametrize("audit_batch_size", [1, 4, 4096])
def test_database_readiness_audit_budget_is_constructor_owned_and_read_only(
    tmp_path: Path, audit_batch_size: int
) -> None:
    probe = DatabaseReadinessProbe(
        cast(AsyncEngine, object()), tmp_path / "alembic.ini", audit_batch_size=audit_batch_size
    )
    assert probe.audit_batch_size == audit_batch_size
    field = "audit_batch_size"
    with pytest.raises(AttributeError):
        setattr(probe, field, 2)
    assert probe.audit_batch_size == audit_batch_size


@pytest.mark.parametrize("audit_batch_size", [0, -1, 4097, True, False, 1.0, "1", None])
def test_database_readiness_rejects_invalid_audit_budget(
    tmp_path: Path, audit_batch_size: object
) -> None:
    with pytest.raises(ValueError, match="readiness audit batch size"):
        DatabaseReadinessProbe(
            cast(AsyncEngine, object()),
            tmp_path / "alembic.ini",
            audit_batch_size=cast(int, audit_batch_size),
        )


def test_database_readiness_default_and_helper_keep_original_audit_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        observed: list[int] = []

        async def check(
            *_: object, audit_batch_size: int, **__: object
        ) -> tuple[DatabaseReadiness, None]:
            observed.append(audit_batch_size)
            return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        engine = cast(AsyncEngine, object())
        config = tmp_path / "alembic.ini"
        probe = DatabaseReadinessProbe(engine, config)
        try:
            assert probe.audit_batch_size == 4096
            assert await probe.check() == DatabaseReadiness(True, "ready", 0)
            assert await check_database_readiness(engine, config) == DatabaseReadiness(
                True, "ready", 0
            )
            assert observed == [4096, 4096]
        finally:
            await probe.drain()

    asyncio.run(scenario())


def test_independent_database_readiness_probes_keep_distinct_audit_budgets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        observed: list[int] = []

        async def check(
            *_: object, audit_batch_size: int, **__: object
        ) -> tuple[DatabaseReadiness, None]:
            observed.append(audit_batch_size)
            return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probes = tuple(
            DatabaseReadinessProbe(
                cast(AsyncEngine, object()), tmp_path / "alembic.ini", audit_batch_size=budget
            )
            for budget in (1, 4)
        )
        try:
            for _ in range(2):
                for probe in probes:
                    assert await probe.check() == DatabaseReadiness(True, "ready", 0)
            assert observed == [1, 4, 1, 4]
        finally:
            for probe in probes:
                await probe.drain()

    asyncio.run(scenario())


@pytest.mark.parametrize(("remaining_seconds", "pages"), [(20.0, 4), (1.0, 2), (0.0, 1)])
def test_wave_catch_up_leaves_half_of_its_deadline_for_publication(
    monkeypatch: pytest.MonkeyPatch, remaining_seconds: float, pages: int
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        records = _audit_chain(8)
        clock = 100.0
        limits: list[int] = []

        async def load(
            _connection: object, sequence: int, *, through_sequence: int, limit: int
        ) -> tuple[AuditEventRecord, ...]:
            nonlocal clock
            clock += 0.25
            limits.append(limit)
            return records[sequence : min(through_sequence, sequence + limit)]

        monkeypatch.setattr(readiness_module, "load_audit_records_after", load)
        monkeypatch.setattr(loop, "time", lambda: clock)
        try:
            result = await readiness_module._extend_verified_prefix(
                cast(AsyncConnection, object()),
                readiness_module._LedgerHead(8, records[7].event_hash),
                None,
                audit_batch_size=1,
                deadline=clock + remaining_seconds,
            )
        finally:
            monkeypatch.setattr(loop, "time", real_time)
        assert result == (
            DatabaseReadiness(False, "audit_verification_in_progress"),
            records[pages - 1],
        )
        assert limits == [1] * pages

    asyncio.run(scenario())


def test_enforcing_page_publishes_progress_where_a_whole_ledger_page_outlasts_its_wave(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        records = _audit_chain(160)
        head = readiness_module._LedgerHead(160, records[-1].event_hash)
        clock = 100.0

        async def load(
            _connection: object, sequence: int, *, through_sequence: int, limit: int
        ) -> tuple[AuditEventRecord, ...]:
            nonlocal clock
            page = records[sequence : min(through_sequence, sequence + limit)]
            clock += 0.05 * len(page)
            return page

        async def load_head(*_: object, **__: bool) -> dict[str, object]:
            return {
                "revision": 160,
                "last_sequence": 160,
                "last_event_hash": bytes.fromhex(records[-1].event_hash),
                "maximum_sequence": 160,
            }

        async def check(
            *_: object,
            previous_record: AuditEventRecord | None,
            audit_batch_size: int,
            deadline: float,
            **__: object,
        ) -> tuple[DatabaseReadiness, AuditEventRecord | None]:
            return await readiness_module._extend_verified_prefix(
                cast(AsyncConnection, object()),
                head,
                previous_record,
                audit_batch_size=audit_batch_size,
                deadline=deadline,
            )

        monkeypatch.setattr(readiness_module, "load_audit_records_after", load)
        monkeypatch.setattr(readiness_module, "_load_head_row", load_head)
        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        monkeypatch.setattr(loop, "time", lambda: clock)
        observed: list[list[DatabaseReadiness]] = []
        try:
            for page in (
                readiness_module.ENFORCING_READINESS_AUDIT_BATCH_SIZE,
                readiness_module.READINESS_AUDIT_BATCH_SIZE,
            ):
                probe = DatabaseReadinessProbe(
                    cast(AsyncEngine, object()),
                    tmp_path / "alembic.ini",
                    timeout_ms=5_000,
                    audit_batch_size=page,
                )
                observed.append([await probe.check() for _ in range(3)])
        finally:
            monkeypatch.setattr(loop, "time", real_time)
        assert observed == [
            [
                DatabaseReadiness(False, "audit_verification_in_progress", 64),
                DatabaseReadiness(False, "audit_verification_in_progress", 128),
                DatabaseReadiness(True, "ready", 160),
            ],
            [DatabaseReadiness(False, "readiness_timeout")] * 3,
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("observed", "reason", "verified"),
    [
        ((3, 5, 5), "ready", 5),
        ((3, 2), "audit_head_invalid", None),
        ((3, -3), "audit_head_invalid", None),
    ],
)
def test_wave_follows_ordinary_appends_but_not_a_replaced_head(
    monkeypatch: pytest.MonkeyPatch,
    observed: tuple[int, ...],
    reason: str,
    verified: int | None,
) -> None:
    async def scenario() -> None:
        records = _audit_chain(5)
        heads = iter(observed[1:])
        loads: list[tuple[int, int]] = []

        async def load(
            _connection: object, sequence: int, *, through_sequence: int, limit: int
        ) -> tuple[AuditEventRecord, ...]:
            loads.append((sequence, through_sequence))
            return records[sequence : min(through_sequence, sequence + limit)]

        async def load_head(_connection: object, **_: bool) -> dict[str, object]:
            revision = next(heads)
            replaced, revision = revision < 0, abs(revision)
            return {
                "revision": revision,
                "last_sequence": revision,
                "last_event_hash": (
                    bytes(32) if replaced else bytes.fromhex(records[revision - 1].event_hash)
                ),
                "maximum_sequence": revision,
            }

        monkeypatch.setattr(readiness_module, "load_audit_records_after", load)
        monkeypatch.setattr(readiness_module, "_load_head_row", load_head)
        result, last_record = await readiness_module._extend_verified_prefix(
            cast(AsyncConnection, object()),
            readiness_module._LedgerHead(observed[0], records[observed[0] - 1].event_hash),
            None,
            audit_batch_size=1,
            deadline=asyncio.get_running_loop().time() + 60,
        )
        assert result == DatabaseReadiness(reason == "ready", reason)
        assert last_record == (None if verified is None else records[verified - 1])
        assert loads == [
            (0, 3),
            (1, 3),
            (2, 3),
            *([] if verified is None else [(3, 5), (4, 5)]),
        ]

    asyncio.run(scenario())


def test_undecodable_row_is_ledger_damage_but_a_failed_read_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        records = _audit_chain(3)
        failure: Exception = PersistenceInvariantViolation("private stored evidence")

        async def load(*_: object, **__: object) -> tuple[AuditEventRecord, ...]:
            raise failure

        async def extend() -> tuple[DatabaseReadiness, AuditEventRecord | None]:
            return await readiness_module._extend_verified_prefix(
                cast(AsyncConnection, object()),
                readiness_module._LedgerHead(3, records[2].event_hash),
                records[1],
                audit_batch_size=1,
                deadline=asyncio.get_running_loop().time() + 60,
            )

        monkeypatch.setattr(readiness_module, "load_audit_records_after", load)
        assert await extend() == (DatabaseReadiness(False, "audit_chain_invalid"), None)
        failure = SQLAlchemyError("private query failure")
        with pytest.raises(SQLAlchemyError) as raised:
            await extend()
        assert raised.value is failure

    asyncio.run(scenario())


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("outcome", ["ready", "store_unavailable_or_invalid"])
def test_only_a_managed_probe_finishes_catch_up_without_further_demand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, managed: bool, outcome: str
) -> None:
    async def scenario() -> None:
        records = _audit_chain(3)
        checkpoints: list[AuditEventRecord | None] = []

        async def check(
            *_: object, previous_record: AuditEventRecord | None, **__: object
        ) -> tuple[DatabaseReadiness, AuditEventRecord | None]:
            checkpoints.append(previous_record)
            await asyncio.sleep(0)
            verified = len(checkpoints)
            if verified <= 3:
                return (
                    DatabaseReadiness(False, "audit_verification_in_progress"),
                    records[verified - 1],
                )
            return (
                DatabaseReadiness(outcome == "ready", outcome),
                previous_record if outcome == "ready" else None,
            )

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()), tmp_path / "alembic.ini", managed=managed
        )
        probe.activate()
        try:
            assert await probe.check() == DatabaseReadiness(
                False, "audit_verification_in_progress", 1
            )
            for _ in range(50):
                await asyncio.sleep(0)
            assert probe._inflight is not None and probe._inflight.done()
            assert checkpoints == ([None, *records] if managed else [None])
            assert probe._last_record == records[2 if managed else 0]
        finally:
            await probe.drain()

    asyncio.run(scenario())


def test_retained_ledger_failure_limits_each_demand_to_one_wave(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        records = _audit_chain(3)
        damaged = True
        checkpoints: list[int] = []

        async def check(
            *_: object, previous_record: AuditEventRecord | None, **__: object
        ) -> tuple[DatabaseReadiness, AuditEventRecord | None]:
            verified = 0 if previous_record is None else previous_record.sequence
            checkpoints.append(verified)
            await asyncio.sleep(0)
            if verified == 2 and damaged:
                return DatabaseReadiness(False, "audit_chain_invalid"), None
            if verified == 3:
                return DatabaseReadiness(True, "ready"), previous_record
            return DatabaseReadiness(False, "audit_verification_in_progress"), records[verified]

        async def demand() -> tuple[DatabaseReadiness, list[int]]:
            """Return the answer and the checkpoint of every wave that one check started."""
            checkpoints.clear()
            result = await probe.check()
            for _ in range(50):
                await asyncio.sleep(0)
            assert probe._inflight is not None and probe._inflight.done()
            return result, checkpoints.copy()

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()), tmp_path / "alembic.ini", managed=True
        )
        probe.activate()
        in_progress = DatabaseReadiness(False, "audit_verification_in_progress", 1)
        failure = DatabaseReadiness(False, "audit_chain_invalid")
        ready = DatabaseReadiness(True, "ready", 3)
        try:
            assert await demand() == (in_progress, [0, 1, 2])
            assert [await demand() for _ in range(4)] == [
                (failure, [verified]) for verified in (0, 1, 2, 0)
            ]
            damaged = False
            assert [await demand() for _ in range(3)] == [
                (failure, [1]),
                (failure, [2]),
                (ready, [3]),
            ]
            probe._last_record = records[0]
            assert (await demand())[1] == [1, 2, 3]
        finally:
            await probe.drain()

    asyncio.run(scenario())


def test_stop_ends_autonomous_catch_up_and_keeps_its_published_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        records = _audit_chain(1)
        calls = 0
        entered = asyncio.Event()

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, AuditEventRecord]:
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                await asyncio.Event().wait()
            return DatabaseReadiness(False, "audit_verification_in_progress"), records[0]

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()), tmp_path / "alembic.ini", managed=True
        )
        probe.activate()
        assert (await probe.check()).verified_revision == 1
        async with asyncio.timeout(5):
            await entered.wait()
            worker = probe._inflight
            await probe.drain()
        assert worker is not None and worker.cancelled()
        assert probe._inflight is worker and calls == 2
        assert probe._last_record is records[0]
        assert (await probe.check()).reason == "readiness_stopped"

    asyncio.run(scenario())


def test_each_wave_reports_its_reason_without_a_waiter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        record = _audit_chain(1)[0]
        observed: list[str] = []
        outcomes = iter(
            (
                (DatabaseReadiness(False, "audit_verification_in_progress"), record),
                (DatabaseReadiness(False, "audit_chain_invalid"), None),
                (DatabaseReadiness(False, "audit_verification_in_progress"), record),
                (DatabaseReadiness(True, "ready"), record),
                (DatabaseReadiness(True, "ready", runtime_capabilities_declared=False), record),
            )
        )

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, object]:
            return next(outcomes)

        async def settle() -> None:
            for _ in range(20):
                await asyncio.sleep(0)

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()),
            tmp_path / "alembic.ini",
            managed=True,
            observe_reason=observed.append,
        )
        probe.activate()
        assert (await probe.check()).reason == "audit_verification_in_progress"
        await settle()
        assert observed == ["audit_verification_in_progress", "audit_chain_invalid"]
        # The known failure stays reported until a pass verifies the whole ledger.
        for reasons in (["audit_chain_invalid"], ["audit_chain_invalid", "ready"]):
            await probe.check()
            await settle()
            assert observed[2:] == reasons
        result = await probe.check()
        assert (result.ready, result.reason) == (True, "ready")
        assert observed[4:] == ["database_capability_unavailable"]
        await probe.drain()
        assert (await probe.check()).reason == "readiness_stopped"
        assert len(observed) == 5

    asyncio.run(scenario())


def test_every_wave_reason_belongs_to_the_closed_telemetry_set() -> None:
    reasons = set(
        re.findall(
            r'DatabaseReadiness\(\s*(?:True|False),\s*"([a-z_]+)"',
            inspect.getsource(readiness_module),
        )
    )
    not_reported_by_a_wave = {"readiness_overloaded", "readiness_stopped"}
    assert reasons - not_reported_by_a_wave == set(DATABASE_READINESS_REASONS)


def test_multiple_migration_heads_fail_before_database_access(tmp_path: Path) -> None:
    script_root = tmp_path / "alembic"
    versions = script_root / "versions"
    versions.mkdir(parents=True)
    (script_root / "script.py.mako").write_text("", encoding="utf-8")
    for revision in ("head_a", "head_b"):
        (versions / f"{revision}.py").write_text(
            f"revision = '{revision}'\n"
            "down_revision = None\n"
            "branch_labels = None\n"
            "depends_on = None\n",
            encoding="utf-8",
        )
    config = tmp_path / "alembic.ini"
    config.write_text(f"[alembic]\nscript_location = {script_root}\n", encoding="utf-8")

    result = asyncio.run(check_database_readiness(cast(AsyncEngine, object()), config))
    assert not result.ready
    assert result.reason == "code_migration_heads_not_unique"


def test_invalid_migration_metadata_is_explicitly_unavailable(tmp_path: Path) -> None:
    config = tmp_path / "alembic.ini"
    config.write_text("[alembic]\n", encoding="utf-8")

    result = asyncio.run(check_database_readiness(cast(AsyncEngine, object()), config))
    assert not result.ready
    assert result.reason == "code_migration_unavailable"


def test_concurrent_database_readiness_callers_share_one_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def scenario() -> tuple[int, tuple[DatabaseReadiness, ...]]:
        calls = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, None]:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()),
            tmp_path / "alembic.ini",
            timeout_ms=1_000,
        )
        waiters = tuple(asyncio.create_task(probe.check()) for _ in range(8))
        await entered.wait()
        await asyncio.sleep(0)
        release.set()
        return calls, tuple(await asyncio.gather(*waiters))

    calls, results = asyncio.run(scenario())

    assert calls == 1
    assert results == (DatabaseReadiness(True, "ready", 0),) * 8


def test_cancelled_database_readiness_waiter_does_not_cancel_shared_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def scenario() -> tuple[int, DatabaseReadiness]:
        calls = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, None]:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()),
            tmp_path / "alembic.ini",
            timeout_ms=1_000,
        )
        cancelled = asyncio.create_task(probe.check())
        surviving = asyncio.create_task(probe.check())
        await entered.wait()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        release.set()
        return calls, await surviving

    assert asyncio.run(scenario()) == (1, DatabaseReadiness(True, "ready", 0))


def test_database_readiness_waiter_budget_rejects_without_starting_another_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def scenario() -> tuple[int, DatabaseReadiness]:
        calls = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, None]:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()),
            tmp_path / "alembic.ini",
            timeout_ms=1_000,
        )
        waiters = []
        for _ in range(readiness_module.MAXIMUM_DATABASE_READINESS_WAITERS):
            waiters.append(asyncio.create_task(probe.check()))
            await asyncio.sleep(0)
        await entered.wait()
        rejected = await probe.check()
        release.set()
        await asyncio.gather(*waiters)
        return calls, rejected

    assert asyncio.run(scenario()) == (1, DatabaseReadiness(False, "readiness_overloaded"))


@pytest.mark.parametrize("candidate", ["ready", "audit_chain_invalid"])
def test_synchronous_deadline_overrun_cannot_advance_or_reset_prefix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    candidate: str,
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        probe = DatabaseReadinessProbe(cast(AsyncEngine, object()), tmp_path / "alembic.ini")
        probe._verified = candidate == "audit_chain_invalid"
        previous_verified = probe._verified

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, None]:
            monkeypatch.setattr(loop, "time", lambda: real_time() + 60)
            return DatabaseReadiness(candidate == "ready", candidate), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        try:
            result = await probe.check()
            assert result.reason == "readiness_timeout"
            assert probe._verified is previous_verified
            assert probe._last_record is None
        finally:
            monkeypatch.setattr(loop, "time", real_time)
            await probe.drain()

    asyncio.run(scenario())


@pytest.mark.parametrize("candidate", ["ready", "audit_chain_invalid"])
def test_stopped_worker_cannot_advance_or_reset_prefix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    candidate: str,
) -> None:
    async def scenario() -> None:
        entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = 0

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, None]:
            nonlocal calls
            calls += 1
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            return DatabaseReadiness(candidate == "ready", candidate), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, object()), tmp_path / "alembic.ini", managed=True
        )
        assert (await probe.check()).reason == "readiness_stopped"
        assert calls == 0
        probe.activate()
        probe._verified = candidate == "audit_chain_invalid"
        previous_verified = probe._verified
        waiter = asyncio.create_task(probe.check())
        await entered.wait()
        probe.stop()
        await cancelled.wait()
        drains = [asyncio.create_task(probe.drain()) for _ in range(2)]
        await asyncio.sleep(0)
        assert all(not drain.done() for drain in drains)
        assert (await probe.check()).reason == "readiness_stopped"
        release.set()
        assert (await waiter).reason == "readiness_stopped"
        await asyncio.gather(*drains)
        assert calls == 1 and probe._verified is previous_verified
        with pytest.raises(RuntimeError, match="cannot be restarted"):
            probe.activate()

    asyncio.run(scenario())


@pytest.mark.parametrize("cut", ["none", "waiter_cancel", "deadline", "stop"])
def test_retained_public_close_is_joined_before_prefix_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cut: str,
) -> None:
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        class Connection:
            async def close(self) -> None:
                nonlocal calls
                calls += 1
                entered.set()
                await release.wait()

        class Engine:
            async def connect(self) -> AsyncConnection:
                return cast(AsyncConnection, Connection())

        async def check(
            connect: Callable[[], AbstractAsyncContextManager[AsyncConnection]],
            *_: object,
            **__: object,
        ) -> tuple[DatabaseReadiness, None]:
            async with connect():
                return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(
            cast(AsyncEngine, Engine()),
            tmp_path / "alembic.ini",
            timeout_ms=50 if cut == "deadline" else 1_000,
        )
        waiter = asyncio.create_task(probe.check())
        await entered.wait()
        worker, finalizer = probe._inflight, probe._connection_finalizer
        assert worker is not None and finalizer is not None
        if cut == "waiter_cancel":
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        elif cut == "deadline":
            assert (await waiter).reason == "readiness_timeout"
        elif cut == "stop":
            probe.stop()
        await asyncio.sleep(0)
        assert not worker.done() and not finalizer.done()
        assert not probe._verified
        if cut != "stop":
            joined = asyncio.create_task(probe.check())
            await asyncio.sleep(0)
            assert probe._inflight is worker
        release.set()
        await asyncio.gather(worker, waiter, return_exceptions=True)
        if cut != "stop":
            await joined
        assert calls == 1 and finalizer.done()
        assert probe._verified is (cut in {"none", "waiter_cancel"})
        await probe.drain()

    asyncio.run(scenario())


@pytest.mark.parametrize("failed_close", [False, True])
def test_query_failure_is_retryable_only_after_successful_close(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failed_close: bool,
) -> None:
    async def scenario() -> None:
        connects = closes = 0

        class Connection:
            async def close(self) -> None:
                nonlocal closes
                closes += 1
                if failed_close:
                    raise SQLAlchemyError("private close canary")

        class Engine:
            async def connect(self) -> AsyncConnection:
                nonlocal connects
                connects += 1
                return cast(AsyncConnection, Connection())

        async def check(
            connect: Callable[[], AbstractAsyncContextManager[AsyncConnection]],
            *_: object,
            **__: object,
        ) -> tuple[DatabaseReadiness, None]:
            try:
                async with connect():
                    raise SQLAlchemyError("private query canary")
            except SQLAlchemyError:
                return DatabaseReadiness(False, "store_unavailable_or_invalid"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(cast(AsyncEngine, Engine()), tmp_path / "alembic.ini")
        first = await probe.check()
        assert await probe.check() == first
        assert connects == closes == (1 if failed_close else 2)
        assert "private" not in repr(first)
        for _ in range(2):
            if failed_close:
                with pytest.raises(RuntimeError, match="database readiness cleanup failed"):
                    await probe.drain()
            else:
                await probe.drain()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("body", "cancel_during_cleanup"),
    [("query", False), ("cancel", False), ("none", False), ("query", True), ("cancel", True)],
)
@pytest.mark.parametrize("close_outcome", ["success", "error", "cancel"])
def test_connection_close_preserves_the_exact_escaping_primary(
    tmp_path: Path,
    body: str,
    close_outcome: str,
    cancel_during_cleanup: bool,
) -> None:
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0
        primary = (
            SQLAlchemyError("query primary")
            if body == "query"
            else asyncio.CancelledError("body primary")
            if body == "cancel"
            else None
        )
        close_failure = SQLAlchemyError("private-close-canary")

        class Connection:
            async def close(self) -> None:
                nonlocal calls
                calls += 1
                entered.set()
                await release.wait()
                if close_outcome == "error":
                    raise close_failure
                if close_outcome == "cancel":
                    raise asyncio.CancelledError("private-close-canary")

        class Engine:
            async def connect(self) -> AsyncConnection:
                return cast(AsyncConnection, Connection())

        probe = DatabaseReadinessProbe(cast(AsyncEngine, Engine()), tmp_path / "alembic.ini")

        async def use_connection() -> BaseException | None:
            try:
                async with probe._connect():
                    if primary is not None:
                        raise primary
            except BaseException as error:
                return error
            return None

        operation = asyncio.create_task(use_connection())
        try:
            await entered.wait()
            assert not operation.done() and calls == 1
            if cancel_during_cleanup:
                assert operation.cancel("later caller cancellation")
                await asyncio.sleep(0)
                assert not operation.done()
            release.set()
            escaped = await operation
            if primary is not None:
                assert escaped is primary
            elif close_outcome == "success":
                assert escaped is None
            else:
                assert isinstance(escaped, SQLAlchemyError)
                assert str(escaped) == "readiness connection cleanup failed"
            if escaped is not None:
                assert "private-close-canary" not in "".join(traceback.format_exception(escaped))
                assert getattr(escaped, "__notes__", []) == (
                    ["database readiness connection cleanup also failed"]
                    if primary is not None and close_outcome != "success"
                    else []
                ) + (
                    ["additional cancellation during database readiness cleanup"]
                    if cancel_during_cleanup
                    else []
                )
            assert probe._close_failed is (close_outcome != "success")
            assert probe._connection_finalizer is not None
            assert probe._connection_finalizer.done()
            for _ in range(2):
                if close_outcome == "success":
                    await probe.drain()
                else:
                    with pytest.raises(RuntimeError, match="database readiness cleanup failed"):
                        await probe.drain()
            assert calls == 1
        finally:
            release.set()
            await operation

    asyncio.run(scenario())


def test_ambient_handled_exception_does_not_hide_cleanup_only_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        calls = 0
        failure = SQLAlchemyError("private-close-canary")

        class Connection:
            async def close(self) -> None:
                nonlocal calls
                calls += 1
                raise failure

        class Engine:
            async def connect(self) -> AsyncConnection:
                return cast(AsyncConnection, Connection())

        probe = DatabaseReadinessProbe(cast(AsyncEngine, Engine()), tmp_path / "alembic.ini")
        try:
            raise LookupError("already handled")
        except LookupError:
            with pytest.raises(
                SQLAlchemyError, match="readiness connection cleanup failed"
            ) as captured:
                async with probe._connect():
                    pass
        assert "private-close-canary" not in "".join(traceback.format_exception(captured.value))
        assert calls == 1 and probe._close_failed
        with pytest.raises(RuntimeError, match="database readiness cleanup failed"):
            await probe.drain()

    asyncio.run(scenario())


@pytest.mark.parametrize("failed_close", [False, True])
def test_database_drain_preserves_remembered_caller_cancellation_before_close_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failed_close: bool,
) -> None:
    async def scenario() -> None:
        entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = 0
        observed: list[asyncio.CancelledError] = []
        draining: asyncio.Task[None] | None = None
        original_wait = asyncio.wait

        async def recording_wait(
            tasks: set[asyncio.Task[object]],
        ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
            try:
                return await original_wait(tasks)
            except asyncio.CancelledError as error:
                if asyncio.current_task() is draining:
                    observed.append(error)
                    cancelled.set()
                raise

        class Connection:
            async def close(self) -> None:
                nonlocal calls
                calls += 1
                entered.set()
                await release.wait()
                if failed_close:
                    raise SQLAlchemyError("private-close-canary")

        class Engine:
            async def connect(self) -> AsyncConnection:
                return cast(AsyncConnection, Connection())

        async def check(
            connect: Callable[[], AbstractAsyncContextManager[AsyncConnection]],
            *_: object,
            **__: object,
        ) -> tuple[DatabaseReadiness, None]:
            async with connect():
                return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        monkeypatch.setattr(asyncio, "wait", recording_wait)
        probe = DatabaseReadinessProbe(cast(AsyncEngine, Engine()), tmp_path / "alembic.ini")
        waiter = asyncio.create_task(probe.check())
        try:
            await entered.wait()
            draining = asyncio.create_task(probe.drain())
            await asyncio.sleep(0)
            assert draining.cancel("drain caller")
            async with asyncio.timeout(1):
                await cancelled.wait()
            assert not draining.done() and len(observed) == 1
            assert (
                probe._connection_finalizer is not None and not probe._connection_finalizer.done()
            )
            release.set()
            with pytest.raises(asyncio.CancelledError) as captured:
                await draining
            assert captured.value is observed[0]
            assert getattr(captured.value, "__notes__", []) == (
                ["database readiness cleanup also failed"] if failed_close else []
            )
            assert "private-close-canary" not in "".join(traceback.format_exception(captured.value))
            assert calls == 1 and probe._close_failed is failed_close
            assert probe._inflight is not None and probe._inflight.done()
            if failed_close:
                with pytest.raises(RuntimeError, match="database readiness cleanup failed"):
                    await probe.drain()
            else:
                await probe.drain()
            assert calls == 1
        finally:
            release.set()
            await asyncio.gather(
                waiter, *(() if draining is None else (draining,)), return_exceptions=True
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_caller", [False, True])
@pytest.mark.parametrize("cancel_child", [False, True])
def test_database_drain_distinguishes_caller_cancellation_when_worker_is_done(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cancel_caller: bool,
    cancel_child: bool,
) -> None:
    async def scenario() -> None:
        entered, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        observed: list[asyncio.CancelledError] = []
        completion_cancellations: list[bool] = []
        draining: asyncio.Task[None] | None = None
        original_wait = asyncio.wait

        async def check(*_: object, **__: object) -> tuple[DatabaseReadiness, None]:
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                stopped.set()
                await release.wait()
            if cancel_child:
                raise asyncio.CancelledError("owned child")
            return DatabaseReadiness(True, "ready"), None

        monkeypatch.setattr(readiness_module, "_check_database_readiness", check)
        probe = DatabaseReadinessProbe(cast(AsyncEngine, object()), tmp_path / "alembic.ini")
        waiter = asyncio.create_task(probe.check())
        await entered.wait()
        worker = probe._inflight
        assert worker is not None

        async def recording_wait(
            tasks: set[asyncio.Task[object]],
        ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
            try:
                return await original_wait(tasks)
            except asyncio.CancelledError as error:
                if asyncio.current_task() is draining:
                    assert worker.done()
                    observed.append(error)
                raise

        def on_done(_task: object) -> None:
            assert draining is not None
            if cancel_caller:
                completion_cancellations.append(draining.cancel("drain caller"))

        monkeypatch.setattr(asyncio, "wait", recording_wait)
        try:
            worker.add_done_callback(on_done)
            draining = asyncio.create_task(probe.drain())
            await stopped.wait()
            assert not draining.done() and not worker.done()
            release.set()
            if cancel_caller:
                with pytest.raises(asyncio.CancelledError) as captured:
                    await draining
                assert observed == [captured.value]
                assert captured.value is observed[0]
                assert completion_cancellations == [True]
            else:
                await draining
                assert observed == []
                assert completion_cancellations == []
            assert worker.done() and worker.cancelled() is cancel_child
            await probe.drain()
        finally:
            release.set()
            await asyncio.gather(
                waiter, *(() if draining is None else (draining,)), return_exceptions=True
            )

    asyncio.run(scenario())


def _audit_chain(length: int) -> tuple[AuditEventRecord, ...]:
    records: list[AuditEventRecord] = []
    for sequence in range(1, length + 1):
        records.append(
            build_audit_event(
                AuditEventInput(
                    idempotency_key=f"readiness-chain-{sequence}",
                    subject_type="dynamic-ci-plan",
                    subject_id="plan",
                    event_type="plan.persisted",
                    created_at="2026-07-11T12:00:00.000Z",
                    actor="test-suite",
                    payload={"value": sequence},
                ),
                records[-1] if records else None,
            )
        )
    return tuple(records)

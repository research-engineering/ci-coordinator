from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from io import StringIO
from types import TracebackType
from typing import cast

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from ci_coordinator import replay_cli
from ci_coordinator.audit_replay import (
    AuditEventInput,
    AuditEventRecord,
    AuditLedgerSnapshot,
    build_audit_event,
)
from ci_coordinator.audit_replay.replay import (
    AllAuditReplayFilter,
    AuditEventIdReplayFilter,
    SubjectAuditReplayFilter,
)
from ci_coordinator.persistence.errors import PersistenceInvariantViolation, StoreUnavailable
from ci_coordinator.replay_cli import (
    ReplayCliConfigurationError,
    ReplayCommand,
    execute_replay,
    parse_replay_command,
    run_replay,
)
from ci_coordinator.runtime_settings import UnsupportedPythonRuntime


@pytest.mark.parametrize(
    "argv",
    (
        ("--all", "--subject", "dynamic-ci-plan:plan-1"),
        ("--all", "--audit-event-id", f"audit_{'0' * 32}"),
        ("--subject", "dynamic-ci-plan:plan-1", "--audit-event-id", f"audit_{'0' * 32}"),
    ),
)
def test_parse_rejects_multiple_replay_filters(argv: tuple[str, ...]) -> None:
    with pytest.raises(ReplayCliConfigurationError):
        parse_replay_command(("--database-dsn", "postgresql+psycopg://example", *argv))


def test_parse_admits_all_supported_filters_and_hides_dsn_from_repr() -> None:
    secret_dsn = "postgresql+psycopg://user:password@example/db"

    all_command = parse_replay_command(("--database-dsn", secret_dsn, "--all"))
    subject_command = parse_replay_command(
        ("--database-dsn", secret_dsn, "--subject", "dynamic-ci-plan:plan-1")
    )
    event_command = parse_replay_command(
        ("--database-dsn", secret_dsn, "--audit-event-id", f"audit_{'0' * 32}")
    )
    environment_command = parse_replay_command(
        ("--all",),
        {"CI_COORDINATOR_DATABASE_DSN": secret_dsn},
    )

    assert isinstance(all_command.replay_filter, AllAuditReplayFilter)
    assert subject_command.replay_filter == SubjectAuditReplayFilter(
        subject_type="dynamic-ci-plan",
        subject_id="plan-1",
    )
    assert event_command.replay_filter == AuditEventIdReplayFilter(
        audit_event_id=f"audit_{'0' * 32}"
    )
    assert environment_command.database_dsn == secret_dsn
    assert secret_dsn not in repr(all_command)


def test_configuration_failure_redacts_dsn_from_all_observable_output() -> None:
    secret_dsn = "postgresql+psycopg://user:password@example/db"
    stdout = StringIO()
    stderr = StringIO()

    exit_code = asyncio.run(
        run_replay(
            ("--database-dsn", secret_dsn, "--all", "--unexpected"),
            stdout=stdout,
            stderr=stderr,
        )
    )

    assert exit_code == 2
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == '{"code":"configuration_or_storage_failure"}\n'
    assert secret_dsn not in stderr.getvalue()


def test_valid_result_uses_canonical_compact_json_and_zero_exit_code() -> None:
    exit_code, stdout, stderr, _engine, units, _repository = _run(("--all",), ())

    assert exit_code == 0
    assert stdout == (
        '{"events":[],"filter":{"kind":"all"},"ledger":{"lastEventHash":null,'
        '"totalEvents":0,"valid":true},"ok":true,"status":"valid"}\n'
    )
    assert stderr == ""
    assert len(units) == 1
    assert units[0].exited


def test_not_found_result_has_exit_code_three() -> None:
    exit_code, stdout, stderr, _engine, _units, _repository = _run(
        ("--subject", "dynamic-ci-plan:missing"),
        (_valid_event(),),
    )

    assert exit_code == 3
    assert '"status":"not-found"' in stdout
    assert stderr == ""


def test_invalid_ledger_result_has_exit_code_four() -> None:
    invalid_event = replace(_valid_event(), payload_hash="0" * 64)
    exit_code, stdout, stderr, _engine, _units, _repository = _run(("--all",), (invalid_event,))

    assert exit_code == 4
    assert '"status":"invalid-ledger"' in stdout
    assert stderr == ""


def test_storage_failure_has_exit_code_two_and_redacts_exception_text() -> None:
    secret_dsn = "postgresql+psycopg://user:password@example/db"
    stdout = StringIO()
    stderr = StringIO()

    def unavailable_engine_factory(_dsn: str) -> AsyncEngine:
        raise RuntimeError(secret_dsn)

    exit_code = asyncio.run(
        run_replay(
            ("--database-dsn", secret_dsn, "--all"),
            stdout=stdout,
            stderr=stderr,
            engine_factory=unavailable_engine_factory,
        )
    )

    assert exit_code == 2
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == '{"code":"configuration_or_storage_failure"}\n'
    assert secret_dsn not in stderr.getvalue()


def test_include_payload_controls_report_projection() -> None:
    event = _valid_event()
    without_payload = _run(("--all",), (event,))[1]
    with_payload = _run(("--all", "--include-payload"), (event,))[1]

    assert '"payload":' not in without_payload
    assert '"payload":{"accepted":true,"index":0}' in with_payload


def test_execute_replay_closes_unit_of_work_and_engine_after_database_read() -> None:
    engine = _FakeEngine()
    repository = _FakeAuditEventRepository((_valid_event(),))
    unit_of_work_factory = _FakeUnitOfWorkFactory(repository)
    stdout = StringIO()
    command = ReplayCommand(
        replay_filter=AllAuditReplayFilter(),
        include_payload=False,
        database_dsn="postgresql+psycopg://example/db",
    )

    exit_code = asyncio.run(
        execute_replay(
            command,
            stdout=stdout,
            engine_factory=lambda _dsn: cast(AsyncEngine, engine),
            unit_of_work_factory=unit_of_work_factory,
        )
    )

    assert exit_code == 0
    assert len(unit_of_work_factory.units) == 2
    assert all(unit.entered and unit.exited for unit in unit_of_work_factory.units)
    assert engine.disposed
    assert '"status":"valid"' in stdout.getvalue()


def test_storage_failure_closes_unit_of_work_and_engine() -> None:
    engine = _FakeEngine()
    repository = _FakeAuditEventRepository((), snapshot_error=RuntimeError("database unavailable"))
    unit_of_work_factory = _FakeUnitOfWorkFactory(repository)
    stdout = StringIO()
    stderr = StringIO()

    exit_code = asyncio.run(
        run_replay(
            ("--database-dsn", "postgresql+psycopg://example/db", "--all"),
            stdout=stdout,
            stderr=stderr,
            engine_factory=lambda _dsn: cast(AsyncEngine, engine),
            unit_of_work_factory=unit_of_work_factory,
        )
    )

    assert exit_code == 2
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == '{"code":"configuration_or_storage_failure"}\n'
    assert len(unit_of_work_factory.units) == 1
    assert unit_of_work_factory.units[0].exited
    assert engine.disposed


@pytest.mark.parametrize("failing_page", (0, 1, 2))
def test_persisted_corruption_is_invalid_and_never_publishes_partial_output(
    failing_page: int,
) -> None:
    failure = PersistenceInvariantViolation("private persisted evidence")

    class CorruptRepository(_FakeAuditEventRepository):
        async def load_page(
            self, *, after_sequence: int, through_sequence: int, limit: int
        ) -> tuple[AuditEventRecord, ...]:
            page = await super().load_page(
                after_sequence=after_sequence, through_sequence=through_sequence, limit=limit
            )
            if len(self.page_requests) == failing_page:
                raise failure
            return page

    engine = _FakeEngine()
    repository = CorruptRepository(
        (_valid_event(),), snapshot_error=failure if failing_page == 0 else None
    )
    units = _FakeUnitOfWorkFactory(repository)
    stdout, stderr = StringIO(), StringIO()
    result = asyncio.run(
        run_replay(
            ("--database-dsn", "postgresql+psycopg://example/db", "--all"),
            stdout=stdout,
            stderr=stderr,
            engine_factory=lambda _dsn: cast(AsyncEngine, engine),
            unit_of_work_factory=units,
        )
    )
    assert result == 4
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == '{"code":"persisted_audit_invalid"}\n'
    assert len(units.units) == (2 if failing_page == 2 else 1)
    assert all(unit.exited for unit in units.units)
    assert engine.disposed


def test_non_empty_replay_uses_two_bounded_passes_over_one_frozen_epoch() -> None:
    events = _valid_events(17)

    exit_code, stdout, stderr, _engine, units, repository = _run(("--all",), events)

    assert exit_code == 0
    assert stderr == ""
    assert stdout.count('"auditEventId"') == len(events)
    assert len(units) == 2
    assert repository.page_requests == [
        (0, 17, 16),
        (16, 17, 16),
        (0, 17, 16),
        (16, 17, 16),
    ]


def test_a_long_pass_renews_its_transaction_but_never_its_frozen_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _valid_events(81)
    repository = _SlowAuditEventRepository(events[:80], monkeypatch)
    units = _GrowingLedgerUnitOfWorkFactory(repository, events)

    exit_code, stdout, stderr = _replay(units)

    assert (exit_code, stderr) == (0, "")
    report = json.loads(stdout)
    assert report["ledger"] == {
        "lastEventHash": events[79].event_hash,
        "totalEvents": 80,
        "valid": True,
    }
    assert [item["sequence"] for item in report["events"]] == list(range(1, 81))
    one_pass = [(after, 80, 16) for after in range(0, 80, 16)]
    assert repository.page_requests == one_pass * 2
    # A page takes two seconds here; five are a third of what a migration waits for the fence.
    assert [unit.pages for unit in units.units] == [3, 2, 3, 2]
    assert units.most_open == 1
    assert all(unit.exited for unit in units.units)


@pytest.mark.parametrize("damaged_pass", (1, 2))
def test_damage_right_after_a_transaction_boundary_is_invalid(
    monkeypatch: pytest.MonkeyPatch, damaged_pass: int
) -> None:
    events = _valid_events(80)
    damaged = (*events[:48], replace(events[48], payload_hash="0" * 64), *events[49:])
    repository = _SlowAuditEventRepository(events, monkeypatch)
    units = _GrowingLedgerUnitOfWorkFactory(repository, damaged, opened=2 * damaged_pass)

    exit_code, stdout, stderr = _replay(units)

    assert exit_code == 4
    assert len(units.units) == 2 * damaged_pass
    assert all(unit.exited for unit in units.units)
    if damaged_pass == 1:
        ledger = json.loads(stdout)["ledger"]
        assert (ledger["valid"], ledger["auditEventId"]) == (False, events[48].audit_event_id)
        assert stderr == ""
    else:
        assert stdout == ""
        assert stderr == '{"code":"persisted_audit_invalid"}\n'


@pytest.mark.parametrize(
    ("sqlstate", "expected_code"),
    (
        ("25P04", "database_compatibility_transaction_timeout"),
        ("55P03", "database_compatibility_fence_timeout"),
        ("57014", "database_query_cancelled"),
        ("53300", "configuration_or_storage_failure"),
    ),
)
def test_a_database_limit_is_not_reported_as_a_storage_failure(
    sqlstate: str, expected_code: str
) -> None:
    failure = StoreUnavailable("private storage evidence")
    failure.__cause__ = psycopg.errors.lookup(sqlstate)("private database text")
    units = _FakeUnitOfWorkFactory(_FakeAuditEventRepository((), snapshot_error=failure))

    assert _replay(units) == (2, "", f'{{"code":"{expected_code}"}}\n')


@pytest.mark.parametrize(
    ("change", "expected_exit_code", "expected_code"),
    [
        ("damaged event", 4, "persisted_audit_invalid"),
        ("replaced event", 4, "persisted_audit_invalid"),
        ("missing event", 4, "persisted_audit_invalid"),
        ("unavailable store", 2, "configuration_or_storage_failure"),
    ],
)
def test_second_pass_failure_publishes_no_partial_replay_document(
    change: str, expected_exit_code: int, expected_code: str
) -> None:
    engine = _FakeEngine()
    second_passes: dict[str, tuple[AuditEventRecord, ...] | Exception] = {
        "damaged event": (replace(_valid_event(), payload_hash="0" * 64),),
        "replaced event": _valid_events(1, accepted=False),
        "missing event": (),
        "unavailable store": StoreUnavailable("private storage evidence"),
    }
    repository = _ChangingSecondPassRepository((_valid_event(),), second_passes[change])
    unit_of_work_factory = _FakeUnitOfWorkFactory(repository)
    stdout = StringIO()
    stderr = StringIO()

    exit_code = asyncio.run(
        run_replay(
            ("--database-dsn", "postgresql+psycopg://example/db", "--all"),
            stdout=stdout,
            stderr=stderr,
            engine_factory=lambda _dsn: cast(AsyncEngine, engine),
            unit_of_work_factory=unit_of_work_factory,
        )
    )

    assert exit_code == expected_exit_code
    assert stdout.getvalue() == ""
    assert stderr.getvalue() == f'{{"code":"{expected_code}"}}\n'
    assert len(unit_of_work_factory.units) == 2
    assert all(unit.exited for unit in unit_of_work_factory.units)
    assert engine.disposed


def test_retained_receipt_reveals_a_removed_or_rewritten_newest_record() -> None:
    original = _valid_events(5)
    receipt = json.loads(_run(("--all",), original[:3])[1])["ledger"]
    assert receipt == {
        "valid": True,
        "totalEvents": 3,
        "lastEventHash": original[2].event_hash,
    }
    newest_retained = ("--audit-event-id", f"audit_{receipt['lastEventHash'][:32]}")

    exit_code, stdout, *_ = _run(newest_retained, original)
    compared = json.loads(stdout)
    assert exit_code == 0
    assert [(event["eventHash"], event["sequence"]) for event in compared["events"]] == [
        (receipt["lastEventHash"], receipt["totalEvents"])
    ]
    assert compared["ledger"]["totalEvents"] == 5

    for changed in (original[:2], _valid_events(5, accepted=False)):
        # The shorter or rewritten chain is valid by itself; only the receipt shows the change.
        assert _run(("--all",), changed)[0] == 0
        exit_code, stdout, *_ = _run(newest_retained, changed)
        assert exit_code == 3
        assert json.loads(stdout)["status"] == "not-found"


def test_replay_entrypoint_rejects_an_unsupported_interpreter_before_parsing(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        replay_cli,
        "admit_python_runtime",
        lambda: UnsupportedPythonRuntime("PyPy", "3.13.14", "CPython", ("3.13.15",)),
    )
    monkeypatch.setattr(
        replay_cli,
        "run_replay",
        lambda *_args, **_kwargs: pytest.fail(
            "replay must not start on an unsupported interpreter"
        ),
    )

    assert replay_cli.main(("--all",)) == 2

    assert capsys.readouterr().err == (
        '{"actualBuildVariant":"gil-enabled","actualImplementation":"PyPy",'
        '"actualVersion":"3.13.14","code":"unsupported_python_runtime",'
        '"supportedBuildVariant":"gil-enabled","supportedImplementation":"CPython",'
        '"supportedVersions":["3.13.15"]}\n'
    )


def _run(
    filter_argv: tuple[str, ...],
    records: tuple[AuditEventRecord, ...],
) -> tuple[
    int,
    str,
    str,
    _FakeEngine,
    list[_FakeUnitOfWork],
    _FakeAuditEventRepository,
]:
    engine = _FakeEngine()
    repository = _FakeAuditEventRepository(records)
    unit_of_work_factory = _FakeUnitOfWorkFactory(repository)
    stdout = StringIO()
    stderr = StringIO()
    exit_code = asyncio.run(
        run_replay(
            ("--database-dsn", "postgresql+psycopg://example/db", *filter_argv),
            stdout=stdout,
            stderr=stderr,
            engine_factory=lambda _dsn: cast(AsyncEngine, engine),
            unit_of_work_factory=unit_of_work_factory,
        )
    )
    return (
        exit_code,
        stdout.getvalue(),
        stderr.getvalue(),
        engine,
        unit_of_work_factory.units,
        repository,
    )


def _replay(units: _FakeUnitOfWorkFactory) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    exit_code = asyncio.run(
        run_replay(
            ("--database-dsn", "postgresql+psycopg://example/db", "--all"),
            stdout=stdout,
            stderr=stderr,
            engine_factory=lambda _dsn: cast(AsyncEngine, _FakeEngine()),
            unit_of_work_factory=units,
        )
    )
    return exit_code, stdout.getvalue(), stderr.getvalue()


class _FakeEngine:
    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class _FakeAuditEventRepository:
    def __init__(
        self,
        records: tuple[AuditEventRecord, ...],
        snapshot_error: Exception | None = None,
    ) -> None:
        self._records = records
        self._snapshot_error = snapshot_error
        self.page_requests: list[tuple[int, int, int]] = []

    async def snapshot(self) -> AuditLedgerSnapshot:
        if self._snapshot_error is not None:
            raise self._snapshot_error
        last = self._records[-1] if self._records else None
        return AuditLedgerSnapshot(
            last_sequence=0 if last is None else last.sequence,
            last_event_hash=None if last is None else last.event_hash,
            maximum_sequence=None if last is None else last.sequence,
        )

    async def load_page(
        self,
        *,
        after_sequence: int,
        through_sequence: int,
        limit: int,
    ) -> tuple[AuditEventRecord, ...]:
        self.page_requests.append((after_sequence, through_sequence, limit))
        return tuple(
            event for event in self._records if after_sequence < event.sequence <= through_sequence
        )[:limit]


class _ChangingSecondPassRepository(_FakeAuditEventRepository):
    def __init__(
        self,
        records: tuple[AuditEventRecord, ...],
        second_pass: tuple[AuditEventRecord, ...] | Exception,
    ) -> None:
        super().__init__(records)
        self._second_pass = second_pass

    async def load_page(
        self,
        *,
        after_sequence: int,
        through_sequence: int,
        limit: int,
    ) -> tuple[AuditEventRecord, ...]:
        page = await super().load_page(
            after_sequence=after_sequence,
            through_sequence=through_sequence,
            limit=limit,
        )
        if len(self.page_requests) != 2:
            return page
        if isinstance(self._second_pass, Exception):
            raise self._second_pass
        return self._second_pass


class _SlowAuditEventRepository(_FakeAuditEventRepository):
    def __init__(
        self, records: tuple[AuditEventRecord, ...], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        super().__init__(records)
        monkeypatch.setattr(replay_cli, "monotonic", lambda: 2.0 * len(self.page_requests))

    def store(self, records: tuple[AuditEventRecord, ...]) -> None:
        self._records = records


class _FakeUnitOfWork:
    def __init__(self, repository: _FakeAuditEventRepository) -> None:
        self.audit_events = repository
        self.entered = False
        self.exited = False
        self.pages = -len(repository.page_requests)

    async def __aenter__(self) -> _FakeUnitOfWork:
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc_value, traceback
        self.exited = True
        self.pages += len(self.audit_events.page_requests)


class _FakeUnitOfWorkFactory:
    def __init__(self, repository: _FakeAuditEventRepository) -> None:
        self._repository = repository
        self.units: list[_FakeUnitOfWork] = []

    def __call__(self, _engine: AsyncEngine) -> _FakeUnitOfWork:
        unit = _FakeUnitOfWork(self._repository)
        self.units.append(unit)
        return unit


class _GrowingLedgerUnitOfWorkFactory(_FakeUnitOfWorkFactory):
    """Change the stored records when the given transaction opens."""

    def __init__(
        self,
        repository: _SlowAuditEventRepository,
        later_records: tuple[AuditEventRecord, ...],
        *,
        opened: int = 2,
    ) -> None:
        super().__init__(repository)
        self._slow_repository = repository
        self._later_records = later_records
        self._opened = opened
        self.most_open = 0

    def __call__(self, engine: AsyncEngine) -> _FakeUnitOfWork:
        unit = super().__call__(engine)
        if len(self.units) == self._opened:
            self._slow_repository.store(self._later_records)
        self.most_open = max(self.most_open, sum(not each.exited for each in self.units))
        return unit


def _valid_event() -> AuditEventRecord:
    return _valid_events(1)[0]


def _valid_events(count: int, *, accepted: bool = True) -> tuple[AuditEventRecord, ...]:
    events: list[AuditEventRecord] = []
    previous: AuditEventRecord | None = None
    for index in range(count):
        event = build_audit_event(
            AuditEventInput(
                idempotency_key=f"replay-cli-test-{index}",
                subject_type="dynamic-ci-plan",
                subject_id="plan-1",
                event_type="dynamic-ci-plan.verified",
                created_at="2026-07-15T00:00:00.000Z",
                actor="test-suite",
                payload={"accepted": accepted, "index": index},
            ),
            previous,
        )
        events.append(event)
        previous = event
    return tuple(events)

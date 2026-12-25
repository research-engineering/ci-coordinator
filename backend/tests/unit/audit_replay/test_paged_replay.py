from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from ci_coordinator.audit_replay import (
    AuditEventInput,
    AuditEventRecord,
    AuditLedgerSnapshot,
    build_audit_event,
)
from ci_coordinator.audit_replay.paged_replay import (
    AuditReplaySnapshotChanged,
    iter_verified_replay_events,
    scan_audit_replay,
)
from ci_coordinator.audit_replay.replay import (
    AllAuditReplayFilter,
    SubjectAuditReplayFilter,
)


def test_scan_verifies_bounded_pages_before_reporting_a_missing_filter() -> None:
    first, second = _events(2)
    repository = _Repository((first, replace(second, payload_hash="0" * 64)))

    scan = asyncio.run(
        scan_audit_replay(
            repository,
            SubjectAuditReplayFilter(
                subject_type="dynamic-ci-plan",
                subject_id="missing",
            ),
            page_size=1,
        )
    )

    assert scan.report.status == "invalid-ledger"
    assert scan.report.ledger.reason == "payload hash does not match payload"
    assert repository.page_requests == [(0, 2, 1), (1, 2, 1)]


def test_scan_rejects_rows_beyond_the_frozen_ledger_head() -> None:
    first, second = _events(2)
    repository = _Repository(
        (first, second),
        snapshot=AuditLedgerSnapshot(
            last_sequence=first.sequence,
            last_event_hash=first.event_hash,
            maximum_sequence=second.sequence,
        ),
    )

    scan = asyncio.run(scan_audit_replay(repository, AllAuditReplayFilter()))

    assert scan.report.status == "invalid-ledger"
    assert (
        scan.report.ledger.reason == "audit ledger head does not match the maximum stored sequence"
    )
    assert repository.page_requests == []


def test_output_pass_is_bound_to_the_verified_head_when_new_events_exist() -> None:
    first, second = _events(2)
    frozen = AuditLedgerSnapshot(
        last_sequence=first.sequence,
        last_event_hash=first.event_hash,
        maximum_sequence=first.sequence,
    )
    repository = _Repository((first, second), snapshot=frozen)

    async def scenario() -> tuple[str, ...]:
        scan = await scan_audit_replay(repository, AllAuditReplayFilter(), page_size=1)
        return tuple(
            [
                event.audit_event_id
                async for event in iter_verified_replay_events(
                    repository,
                    scan,
                    include_payload=False,
                    page_size=1,
                )
            ]
        )

    emitted = asyncio.run(scenario())

    assert emitted == (first.audit_event_id,)
    assert repository.page_requests == [(0, 1, 1), (0, 1, 1)]


def test_both_passes_accept_an_intact_ledger_across_pages() -> None:
    events = _events(5)
    repository = _Repository(events)

    async def scenario() -> tuple[str, tuple[str, ...]]:
        scan = await scan_audit_replay(repository, AllAuditReplayFilter(), page_size=2)
        assert scan.last_event == events[-1]
        assert scan.matched_event_count == 5
        output = iter_verified_replay_events(repository, scan, include_payload=False, page_size=2)
        return scan.report.status, tuple([event.audit_event_id async for event in output])

    assert asyncio.run(scenario()) == ("valid", tuple(event.audit_event_id for event in events))
    assert repository.page_requests == [(0, 5, 2), (2, 5, 2), (4, 5, 2)] * 2


@pytest.mark.parametrize(
    ("departure", "reason"),
    [
        ("oversized page", "audit repository returned an oversized replay page"),
        ("page beyond the head", "audit repository returned an event beyond the frozen head"),
        ("missing page", "audit ledger ended before the frozen head sequence"),
        ("replaced newest event", "audit ledger head hash does not match the verified chain"),
        ("gap between pages", "expected sequence 2, got 3"),
        ("gap inside a page", "expected sequence 2, got 3"),
        ("foreign chain between pages", "previous event hash does not match"),
        ("foreign chain inside a page", "previous event hash does not match"),
        ("damaged last event of a later page", "payload hash does not match payload"),
    ],
)
def test_scan_rejects_each_departure_from_the_frozen_epoch(departure: str, reason: str) -> None:
    first, second, third, fourth = _events(4)
    replaced = _event("replaced", first)
    foreign = _event("foreign", _event("other-genesis", None))
    damaged = replace(fourth, payload={"index": "damaged"})
    head, page_size, pages = {
        "oversized page": (second, 1, ((first, second),)),
        "page beyond the head": (second, 3, ((first, second, third),)),
        "missing page": (second, 1, ((first,), ())),
        "replaced newest event": (second, 1, ((first,), (replaced,))),
        "gap between pages": (third, 1, ((first,), (third,))),
        "gap inside a page": (third, 2, ((first, third),)),
        "foreign chain between pages": (foreign, 1, ((first,), (foreign,))),
        "foreign chain inside a page": (foreign, 2, ((first, foreign),)),
        "damaged last event of a later page": (fourth, 2, ((first, second), (third, damaged))),
    }[departure]
    repository = _FixedPages(head, pages)

    scan = asyncio.run(scan_audit_replay(repository, AllAuditReplayFilter(), page_size=page_size))

    assert scan.report.status == "invalid-ledger"
    assert scan.report.ledger.reason == reason
    assert scan.last_event is None
    assert len(repository.page_requests) == len(pages)


@pytest.mark.parametrize("change", ["replaced newest event", "missing page"])
def test_output_pass_rejects_a_ledger_changed_after_verification(change: str) -> None:
    first, second = _events(2)
    second_page = (_event("replaced", first),) if change == "replaced newest event" else ()
    changed = _FixedPages(second, ((first,), second_page))

    async def scenario() -> None:
        scan = await scan_audit_replay(
            _Repository((first, second)), AllAuditReplayFilter(), page_size=1
        )
        assert scan.report.status == "valid"
        async for _ in iter_verified_replay_events(
            changed, scan, include_payload=False, page_size=1
        ):
            pass

    with pytest.raises(AuditReplaySnapshotChanged):
        asyncio.run(scenario())


class _Repository:
    def __init__(
        self,
        records: tuple[AuditEventRecord, ...],
        *,
        snapshot: AuditLedgerSnapshot | None = None,
    ) -> None:
        self._records = records
        last = records[-1] if records else None
        self._snapshot = snapshot or AuditLedgerSnapshot(
            last_sequence=0 if last is None else last.sequence,
            last_event_hash=None if last is None else last.event_hash,
            maximum_sequence=None if last is None else last.sequence,
        )
        self.page_requests: list[tuple[int, int, int]] = []

    async def snapshot(self) -> AuditLedgerSnapshot:
        return self._snapshot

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


class _FixedPages(_Repository):
    """Return the given pages in request order, whatever bounds were requested."""

    def __init__(
        self,
        head: AuditEventRecord,
        pages: tuple[tuple[AuditEventRecord, ...], ...],
    ) -> None:
        super().__init__((head,))
        self._pages = pages

    async def load_page(
        self,
        *,
        after_sequence: int,
        through_sequence: int,
        limit: int,
    ) -> tuple[AuditEventRecord, ...]:
        self.page_requests.append((after_sequence, through_sequence, limit))
        return self._pages[len(self.page_requests) - 1]


def _events(count: int) -> tuple[AuditEventRecord, ...]:
    events: list[AuditEventRecord] = []
    previous: AuditEventRecord | None = None
    for index in range(count):
        previous = _event(str(index), previous)
        events.append(previous)
    return tuple(events)


def _event(key: str, previous: AuditEventRecord | None) -> AuditEventRecord:
    return build_audit_event(
        AuditEventInput(
            idempotency_key=f"paged-replay-{key}",
            subject_type="dynamic-ci-plan",
            subject_id="plan-1",
            event_type="dynamic-ci-plan.verified",
            created_at="2026-07-15T00:00:00.000Z",
            actor="test-suite",
            payload={"index": key},
        ),
        previous,
    )

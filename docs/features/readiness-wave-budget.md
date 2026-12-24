# Readiness Wave Budget

Status: bounded source decision; live admission remains conditional

Scope: ROADMAP CI-054/CI-006. Persistence owns verification; runtime
composition owns caller selection. This design adds no queue, setting or
second verifier.

## Decision

`DatabaseReadinessProbe` owns one constructor-selected, read-only
`audit_batch_size`: an exact `int` in `1..4096`, excluding `bool`.
The default and public stateless helper retain `4096`. Shared connected
composition explicitly selects `1` for `settings.mode == "non_enforcing"` and
`64` for enforcing. `managed` selects lifetime, never row policy.
No settings profile, environment knob, cache, process pool or second verifier
is introduced. The existing ordered SQL `LIMIT` remains before row
materialization; post-fetch slicing is not admitted.

One wave verifies consecutive pages of at most `audit_batch_size` rows. It ends
at the current head, at the first failure, or after a catch-up budget: the
smaller of one second and half of the time left before its deadline. The budget
is compared between pages, so every wave verifies at least one page. The other
half of the time remains for the page that is already running, transaction exit,
connection close and checkpoint publication. The number of pages therefore cannot
spend the whole wave. The budget does not interrupt a page: a single page that
outlasts the deadline publishes nothing, and the next wave repeats it. For this
reason the connected runtime uses short pages in both modes.

A managed probe starts the next wave itself after `audit_verification_in_progress`.
One demanded check therefore finishes the complete catch-up. It uses the same
single worker, the same stop and drain ownership, and a new deadline for each
wave. Any failure ends this sequence, and the next demand starts again from the
published checkpoint. A standalone probe and the stateless helper have no
lifetime owner, so they never start work after their caller returns.

The probe does not start waves itself while it retains an integrity failure. A
pass over a ledger that is still damaged fails again in the same place, so
autonomous passes would repeat the complete verification for as long as the damage
exists. Each demand then costs at most one wave.

## Protected Model

Reuse the [persistence owner](../architecture/modules/persistence.md): exact
checkpoint `q/hash`, immutable chain, live owner `G`, current worker `W`, and
its original monotonic deadline `D`. Budget `B` grants no authority.
Compatibility fence, READ COMMITTED, schema/principal/capability admission,
head/maximum checks, waiter cancellation, stop and cleanup remain unchanged.
The persistence owner defines which failures discard the checkpoint and which
failure stays reported. Only the current live worker may publish or reset after
successful transaction exit and public close, before `D`, with unchanged
input checkpoint. A smaller page does not make synchronous decode preemptible;
the event loop runs other work only while each page is loaded. During catch-up,
every other request therefore waits for one page each time it yields.

For a fixed valid head `H`, every successful page advances `q` by
`min(B, H-q)`. If the head advances during a wave, the wave verifies the new
rows before it can report `ready`; a head that regresses or changes its hash at
the same revision is invalid. A warm unchanged head loads no suffix. Catch-up
terminates when verification is faster than appends. Ordinary traffic between
two checks is verified within the next check and does not make it fail.

## Consequences And Non-Claims

A page of `B` rows bounds the cardinality of the NEW materialized suffix to `B`
rows, not the whole heap. The five variable-column profile envelope is
`B * (1048576 + 4 * 4096)` bytes; previous checkpoint, fixed columns, driver
buffers, copies and decoded object amplification are excluded.
A restart verifies the complete retained ledger again. Until this finishes,
`/readyz` returns 503 and the workbench reports `in_progress`; the time is
proportional to the ledger length. B1 needs one database round trip for each
row, two to three times the process CPU of a larger page in local measurements with
2000 to 4000 small rows. The CPU cost of a row depends on its payload: in one local
measurement, decoding and verifying 4096 rows took 3 seconds with three payload
fields and 14 seconds with 40 fields, and 64 rows took 0.05 and 0.2 seconds. A row
near the payload limit took up to 0.5 seconds, so 64 consecutive rows of this size
can outlast a wave. The frequent events (webhook claims, issued plans and planning
evidence) have at most about 20 short fields. No total CPU, RSS, event-loop latency,
production capacity or all-input guarantee follows. Before live
admission, root must establish the retained ledger length and an acceptable
recovery time. The first check of `/readyz` or the workbench starts the work;
container health does not.

A damaged ledger costs one complete pass up to the damaged row after a start, and
then up to one wave for each demand that arrives after the previous wave ended:
about one second of verification for each `/readyz` or workbench request. A probe
interval of 30 seconds thus uses a few percent of one core, but an interval near one
second keeps the event loop busy. After a repair or a restore, the same process also
advances by only one wave for each demand and reports the failure until it reaches
the current head. A new process holds no failure and finishes the pass from one
demand, so restart the replica to recover quickly.

## Alternatives And Refutation

- 4096 in a connected runtime: rejected. Autonomous catch-up runs such pages back
  to back, so webhooks, plan requests and liveness wait for seconds at a time, and a
  page of larger events can outlast every wave without any progress.
- Global B1: rejected. A fresh stateless helper has only one wave, so a smaller
  page shortens the ledger that its single call can finish. In enforcing mode, one
  round trip for each row makes the period without readiness after a restart longer.
- B64 in non-enforcing mode: a burst/throughput tradeoff. A larger page reduces the
  total work, but holds more rows in memory and decodes them without yielding.
- Autonomous passes while an integrity failure is retained: rejected. They recover
  without demand after a repair, but until then repeat the whole ledger without end.
- One page for each check: rejected. The number of required checks equals the
  number of new events, so a healthy instance stays not ready after a restart
  and whenever two events arrive between two checks.
- SQL byte-prefix selection or process routing: require new selection or
  lifetime/serialization proof; unnecessary unless this candidate is refuted.
- Loop to ready without a budget: rejected. A long ledger would reach the
  deadline before publication and repeat the same rows in every wave.

## Cheap Acceptance And Direct Falsifiers

Static owner lint/type/import checks are local-light only. Native execution
belongs to root's exact-source GitHub qualification and independent review.
The writer does not run tests, collection, DB, Docker, browser or installs.

Unit witnesses cover default/positive bounds, invalid 0/-1/4097/bool/float/
string/None, read-only policy and independent probes. Real-DB witnesses retain
two-row helper ready/2, persistent B1 progress/1 then ready/2, warm no-reload,
all nine independent corruptions and all existing PR53 lifetime/fence tests.
Actual composed non-enforcing/enforcing scenarios assert 1/64 selection.
Unit witnesses bind the catch-up budget, a moving, regressed or replaced head,
the progress of an enforcing page where a whole-ledger page outlasts its wave,
autonomous progress that stops on failure and on shutdown, and one wave for each
demand while an integrity failure is retained. A composed
non-enforcing scenario stays ready after 31 appended events, becomes ready
within 16 checks after a restart with 1000 events, and refuses a changed row.

One finite native witness uses the existing clean DB fixtures, six fixed
shapes and 32 rows: small, maximum scalar, legal 10000-node/64-depth payload,
and 1 MiB malformed wide/syntax/depth payload at sequence 32. It sets the catch-up
budget to zero, so one wave is one page. Every legal
checkpoint/hash and SQL LIMIT/cardinality-one observation must precede ready;
malformed never becomes ready. Each wave retains the 5000 ms deadline.
Setup/seeding, wave wall/process CPU, sampled loop lag, cursor events and
settlement are separate observations, not performance pass thresholds or
server CPU. RSS and quantitative capacity remain unproved. Successful cases
emit the bounded measurement JSON outside pytest capture so native job logs
retain it; this is not a durable production telemetry channel.
The measured block temporarily stops current Coverage and restores it in
`finally`: timing is untraced but includes delegating observation hooks.
No case is removed, no coverage floor changes; covered semantic/lifetime
witnesses remain mandatory. Probes drain and engines dispose on every exit,
preserving primary errors/cancellation. Failed finite recovery requires
replanning, not a deadline extension.

Root owns module-reference, requirement/count and generated-proof updates,
final independent review and publication. This document is a new design
identity; existing designs/plans remain unchanged under addition-only policy.

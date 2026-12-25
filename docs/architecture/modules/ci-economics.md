# CI Economics Module Specification

Status: implementation contract

Owner: `ci_economics`

Detailed design:
[CI economics and regression telemetry](../../features/ci-economics-and-regression-telemetry.md)

Collection result and PostgreSQL proof amendment:
[Collection proof closure](../../features/ci-economics-collection-proof-closure.md)

Source-aware v2 and measured reports:
[Measured comparisons](../../features/ci-economics-measured-comparisons.md),
[implementation plan](../../features/ci-economics-measured-comparisons-implementation-plan.md).
Requirements: `REQ-CI-RUNTIME-038` retains the reconciliation observation
contract; `REQ-CI-RUNTIME-042` owns independent sources and reported measurements.
`REQ-CI-RUNTIME-043` owns bounded retained-source and report-pointer catalogs;
the [operator console](../../features/economics-operator-console.md) defines
their read semantics and task-level use.

Persistent budgets: [design](../../features/economics-budget-policies.md),
[implementation plan](../../features/economics-budget-policies-implementation-plan.md).
`REQ-CI-RUNTIME-044` owns stored policies and atomic retained signals;
`REQ-CI-UI-018` owns their browser administration and evidence admission.

Continuous observation: [design](../../features/repository-observation.md).
`REQ-CI-RUNTIME-045` owns the durable configuration of a repository, the
background discovery that the runtime schedules, its progress, and its gaps.
Discovery registers sources; the attempt collection above stays unchanged.
`REQ-CI-UI-019` owns the browser view.

Permanent archive: [population](../../features/actions-history-population.md),
[storage](../../features/actions-history-storage.md),
[retention](../../features/actions-history-retention.md),
[collection workers](../../features/history-worker-progress.md),
[administration](../../features/actions-history-administration.md),
[reads](../../features/archive-read-retention-product.md) and
[gap recovery](../../features/history-gap-recovery.md). `REQ-CI-RUNTIME-046` to
`REQ-CI-RUNTIME-051`, `REQ-CI-RUNTIME-054` and `REQ-CI-RUNTIME-055` own its
import, persistence, administration, collection, reads and recovery;
`REQ-CI-UI-020` and `REQ-CI-UI-021` own its browser views.

Archive analytics and forecasts:
[design](../../features/archive-analytics-product.md) under
`REQ-CI-RUNTIME-052`, and
[purpose settings](../../features/analytics-purpose-configuration.md) under
`REQ-CI-RUNTIME-053`; `REQ-CI-UI-022` and `REQ-CI-UI-025` own their browser views.

The connected runtime always provides observation and the archive. A repository
collects only after an administrator enables it, and neither capability is evidence
of complete upstream history.

## 1. Owned Invariant

The module owns two kinds of evidence. Active evidence is the bounded collection
state, the immutable provider attempt, its deterministic measurement and its
finite retention for one exact GitHub Actions run attempt. The archive holds
permanent attempt and job statistics of one repository, with separate optional
detail; Sections 3 to 5 state how the two differ.

```text
ExactCollectionSource
and StableCompleteProviderSnapshot
and WinningDatabaseTimeClaim
and RetainedProvenance
=> DeterministicBoundedEconomics
```

The result is observational. It cannot select checks, authorize omission,
broaden credentials, or weaken FullCI fallback.

## 2. Boundary

```text
github_ingestion webhook facts -----------+
                                           v
reconciliation terminal subject -> app collection -> ci_economics
provider run -> authorized source registration -----------^
                                  |            |             |
                                  v            v             v
                         integrations/github persistence observability
                                                   |
                                                   v
api/http <- app query <- bounded immutable evidence and derived measurements
```

Dependencies point toward capability-owned contracts:

```text
app, api/http, integrations/github, persistence -> ci_economics
runtime -> app operations and persistence unit-of-work factories
app -> observability for non-authoritative bounded outcome projection
ci_economics -/-> api/http, app, integrations, observability, persistence, runtime
```

## 3. Public Algebra

The capability exposes only:

- exact attempt, job, runner, snapshot, and measurement values;
- a closed collection lifecycle and revision-fenced claim transitions;
- provider, collection-store, retention-store, and bounded-query ports;
- a strict versioned profile; and
- pure cursor and measurement functions.

V2 additionally exposes an inline legacy/provider source discriminant,
immutable scoped job reports and origin, pure compatibility/difference/budget
algebras, and bounded source/report ports. Legacy source cardinality remains
many-to-one per attempt. It is not converted to the unique provider-run source
identity. V1 reads remain reconciliation-shaped; v2 reads require the exact
installation, repository, run, attempt and head identity.

Budget policies add bounded create/update/disable CAS with paired audit replay.
The first accepted report and every matching policy signal share one transaction;
replays preserve the original evaluation. Signal retention follows the report,
not the current policy. The v3 storage capability retires v2 writers through a
fenced forward transition; it does not replace the existing v2 source wire API.

Continuous observation adds the repository configuration, its recent and
backfill lanes, revision-fenced scan claims, progress and gap values. It has no
authority over planning.

The archive adds exact dataset and configuration revisions, a resumable scan with
a recheck queue, attempt and job statistics, optional job and step detail, gap
recovery, authenticated read cursors and retention commands. Analytics is a pure
read-only projection of one archive snapshot: it summarizes statistics, assesses
degradation against an explicit baseline, and gives a forecast only when its
holdout check supports one. An archive record is not a collection source and can
never make active evidence eligible again.

Collection states of active evidence are closed:

```text
pending -> leased -> captured
                  -> deferred -> leased
                  -> terminal_unavailable

captured | terminal_unavailable -> expired -> purged
```

Every durable state and claim binds the exact operational collection-policy
digest. Every holder transition requires that digest and the exact current
claim before lease expiry. Every reclaim requires trusted database time at or
after expiry. Both compete for one prior revision, so at most one transition
can commit. A retryable failure cannot represent the terminal
`evidence_conflict` outcome. Persisted causal history additionally requires a
claim before capture, exact attempt-limit exhaustion, and paired conflict
failure and terminal reasons.
Claims additionally bind the complete source value. A changed source with the
same queue key cannot inherit a holder's write authority.

The public `TransactionalCiEconomicsStore.record_snapshot` result is
`captured | claim_lost`. Public `captured` describes a collection transition
and its immutable evidence after successful commit and required cleanup.
Private repository outcomes are pre-commit: evidence insertion returns
`captured | replayed`, and either success becomes internal collection
`captured` after the holder CAS. A commit or cleanup failure cannot publish
success and does not imply that no durable effect occurred. A repeated
completion with an old claim is `claim_lost`.
The six public collection-item outcomes are `aborted`, `captured`,
`claim_lost`, `deferred`, `none_due`, and `terminal_conflict`; observability
adds only its bounded `other` fallback. An executable equality witness binds
the independently owned application and metric inventories.

## 4. Evidence Semantics

A REST snapshot is complete only after the provider reports the attempt itself as
completed and two equal bounded terminal reads of its jobs follow. Its
identity excludes process-local observation time. A retained snapshot contains
provider-only facts; webhook delivery identity remains in the independently
owned observation relation.

Before any cross-source exact value is emitted, every field visible in both
sources must agree. One contradictory webhook fact or webhook job identity not
present in the complete provider snapshot makes all attempt aggregates
conflict. The jobs endpoint supplies the creation time, so webhook evidence is
optional. A job repeated from an earlier attempt keeps an unknown interval: the
attempt then reports partial or unknown durations instead of counting that work
again. Any duration aggregate outside the exact
JSON-safe integer range is unavailable rather than rounded at the HTTP/client
boundary.

Reports are producer assertions, not independently attested CPU truth. A
separate Actions audience and fresh scope admission precede provider job
membership checks and the source-locked write. The immutable report slot is
`attempt + providerJobId + sampleKey`; different payloads conflict. Counters
declare microseconds, waited-child/reporter-interval scope and explicit
unavailability. Provider time and job occupancy are not CPU substitutes.
Comparison and one-report caller-threshold results preserve the underlying
evidence and its uncertainty; neither a threshold breach nor missing telemetry
can alter planning. See the design for the exact compatibility operand set.

## 5. Resource And Retention Bounds

The bundled profile owns page, job, text, canonical-byte, retry, lease,
concurrency, maintenance-deadline, cleanup-batch, evidence-retention, and
tombstone bounds. PostgreSQL source time anchors eligibility and retention;
later retries cannot extend either.

```text
PersistedEvidence(x, K) => K < x.retainUntil
Expired(x) => not SnapshotExists(x)
Purged(x) => K >= x.tombstoneRetainUntil
Purged(x) -/-> EligibleAgain(x)
```

These bounds cover active evidence only. Archived attempt and job statistics have
no retention period: no component deletes them because of their age, so a
repository quota on records and bytes limits their growth. Only their job and step
detail expires, by default 365 days after its first import; a repository can
choose another period, keep the detail forever, or not store it.

## 6. Ownership Projection

| Surface                                                      | Responsibility                                                               |
|--------------------------------------------------------------|------------------------------------------------------------------------------|
| `model.py`                                                   | immutable evidence and result values                                         |
| `collection.py`                                              | pure lifecycle, lease, retry, and terminal transition algebra                |
| `measurement.py`                                             | pure cross-source consistency and duration derivation                        |
| `ports.py`                                                   | capability-owned process-boundary contracts                                  |
| `sources.py`, `discovery.py`, `read_models.py`               | exact source, bounded discovery population and retained read evidence        |
| `reports.py`, `report_payload.py`, `report_ingestion.py`     | immutable report values, shared data-boundary admission and job provenance   |
| `comparison.py`, `budget.py`                                 | pure paired compatibility/differences and one-report threshold evaluation    |
| `budget_policy.py`, `budget_commands.py`, `budget_signal.py` | selector/configuration, CAS command identity and immutable report evaluation |
| `payload_model.py`, `budget_payload.py`                      | shared strict Pydantic boundary and closed budget wire admission             |
| `budget_ports.py`, `app/ci_economics_budgets.py`             | capability-owned storage contract and current scope authorization            |
| `observation*.py`, `app/ci_observation*.py`                  | repository observation configuration, scan lanes, claims, progress and gaps   |
| `history_*.py`, `app/ci_history_*.py`                        | archive scan, recheck queue, administration, reads and gap recovery          |
| `archive_statistics.py`, `archive_refinement.py`             | permanent attempt and job statistics and their conflict-preserving updates   |
| `archive_detail.py`, `archive_retention*.py`                 | optional job and step detail and its lifetime                                |
| `archive_analytics*.py`, `analytics_configuration.py`        | read-only archive summaries, degradation, forecasts and purpose settings     |
| `profile.py` and bundled JSON                                | strict resource and retention policy of active evidence                      |
| `app/ci_economics.py`                                        | cross-capability collection and query sequencing                             |
| `app/ci_economics_access.py`                                 | shared scope authorization, deadline and declared-unavailability boundary    |
| `integrations/github/ci_economics_provider.py`               | bounded stable provider reads                                                |
| `persistence/ci_economics_*`                                 | immutable evidence, claim CAS, retention, and attestation                    |
| `persistence/ci_observation_*`, `persistence/ci_history_*`   | observation and archive state, statistics, leases, quota and attestation     |
| `runtime/history_collection_worker.py`                       | independent archive collection lanes                                         |
| `api/http` projections                                       | authenticated bounded transport only                                         |
| `target_artifacts/resources/ci_measurement_reporter.py`      | separately exported, bounded, optional command measurement/upload client     |
| `runtime/maintenance_round.py`                               | independent operation deadlines and outcomes only                            |
| `observability/runtime_metrics.py`                           | bounded non-authoritative collection projections                             |

## 7. Proof Obligations

The capability is not complete until executable witnesses prove:

- provider pagination completeness and stable terminal reads;
- exact semantic replay and contradiction rejection;
- database-time lease boundary races and stale-claim rejection;
- retry progress, fair selection, and bounded terminalization;
- source-time retention, child cleanup, and non-resurrection;
- scope-first keyset reads and finite materialization;
- migration attestation and least-privilege runtime access;
- rejection of conditional or restricted retention triggers, relation rewrite
  rules, and policy-epoch substitution;
- independent maintenance deadlines and fixed-cardinality outcomes; and
- unchanged planning, omission, and fallback behavior on telemetry failure.

V2 adds per-operand report/source/credential/retention falsifiers, legacy
backfill multiplicity, database lock barriers for quota and expiry, strict
JSON before framework parsing, real browser request-integrity admission,
exact receipt identity, command-exit preservation and deterministic API
projection. Static success does not discharge the native GitHub witnesses.

Persistent budgets additionally require both policy/report lock orderings,
complete rollback after signal insertion, historical replay under changed
configuration, v2-to-v3 migration rollback and preserved report bytes, bounded
signal reads, and report/signal expiry followed by tombstone purge without
recollection. Browser tests cover configuration, conflict, unknown outcome,
read-only access and historical signal inspection.

## 8. Non-Claims

The module does not prove webhook completeness, provider clock accuracy,
actual CPU utilization, billing cost, cache efficiency, saved compute, plan
consumption, production capacity, deployment, or organization-wide SLO
conformance. Those claims require separately owned evidence and versioned
relations.

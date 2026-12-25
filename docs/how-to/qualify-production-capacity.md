# Qualify Production Capacity

Status: owner-run how-to

Last updated: 2026-12-24

## Outcome

Produce environment-bound evidence that one deployment profile satisfies its
database, request, reconciliation, retention, and shutdown budgets. This
procedure does not make capacity a source-code constant and does not extrapolate
from local tests.

## Acceptance Identity

Freeze all inputs before execution:

```text
CapacityEpoch :=
  artifact digest
  + source commit
  + environment and deployment subject
  + database identity
  + runtime configuration
  + ingress, network, provider-capacity, and retention policies
  + replica and worker topology
  + exact CPU, memory, PID, and termination limits
  + workload model digest
  + measurement protocol and sample-set digests
  + audit-storage inventory digest
  + capacity-profile and budget-set digests
```

Evidence from one epoch cannot qualify another. A changed conjunct invalidates
the conclusion unless an owner-defined monotonic relation proves the new epoch
no weaker.

## Define Budgets

The service owner and platform owner must approve finite values for:

| Budget                | Metrics in the signed receipt                                                                                                                                                                                                                                                                               | Kept only with the raw evidence                                           |
|-----------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------|
| HTTP admission        | `request-latency-p999-microseconds`, `readiness-latency-p999-microseconds`, `retained-request-body-bytes`, `transient-request-body-bytes`, `frontend-response-memory-bytes`                                                                                                                                 | offered, admitted, and rejection rate; other latency percentiles          |
| Webhook normalization | `webhook-normalization-cpu-p999-microseconds`, `webhook-parent-serialization-p999-microseconds`, `event-loop-delay-p999-microseconds`                                                                                                                                                                       | body-size distribution, worker occupancy, busy rejection                  |
| Workflow analysis     | none                                                                                                                                                                                                                                                                                                        | source bytes and node density, CPU time, deadline expiry, busy rejection  |
| GitHub transport      | `provider-bulkhead-wait-p999-microseconds`, `full-ci-fallback-microseconds`                                                                                                                                                                                                                                 | exchange concurrency, credential refresh wait, provider rate response     |
| Reconciliation        | `reconciliation-round-microseconds`, `reconciliation-stale-work-count`                                                                                                                                                                                                                                      | subjects per round, retry delay                                           |
| PostgreSQL            | `database-query-p999-microseconds`, `database-lock-wait-p999-microseconds`, `database-pool-wait-p999-microseconds`, `database-storage-bytes`                                                                                                                                                                | transaction rate, pool occupancy, storage growth outside the audit ledger |
| Audit and history     | `audit-live-row-count`, `audit-live-data-bytes`, `audit-growth-bytes-per-day`, `audit-key-binding-count`, `audit-wal-bytes`, `audit-quarantine-bytes`, `audit-backup-bytes`, `audit-backup-microseconds`, `audit-restore-microseconds`, `audit-replay-microseconds`, `audit-replay-temporary-storage-bytes` | rows per day, replay throughput, retention horizon                        |
| Process and shutdown  | `process-resident-memory-bytes`, `shutdown-microseconds`, `forced-termination-count`, `safety-invariant-violation-count`                                                                                                                                                                                    | in-flight requests at the stop signal, cleanup duration                   |

The packaged profile fixes the middle column: a receipt with another metric is
rejected, so a budget from the last column cannot be part of the verdict. Bind
those values through the workload, retention, and provider-capacity policy
digests and review them separately.

The profile also fixes a minimum sample count for each metric. A 99.9th
percentile needs 2995 independent samples: with fewer, even the largest sample
is below the true percentile in more than 5 percent of runs. The other metrics
are totals, maxima, or single durations and need one sample. A receipt with
fewer samples is `not_qualified`, and an admitted result reports every count.

Each budget requires an alert threshold strictly below the hard resource limit.
An unspecified limit is an unresolved obligation, not an infinite budget.

## Exercise The Envelope

1. [Restore](deploy-container.md#10-back-up-and-restore-the-database) a
   production-shaped database snapshot containing the approved retention horizon
   and synthetic non-secret payloads.
2. Start the exact immutable artifact with the frozen deployment topology.
3. Replay a workload that covers ordinary, burst, maximum-body, provider-slow,
   database-contention, reconciliation-backlog, and shutdown-under-load cases.
4. Increase offered load through the approved operating point and one declared
   overload point. Overload must produce bounded rejection or backpressure, not
   unbounded queues or process failure.
5. Run a full audit replay against the frozen ledger head and record bounded
   process memory, temporary-storage high-water mark, and completion time.
6. Verify retention deletion, database growth projection, backup duration, and
   restore duration against their owner budgets.
7. Stop the service under admitted peak in-flight work and prove termination
   within the container grace period without a partial durable effect.

The overload experiment must schedule offered arrivals independently of response
completion. A closed-loop client that waits for each response lowers its own
offered rate as the service slows and cannot prove the intended burst envelope.
Record scheduled, actually sent, rejected, timed-out, durably accepted and
completed useful work separately, including generator-side lateness or unsent
arrivals. Preserve the
complete latency/error population, per-scope queue age, drain duration and
recovery outcome; neither successful responses alone nor omitted load samples
qualify capacity. Bind generator capacity and timing to the workload protocol,
without replacing current metric definitions or inventing accepted work.

## Retain Evidence

Retain immutable raw measurements, command versions, workload input digest,
database statistics, application metrics, provider response summaries, start
and end instants, and the complete acceptance identity. The measurement
completion time is `observedAt`; it must not follow receipt issuance. Derive the
conclusion from those artifacts in a separate canonical Ed25519-signed receipt
whose metric domain exactly equals the packaged
`capacity-qualification-profile.v2.json` domain.

```text
CapacityQualified
iff every declared budget passes
and no measurement is missing
and no overload case violates a safety invariant
and evidence identity = deployment identity
```

Any timeout, missing sample, truncated output, identity mismatch, or unexplained
error makes the result `UNPROVEN`. Local unit tests, static analysis, and a
successful smoke deployment are necessary witnesses but are not capacity
evidence.

## Check The Receipt

The deployment owner pins the expected epoch independently of the signer, in a
file with exactly these keys. `identity` has the same keys as the `identity` of
the receipt:

```json
{
  "budgetSetDigest": "<sha256 of the approved budget set>",
  "identity": { "artifactDigest": "sha256:...", "environmentId": "..." },
  "schemaVersion": "ci-coordinator-capacity-expectation/v1"
}
```

Check a received envelope against it, for example in the runtime image:

```sh
ci-coordinator-capacity-qualification \
  --receipt capacity-envelope.json \
  --public-key capacity-signer.pem \
  --key-id <expected key id> \
  --expectation capacity-expectation.json
```

The command reads only these files and prints one JSON line. Exit code `0`
means `qualified` and gives the digest of the envelope and the sample count of
every metric. Exit code `2` gives a fixed code: `not_qualified` for the receipt
or `rejected` for an unusable argument, key, or expectation file. A key file
without an Ed25519 public key is `public_key_invalid`;
`capacity_signature_invalid` means that the supplied key did not sign the
receipt.

The current repository supplies an offline decoder and verifier, not a private
key, measurement producer, signer service, or runtime startup integration. A
successful `CapacityQualified` value authenticates the supplied bytes and
their exact epoch; it does not establish measurement truth or authorize
deployment. Enforcing production evidence may bind the exact envelope digest
only after the deployment owner separately admits the producer and signer.

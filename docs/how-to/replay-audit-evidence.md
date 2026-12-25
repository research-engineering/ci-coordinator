# Replay Audit Evidence

Status: as-built CLI how-to

Last verified: 2026-12-25

## Outcome

Verify the complete PostgreSQL audit chain and then project all records, one
subject, or one event. This is the installed CI Coordinator audit replay CLI.

```text
ReportedValid(filter) => CompleteLedgerValid and FilterProjectionValid
```

Replay is read-only and performs no GitHub request. See
[Audit Replay](../architecture/modules/audit-replay.md) for the owned contract.

## Prepare

Install the locked environment, then supply the DSN through the environment so
it does not appear in the process argument list. The two TLS parameters have the same
meaning as in [Deploy The Container Artifact](deploy-container.md#2-migrate-with-the-migration-principal),
but `sslrootcert` is here a path on this host:

```sh
uv sync --project backend --frozen --all-groups
export CI_COORDINATOR_DATABASE_DSN='postgresql+psycopg://<runtime-role>:<password>@<host>:5432/<database>?sslmode=verify-full&sslrootcert=/absolute/path/database-ca.pem'
```

The database must already contain the admitted schema and runtime principal
grants.

## Replay

Replay the complete ledger:

```sh
uv run --project backend --frozen ci-coordinator-audit-replay --all
```

Replay one known subject:

```sh
uv run --project backend --frozen ci-coordinator-audit-replay \
  --subject 'dynamic-ci-plan:<plan-id>'
```

Replay one event:

```sh
uv run --project backend --frozen ci-coordinator-audit-replay \
  --audit-event-id 'audit_0123456789abcdef0123456789abcdef'
```

Exactly one filter is required. Unknown options, malformed ids, conflicting
filters, or missing database configuration produce one redacted error.

Use `--include-payload` only in an authorized diagnostic session:

```sh
uv run --project backend --frozen ci-coordinator-audit-replay \
  --subject 'dynamic-ci-plan:<plan-id>' --include-payload
```

Payloads can contain operational evidence that should not enter tickets or
unrestricted logs.

A plan payload names the policy epoch, the plan and the hashes of its inputs. It does
not contain the changed files, the dependency graph or the reason of an omission, so
this command cannot explain why a check was omitted. See the
[retained facts](../architecture/modules/audit-replay.md#1-owned-invariant).

## Interpret the Exit Status

| Status | Meaning                                  | Action                                                  |
|-------:|------------------------------------------|---------------------------------------------------------|
|      0 | Chain and selected projection are valid. | Retain the JSON receipt.                                |
|      2 | Configuration or storage failed.         | Restore dependency availability; do not infer validity. |
|      3 | No record matched.                       | Verify the subject or event identity; see also below.   |
|      4 | Ledger or replay result is invalid.      | Block admission and investigate.                        |

Filtering cannot hide an earlier corrupt record because full-chain validation
precedes projection. Persisted-record invariant failures, including malformed
rows in either read pass, return exit `4` with the redacted stderr code
`persisted_audit_invalid`. The same result is returned when the second pass does
not find the records that the first pass verified. Configuration and
unavailable-storage failures retain exit `2`.

A replay takes as long as its ledger needs. The first transaction freezes the
newest record, and each pass then reads up to it through successive transactions
of a few seconds. No transaction limit applies to a whole pass, and a waiting
migration can proceed between two transactions. If the database still ends an
operation at a limit, exit `2` has its own stderr code instead of
`configuration_or_storage_failure`:

| Code                                         | Meaning                                         | Action                                            |
|----------------------------------------------|-------------------------------------------------|---------------------------------------------------|
| `database_compatibility_transaction_timeout` | One short transaction outlived its limit.       | Look for a stalled database or host, then repeat. |
| `database_compatibility_fence_timeout`       | A migration or access change held the database. | Repeat after it finishes.                         |
| `database_query_cancelled`                   | The database cancelled one statement.           | Look for a slow database, then repeat.            |

None of these codes is evidence about the ledger. A repeated replay starts from
the first record again.

For a non-empty valid result, the CLI writes the second verified pass to an
owner-private temporary file and publishes it in fixed-size chunks only after
the complete JSON document closes. This keeps memory bounded by one replay page
plus one output chunk. Temporary storage is proportional to the selected output,
so capacity qualification must include its largest authorized replay.

Treat output as a receipt only when the process exits `0`, the complete stdout
parses as one JSON value, and its terminal fields are `ok=true` and
`status=valid`. Discard every stdout prefix from a non-zero run; an output-sink
failure can occur after publication begins and cannot be rolled back.

## Compare with a Retained Receipt

A ledger whose newest records are missing is still a valid shorter chain, so
exit `0` alone does not show that nothing was removed. Compare the ledger with
an earlier receipt to find this. Keep receipts outside the database, where its
administrators cannot change them.

The `ledger` object of every receipt names the newest record at that time:
`totalEvents` is its sequence and `lastEventHash` is its hash. Its event id is
`audit_` and the first 32 characters of that hash. Replay this record:

```sh
retained_hash='<ledger.lastEventHash of the retained receipt>'
uv run --project backend --frozen ci-coordinator-audit-replay \
  --audit-event-id "audit_$(printf '%.32s' "$retained_hash")"
```

- Exit `0`, and the event has `eventHash` equal to the retained `lastEventHash`
  and `sequence` equal to the retained `totalEvents`: the ledger still contains
  every record of the receipt unchanged, because each hash covers the previous
  one. This output is the next receipt.
- Exit `3`, or a different `eventHash` or `sequence`: the retained record is no
  longer in this ledger. Either the DSN selects another database, or records
  were removed or rewritten. Block admission and investigate.
- Exit `4`: the ledger is invalid, as described above.

This comparison covers only records up to the receipt, so retain a new receipt
regularly. A receipt is not signed and does not identify its database. A receipt
of an empty ledger has no `lastEventHash` and cannot be compared. The signed
checkpoint in [Audit Replay](../architecture/modules/audit-replay.md) is a
library contract; no installed command creates or verifies one.

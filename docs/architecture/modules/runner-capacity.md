# Runner Capacity Module Specification

Status: module specification

Last updated: 2026-09-05

## 1. Owned Invariant

Shard and parallelism decisions optimize declared CI economics without changing
the selected validation coverage. This module applies only to
`witness-shards`; `native-job-set` retains repository-owned job topology and
does not read runner capacity.

## 2. Public API

```text
bind_capacity_class_selectors(registry, workflow_inventory) -> CapacityClassSelector[]
project_runner_snapshot(selectors, repository_runners, groups, observed_at,
                        freshness_ttl_seconds) -> RunnerSnapshot | None
build_test_manifest(verified_plan_id, target_registry_hash, selected_witness_ids,
                    tests, catalog) -> TestManifest
manifest_fits_shard_bounds(manifest) -> bool
optimize_shards(manifest, snapshot?, history, now) -> ShardPlan
```

These functions are pure. The provider reads behind a snapshot belong to
`GitHubRunnerSnapshotProvider.capture(request, selectors)` in
`integrations/github/runner_capacity.py`.

## 3. Objective

```text
choose shard_count n minimizing:
  cpu_weight * expected_cpu_seconds(n)
+ wall_weight * expected_wall_time(n)
+ operator_weight * operational_complexity(n)

subject to:
  every selected test is assigned exactly once
  selected validation coverage is unchanged
  n <= policy.max_shards
  optimized n <= max(minimum shards for policy.max_items_per_shard,
                     free slots allocated to the profile)
  optimized max_parallel <= trusted positive free-slot evidence
  conservative max_parallel = 1
  expected_setup_overhead is bounded
```

The free-slot bound on `n` keeps every optional shard on a runner that was free.
More shards could pack two lanes slightly better, but the evidence is not a
reservation, and each extra shard adds setup work and one more required job. Only
the item bound may force more shards than free slots.

The optimizer runs on the service event loop. It compares candidates by their
durations and derives shard identities only for the issued plan; a manifest
derives its identity once, at construction.

## 4. Runner Snapshot

```text
RunnerSnapshot =
  observed_at
  source
  freshness_ttl_seconds
  canonical(capacity_class_id, free_slots)
```

The snapshot is evidence, not a reservation. The connected runtime projects
each witness-shard capacity class from its exact adapter workflow job to one
static `runs-on` selector, then reads complete bounded repository-runner,
repository-visible group, and group-membership inventories. It counts only
online, non-busy runners satisfying every admitted ASCII label and the optional
exact group.

The runtime reads this evidence only for a plan with a prepared production
authority, because no other plan can start selected shards. An unauthorized plan
with omissions still proves its target for reconciliation. A FullCI plan
requests neither authority, target nor runner evidence.

Every visible group is read, including workflow-restricted groups, because a
repository runner response alone does not expose that restriction. Restricted
groups are excluded. Conflicting identity labels reject the snapshot;
transient state from repeated observations is combined conservatively with
online-AND and busy-OR. Ambiguous group membership, provider denial, incomplete
pagination, or intersecting capacity-class pools withhold affected
optimization. The observation time is captured before the first provider read.

```text
RunnerFreeAt(t0) does not imply RunnerReservedAt(t1).

MultiPageObservation does not imply AtomicProviderSnapshot.

A future-dated snapshot is not fresh evidence and therefore selects the same
conservative path as a stale snapshot.
```

## 5. Failure Behavior

```text
StaleCapacitySnapshot => conservative shard plan
UnknownCapacity => conservative shard plan
MissingDurationHistory => conservative shard plan
InvalidTestManifest => FullCI-compatible execution, not omission
MissingTestManifest => target authority retained, selected shards unavailable
TestCount(profile) > maxShards * maxItemsPerShard
  => target authority retained, selected shards unavailable
UnexpectedInputException => diagnosed at the application boundary, selected execution withheld
```

The GitHub adapter reports provider failures and rejected bytes as missing
values. It does not catch other exceptions: a defect in the adapter must not
look like an unconfigured repository or a GitHub outage.

A selection above the shard bounds is ordinary repository growth, not a program
error. The application checks the bounds before it reads runners and reports
`capacity_manifest_exceeds_shard_bounds`; FullCI and its shadow evidence continue.
`optimize_shards` still rejects such a manifest, so no caller can cut tests to fit.

The complete repository test inventory is validated before projection. Tests
for known unselected witnesses are excluded; unknown witnesses, duplicate test
identities, and missing selected-witness coverage are invalid.

The GitHub adapter reads the manifest from the exact request `execution_sha`
through the Git commit, tree, and blob APIs. For a pull request this is the
merge commit that the selected jobs check out. Its manifest may name tests that
the base branch gained after the head branched; a manifest read at `head_sha`
would silently leave them out of every shard. The manifest path must resolve
directly to a regular `100644` or `100755` blob. Contents API dereferencing,
symlinks, submodules, special objects, mutable refs, and path substitution are
not admitted:

```text
ManifestBytes(executionSha, path)
and RegularBlob(executionSha, path)
  => CapacityEvidenceMayBeParsed

not RegularBlob(executionSha, path)
  => MissingTestManifest

ManifestPath in ChangedPaths(candidate)
  => FullCI
```

Equality of the head and executed manifests is not required, because a base
branch changes its manifest with every new test. A candidate that changes the
manifest itself selects FullCI: it could otherwise shorten its own test list.

This identity check does not prove test adequacy. It prevents a repository
symlink from moving the admitted inventory outside the diff-policy path that
owns manifest invalidation.

## 6. Proof Obligations

| Obligation                                       | Falsifier                                                                             |
|--------------------------------------------------|---------------------------------------------------------------------------------------|
| Capacity never reduces coverage.                 | Busy runners drop selected tests.                                                     |
| Tests are assigned exactly once.                 | Test omitted or duplicated without explicit replication policy.                       |
| More shards may be rejected.                     | Setup overhead makes high shard count cheaper by assumption only.                     |
| Unknown capacity is conservative.                | Missing snapshot increases shard count aggressively.                                  |
| Eligibility is exact within the admitted subset. | A missing label, restricted group, or unknown Unicode collation contributes capacity. |
| One runner is not double-counted.                | Overlapping capacity classes independently consume the same runner.                   |
| Freshness is not artificially extended.          | Snapshot time is captured after provider pagination.                                  |
| Manifest path identity is preserved.             | A symlink returns another file's bytes through the Contents API.                      |

## 7. Implementation Mapping

Current pure-core and conservative application files:

```text
ci_coordinator/runner_capacity/model.py
ci_coordinator/runner_capacity/manifest.py
ci_coordinator/runner_capacity/optimizer.py
ci_coordinator/runner_capacity/inputs.py
ci_coordinator/runner_capacity/evidence.py
ci_coordinator/runner_capacity/selector_binding.py
ci_coordinator/app/capacity_planning.py
ci_coordinator/repo_context/runner_selector.py
ci_coordinator/integrations/github/runner_capacity.py
ci_coordinator/integrations/github/runner_capacity_decoding.py
```

The GitHub integration implements the request-scoped provider under one total
deadline and fixed page, byte, group, runner, and occurrence bounds. Missing
organization runner-group permission, including an ambiguous `404`, returns
unknown rather than treating repository runner inventory as complete.

## 8. Acceptance Tests

- property test: every selected test assigned exactly once.
- full-inventory to selected-manifest round trip.
- unknown, duplicate, and missing selected-witness manifest rejection.
- capacity stale/unknown tests.
- static-selector, group-access, overlap, and provider-bound tests.
- cost counterexamples where more shards increase total cost.
- bounds tests for `max_shards`, `max_parallel`, and setup overhead.

# Shadow Mode Module Specification

Status: module specification

Date: 2026-07-13

## 1. Owned Invariant

Candidate omissions are measured against actual validation outcomes without
changing required validation behavior.

## 2. Public API

```text
record_and_compare(candidate, observation, *, profile_id, observed_at, recorder)
  -> ShadowComparison
compare_full_ci(candidate, observation) -> ShadowComparison
classify_unsafe_omission(comparison) -> UnsafeOmissionFinding | SafeObservation | None
list_records(profile_id, repository_id) -> RepositoryShadowEvidence
parse_rollout_evidence_profile(content) -> RolloutEvidenceProfile
evaluate_rollout_evidence(profile, repository_evidence, *, now) -> RolloutEvidenceAssessment
```

## 3. Required Shadow Record

```text
repo
event
base_sha
head_sha
config_epoch
policy_hash
diff_hash
graph_hash
baseline_plan
candidate_plan
coverage_relation
actual_full_ci_result
unsafe_candidate
```

`event` is the immutable source-decision identity within `repo`; it is not a
display label or an arrival timestamp. A durable evidence key is therefore:

```text
ShadowEvidenceKey = (profile_id, repo, event, surface)
```

The key intentionally excludes policy, graph, plan, and outcome values. A
replay with those same values is a duplicate; a replay with any different
semantic value is a conflict. Treating a changed plan or outcome as another
sample for the same source decision would let retries hide a contradiction or
inflate the evidence count.

A re-run of one commit is another event, because its run identity is part of the
event. It stays a separate record, but it repeats the same decision, so the
rollout evaluation in section 4 counts it only once.

Only terminal comparisons are retained as rollout evidence:

```text
Recordable(comparison) iff comparison.classification != unknown
```

`unknown` remains a fail-closed live outcome, but has no final FullCI fact to
retain. Persisting it as a blocked historical record would make a later
completed FullCI comparison permanently unusable without proving an unsafe
omission. `unsafe`, `unattributed_failure`, and `replay_mismatch` are terminal
blockers and are retained under their same immutable key; a later incompatible
write is a conflict, not an overwrite.

A red gate is a FullCI verdict only when a job other than the gate failed or timed
out, or when the gate itself failed after every other job had succeeded, been
skipped, or finished neutral. A run that was cancelled, or whose gate was
cancelled, timed out, or ended with an unknown conclusion without such a failure,
has no verdict. It stays `unknown` and nothing is retained, so a stopped attempt
cannot block a profile that a completed attempt satisfies.

GitHub reports a job stopped by its own `timeout-minutes` as `cancelled`, exactly
like a job that somebody cancelled. The reconciliation contract therefore keeps the
time limit of the jobs that the FullCI run executes:

```text
TimedOut(job) :=
  job.conclusion = timed_out
  or (job.conclusion = cancelled
      and job.had_runner
      and job.completed_at - job.started_at >= Limit(job))
```

`Limit(job)` is the literal `timeout-minutes`, or GitHub's default of 360 minutes. A
job without a static `name` is compared with the shortest limit of such jobs. A
dynamic limit or a reusable-workflow call hides the limit, and then the shortest
whole limit, one minute, is used: nobody can tell whether such a job hung, so a
cancelled run of that workflow can block the profile, but the cancelled job never
proves an unsafe omission. A cancellation whose cleanup ends after the limit also
counts as timed out.

The rule needs the gate result before the
[reconciliation deadline](reconciliation.md#4-durable-convergence-state-machine).
The shipped deadline covers a job that hangs until the default limit. A run that ends
later is `reconciliation_timed_out`: it leaves no record, although an omitted check
may have hung in it.

One red FullCI gate is not evidence about every omission. For an omitted surface
`s` the reconciliation contract names `OwnJobs(s)`: the jobs of the observed
workflow that execute `s` and that the candidate plan would not run. Only their
results decide the surface. A named own job has a static provider name. It is
`unclear` when it was cancelled after at least one minute and its limit is dynamic;
every other conclusion of such a job counts like that of any named job:

| FullCI run | Own jobs                                                                   | Retained comparison            |
|------------|----------------------------------------------------------------------------|--------------------------------|
| green      | every named own job succeeded                                              | `safe`                         |
| red        | one named own job failed or timed out                                      | `unsafe`                       |
| red        | none of them did, and one own job is unnamed, not found by name, or unclear | `unattributed_failure`         |
| red        | all found by name, none failed, timed out, or is unclear                   | none; the omission is unproved |

The observed gate measures only its own workflow. An omission with any own job in
another registered workflow is not part of the contract, so neither a green nor a
red gate says anything about it. If the workflow measures none of the planned
omissions, the FullCI run is not registered.

`unattributed_failure` covers matrix jobs, reusable-workflow calls, jobs without a
static name, cancelled jobs with a dynamic time limit, sharded targets whose fallback
is one job, and contracts retained before job names were part of the contract. It
says only that FullCI failed and nobody can tell whether the omission would have
hidden it. It blocks the profile exactly like `unsafe`, but never increments the
unsafe-omission counter. A red run adds no `safe` record, even for an own job that
passed.

`ci-shadow-evidence-record/v3` admits only this added outcome. Every other record
keeps its exact `ci-shadow-evidence-record/v2` bytes and stays readable.

## 4. Gate Before Enforcement

```text
EnforcementGate :=
  ProductRequirementsAdmitted
  and NativeWitnessesPassedAtArtifact
  and ShadowRolloutProfileSatisfied
  and ProviderIntegrationBoundToArtifact
  and RollbackExercisePassed
  and StableFullCIFailoverProven
```

The conjunction is indivisible: local proof cannot substitute for provider,
rollback, or failover evidence. `ShadowRolloutProfileSatisfied` requires the
precommitted profile identity, positive per-surface sample counts, observation
duration, and evidence freshness owned by this module.

The evaluation covers exactly one repository, named by its numeric provider
identity, and the assessment states which one. One process serves many repositories
under one profile identity, and a surface name is local to its repository, so
records of another repository neither satisfy nor block the evaluated one:

```text
Evidence(profile, repository_id) =
  {record | record.profile_id = profile.profile_id
            and Subject(record.event).repository_id = repository_id}
```

The `repo` text of a record is only its name at that time. A rename keeps the
evidence, and a repository that takes over the old name inherits none.

The evaluation counts decisions, not workflow runs:

```text
Decision(record) = (base_sha, head_sha, candidate_plan)
```

Safe records with the same decision count as one, at the time of the first of
them. Running one commit again therefore adds nothing to the count, the observed
duration, or the freshness. A non-safe record always blocks, whatever the other
runs of its commit show. `evaluatorVersion` is part of the profile identity;
version 2 introduced both rules, so a profile identity computed for version 1 needs
a new identity and a new window.

For each enabled surface `s`, the rollout profile owns positive values
`minimumComparisonCount(s)`, `minimumObservationSeconds(s)`, and
`maximumEvidenceAgeSeconds(s)`. Evidence is sufficient iff it has the same
profile and repository identity, contains no non-safe comparison for `s`, has
at least the required count of distinct safe decisions, spans the required
duration, and its newest one is not older than the maximum age. Evidence from
another profile or repository never contributes to the count. This makes a
zero-traffic window and a post-hoc threshold change insufficient by
construction.

Record construction, durable encoding and evaluation require an exact datetime
with both a timezone and a defined UTC offset. A timezone object alone does not
establish awareness. Invalid time is rejected before recording or evaluating
even an empty evidence set. Equivalent fixed-offset instants preserve evidence
identity, decisions and the existing microsecond UTC encoding; observation time
does not become a new semantic-key component.

The runtime receives the lowercase SHA-256 `profile_id` of that precommitted
profile as immutable process wiring before observations begin. The id is the hash of
the canonical profile document, not of its file, so
`ci-coordinator-shadow-evidence profile-id` must compute it. The runtime stores the id
in every candidate reconciliation contract and every durable evidence key.
`config_epoch` remains a separate replay fact and must never substitute for the
rollout profile id:

```text
Evidence.profile_id = PrecommittedProfile.profile_id
and Evidence.config_epoch = ActivePolicy.epoch_id

Evidence.profile_id = Evidence.config_epoch => invalid unless equality is
independently established by the profile owner
```

The assessment has two consumers. `ci-coordinator-shadow-evidence evaluate` prints it
for one repository together with every retained non-safe record; it only reads. It reports
success only when no such record exists, also for a surface that the profile does not name.
The [production cutover](../cross-cutting/production-admission.md#2-external-evidence-predicate)
does not evaluate the profile, whose thresholds the runtime does not know. It rejects
staging and activation while a non-safe record of an omittable surface exists under the
profile identity of the receipt.

## 5. Failure Behavior

```text
MissingFullCiObservation => shadow unknown
ReplayMismatch => block enforcement
UnsafeOmissionCandidate => block enforcement for that surface
UnattributedFullCiFailure => block enforcement for that surface; no unsafe claim
StaleConfigEpoch => ignore or classify separately
```

`ReplayMismatch` compares a candidate with an observation that has its own source. The
runtime has no such source: its projector copies every replay field of the observation
from the reconciliation contract and decides both results once. The fields are therefore
equal by construction, and a live round never yields `replay_mismatch` or a retained
`unknown`. No metric or alert may present their absence as evidence, so `/metrics` has
no zero series for these two results. The real checks are elsewhere:

- reconciliation admits provider jobs only for the run, attempt and head SHA of the
  subject before the projection;
- the store rejects a record that contradicts the retained one under the same key and
  rolls the result back. That round fails:
  `ci_coordinator_reconciliation_rounds_total{result="failed"}` increases, a
  `reconciliation_round` diagnostic names `PersistenceInvariantViolation`, and a running
  replica is not ready until its next round. The subject stays leased, so the next
  rounds succeed. The failure returns after each lease until the deadline, when the
  subject ends as `reconciliation_timed_out` without a new record. No alert reports one
  such contradiction at the usual interval, because `CIReconciliationUnhealthy` needs
  five minutes without a healthy round. An unsafe omission is counted before the store
  decides, so `CIUnsafeOmissionObserved` reports it even when its record is rejected;
- [audit replay](audit-replay.md) detects a changed ledger, which
  `CIAuditLedgerIntegrityFailure` reports.

## 6. Proof Obligations

| Obligation                             | Falsifier                                  |
|----------------------------------------|--------------------------------------------|
| Shadow mode does not skip real checks. | Candidate omission alters workflow matrix. |
| Unsafe candidate blocks enforcement.   | Known unsafe surface is enabled.           |
| Missing evidence is unknown.           | Missing FullCI is counted as safe.         |
| Unsafe means its own job failed.       | An unrelated red job marks it unsafe.      |
| A job stopped by its limit has failed. | A hang until the default limit is lost.    |
| Safe means its own workflow was seen.  | Another workflow's green gate counts.      |
| A sample is a new decision.            | A re-run of one commit adds a sample.      |
| Evidence covers its own repository.    | Another repository satisfies the profile.  |
| Shadow record is replayable.           | Candidate lacks policy or graph hash.      |

## 7. Implementation Mapping

Target files:

```text
ci_coordinator/shadow_mode/candidate.py
ci_coordinator/shadow_mode/comparator.py
ci_coordinator/shadow_mode/unsafe_omission.py
ci_coordinator/shadow_mode/metrics.py
ci_coordinator/shadow_mode/rollout_evidence.py
ci_coordinator/shadow_mode/use_cases.py
ci_coordinator/shadow_evidence_cli/__init__.py
```

## 8. Acceptance Tests

- safe and unsafe omission fixtures.
- missing FullCI evidence tests.
- own-job, unrelated-job, and unattributable FullCI failure tests.
- cancelled, timed-out, and unknown gate tests with and without a real failure.
- tests of a `cancelled` job just below and at its own time limit.
- tests of a failed, a passed, and a cancelled own job with a dynamic time limit.
- replay mismatch enforcement-blocking tests.
- stage and activation rejection for a retained blocker of an omittable surface, with
  safe, foreign-repository, foreign-profile and non-omittable records as controls, and a
  begin that succeeds while the blocker exists.
- non-mutating shadow execution tests.
- exact shadow-evidence replay, semantic conflict, and timestamp non-inflation
  tests over a real PostgreSQL restart.
- runtime registration test proving persisted evidence uses the configured
  rollout-profile identity rather than the active config epoch identity.

# Run a Non-Authoritative Shadow Pilot

Status: current exploratory procedure

Last verified: 2026-07-29

## Outcome and Boundary

Exercise candidate planning, FullCI fallback, provider observation, and durable
shadow projection without omitting native validation.

**Current limit:** no supported command can activate a policy with a `dynamicCi`
section. Review and activation accept only the generated workflow proposal,
which sets `dynamicCi` to `null`, and rollback to an unproven policy is refused.
Reviewing a registered custom policy is open work under
[CI-018](../../ROADMAP.md). Until it is delivered, every plan request returns
signed FullCI and no candidate or shadow comparison is recorded. Use this
procedure now only for identity, signing, provider wiring and fallback. Do not
change the active policy in the database.

The adopted target-workflow contract binds the candidate and its FullCI or
selected static jobs to one authenticated workflow run id and attempt. This
procedure can
therefore produce same-run shadow evidence when the installed target artifacts
and provider observations satisfy that exact identity. It remains
non-authoritative until the deployment, fallback, rollback, stable-gate,
duration, sample, and owner predicates are also proven.

```text
ExploratoryShadow := CandidateComputed and NativeCIUnchanged and EvidenceRetained
AdmittedSameRunShadow := ExploratoryShadow and ExactRunAttemptObserved

ExploratoryShadow does not imply EnforcementReady
```

The evidence gate is owned by [Shadow Mode](../architecture/modules/shadow-mode.md)
and [Production Admission](../architecture/cross-cutting/production-admission.md).

## Preconditions

- an immutable coordinator artifact running in `non_enforcing` mode;
- admitted PostgreSQL schema and runtime principal;
- GitHub App, webhook, OIDC, signing, and operator settings scoped to a sandbox
  repository;
- an unchanged native Full Check with its existing required status;
- named repository, platform, and rollback owners;
- a frozen inventory of triggers, jobs, check identities, credentials, runner
  profiles, services, and fallback commands.

Select the first real pilot only after explicit repository-owner consent and
fresh scope admission. The [three-pilot assessment](../adoption/three-repository-assessment.md)
contains synthetic archetypes, not inherited authorization or executed runs.
Changing pilot order does not change any admission predicate.

## 1. Precommit the Evidence Profile

Commit a reviewed profile document before the first observation. A surface is the
obligation id of a check that the policy may omit; name every one of them:

```json
{
  "schemaVersion": "ci-shadow-rollout-evidence-profile/v1",
  "evaluatorVersion": "ci-shadow-rollout-evidence-evaluator/v2",
  "requirements": [
    {
      "surface": "backend-tests",
      "minimumComparisonCount": 50,
      "minimumObservationSeconds": 1209600,
      "maximumEvidenceAgeSeconds": 259200
    }
  ]
}
```

The numbers are an illustration, not a recommendation. Record the pilot repositories
and the immutable coordinator artifact in the same reviewed change; they are not part of
the document. A re-run of the same commit and plan does not add a safe comparison or
extend the observation window.

Compute the identity with the installed command and give it to the service:

```sh
uv run --project backend --frozen ci-coordinator-shadow-evidence \
  profile-id --profile profile.json
export CI_COORDINATOR_SHADOW_ROLLOUT_PROFILE_ID='<profileId from the output>'
```

Do not hash the file yourself: the identity covers the canonical document, so the
digest of the file is another value, and the records stored under it can never satisfy
the profile. The runtime stores this identity, not the profile contents. Changing
thresholds requires a new identity and a new evidence window. An unchanged document
keeps its identity and its retained records, so change at least one number, for example
one comparison more, when you open a new window after a blocker.

## 2. Prepare the Policy

Keep provider enforcement unchanged. Review and activate the generated proposal
with [Review And Activate A Workflow Proposal](review-workflow-proposal.md). It
has no `dynamicCi` section, so it cannot produce candidate plans.

A repository-specific policy with `dynamicCi`, prepared from the frozen
inventory, can be validated and registered with
[Manage Repository Policy Epochs](manage-repository-policy.md). Its activation
waits for [CI-018](../../ROADMAP.md): the service answers `409` with
`attestation_invalid`, and rollback to it answers `409` with `coverage_unproven`.

An active policy yields a candidate with an omission only when it has all of these
settings in `dynamicCi`:

- `planningEnabled: true`;
- an obligation with `omitAllowed: false` whose responsibility paths contain
  `.ci-coordinator/dependency-graph.v1.json`; its job
  [checks the dependency graph](../bootstrap-workflow-contract.md#3-revision-separation);
- at least one other obligation with `omitAllowed: true`.

`config.example.yaml` does not qualify: its only obligation is always required.
The rule mode `observe` does not replace these settings.

Stop when any workflow identity, credential profile, runner class, dependency
graph fact, or required check is unknown. Unknown evidence must resolve to
FullCI, not an optimistic default.

## 3. Add Target Wiring Without Removing Full Validation

Use [Universal Workflow Adoption](../features/universal-workflow-adoption.md)
and, for generated witness shards, the
[Bootstrap Workflow Contract](../bootstrap-workflow-contract.md) as inputs to a
repository-owned change. Prefer an in-place `native-job-set` adapter when the
existing workflow already has stable static jobs and an aggregate gate. Bind
the exact repository, installation, OIDC audience, signing key, plan URL,
execution registry, and FullCI route. Admit the workflow by path in
`CI_COORDINATOR_OIDC_ALLOWED_WORKFLOW_PATHS`: an exact
[workflow-ref allowlist](../architecture/modules/runtime-settings.md#3-public-api)
rejects pull request and merge group runs, because each has its own ref.

Do not add path filters, remove native triggers, change required checks, or
grant the coordinator publication authority. Provider wiring requires a
repository or platform administrator.

## 4. Exercise the Failure Matrix

For pull request, push, and merge group when enabled, exercise:

- valid OIDC and signed FullCI fallback;
- missing or unreachable coordinator URL;
- timeout, malformed response, invalid signature, wrong key id, and expired
  envelope;
- GitHub App or JWKS unavailability;
- stale policy, graph, workflow, or runner evidence;
- replayed request and conflicting request identity.

Every case must leave native validation unchanged. A failure that becomes a
green optimized result invalidates the pilot.

A manual run (`workflow_dispatch`) never requests a plan. Check only that it
completes FullCI and the aggregate gate.

## 5. Observe Through Metrics And Durable Read Models

Use current endpoints. Provision the protected metrics header file as
described in [Operate Production Observability](operate-production-observability.md#verify-the-signal-path);
it contains the deployment-owned bearer and must remain outside source and
shell history. A connected metrics request without it is unauthorized:

```sh
curl --fail-with-body "${COORDINATOR_URL}/healthz"
curl --include "${COORDINATOR_URL}/readyz"
curl --fail-with-body --header @/run/secrets/ci-coordinator-metrics-header \
  "${COORDINATOR_URL}/metrics"
```

Once a policy with `dynamicCi` is active, first prove that the pilot collects evidence.
After a successful FullCI run for a change that the candidate only partly selects,
`ci_coordinator_shadow_comparisons_total` must grow. If it does not, stop the
observation window. `ci_coordinator_planner_omissions_total` at zero means that no
admitted candidate omits a check: read `ci_coordinator_planner_fallbacks_total` and
`ci_coordinator_full_ci_fallbacks_total` by reason, and check the settings in section 2.

Inspect `ci_coordinator_shadow_comparisons_total` and
`ci_coordinator_shadow_unsafe_omissions_total`. A red FullCI run is not by itself
an unsafe omission: only a failed job that executes the omitted check is. The
`unattributed_failure` result means that a run failed and no uniquely named job
identifies the omitted check. Give every omittable check its own job with a static
`name` and no matrix before the observation window, or such a run blocks the profile.
GitHub shows a job that reached its `timeout-minutes` as `cancelled`; it counts as a
failed job, while a job that somebody cancelled earlier adds no comparison. When the
limit is an expression, the two cannot be told apart and a cancelled run blocks the
profile too, so give these jobs a literal limit.

A run is followed for seven hours after its plan request. That is enough for a job
that hangs until GitHub's default limit of six hours when its start, cleanup, and gate
together take less than about fifty minutes. Declare a shorter `timeout-minutes` for a
check that starts later, and none above 360. A run whose gate reports after the seven
hours ends as `reconciliation_timed_out`. It adds no comparison, safe or unsafe, and
does not block the profile, although an omitted check may have failed or hung in it.
Treat every run with this finding as a missing observation: open the provider run and
settle the cause before you count later runs toward the observation window, and abort
when an omitted check failed or hung.

Use the authenticated repository workbench for bounded plan, reconciliation, override,
epoch, audit, and replay projections. It shows a run with an unsafe omission only as
failed; [step 6](#6-evaluate-the-evidence-of-one-repository) names the check. Both
shadow counters stay at zero until a policy with `dynamicCi` can be activated; zero is
not evidence of safe omission.

Also inspect `ci_coordinator_reconciliation_rounds_total{result="failed"}`. No alert
reports a single failed round. When the counter increases, read the `exceptionType` of
the `unexpected_failure` event with the stage `reconciliation_round`.
`PersistenceInvariantViolation` means that retained state is invalid or contradicts the
new result, for example a shadow record of the same run with another plan. Preserve the
database and settle the cause before you count later runs.

Validate the complete durable audit ledger when the investigation requires it:

```sh
uv run --project backend --frozen ci-coordinator-audit-replay --all
```

The service registry is process-local while the deployment-owned Prometheus
time series is external. Preserve provider run URLs and pilot receipts
separately; neither metrics nor the bounded workbench prove complete historical
sample retention.

## 6. Evaluate the Evidence of One Repository

Run this command before a signer attests the shadow window, before you stage a receipt,
and after every `CIUnsafeOmissionObserved` alert. It uses the service database
credential from `CI_COORDINATOR_DATABASE_DSN` and only reads:

```sh
uv run --project backend --frozen ci-coordinator-shadow-evidence \
  evaluate --profile profile.json --repository-id 200
```

The repository is its numeric GitHub id, because a rename changes the name but not the
evidence. `surfaces` holds the state, the counts and the observed duration of every
profile surface. `blockingRecords` holds every retained record of this repository and
profile that is not safe, including a record of a check that the profile does not name.
To open the provider run, find its `reconciliationSubjectId` in the workbench or its
`headSha` in GitHub.

| Status | Meaning                                                      | Action                                                                   |
|-------:|--------------------------------------------------------------|--------------------------------------------------------------------------|
|      0 | Every surface is `satisfied` and nothing blocks.             | Retain the report; it is one input of the signer, not an approval.       |
|      2 | Arguments, profile, configuration or storage was refused.    | Correct the input or restore the dependency; do not infer missing data.  |
|      3 | A surface is not `satisfied` or a blocking record exists.    | Abort when `blockingRecords` is not empty, else continue the window.     |
|      4 | A retained record failed verification.                       | Block admission and investigate the database.                            |

The report member `satisfied` is `true` only with status `0`. A blocking record of a check
that the profile does not name gives status `3` too, although every surface in `surfaces`
is `satisfied`. The command does not read the active policy, so it also counts a check that
the policy no longer lets a plan omit.

A blocking record cannot be removed. The coordinator itself also refuses to stage and to
activate a receipt of this profile while such a record exists for a check that the active
policy may omit; see
[Stage And Activate Production Authority](stage-and-activate-production-authority.md#handle-retries-and-rejections).

## 7. Close or Abort

Abort on any unsafe omission, unattributed FullCI failure, audit ledger that fails
verification, reconciliation that stays unhealthy or has an unexplained failed round,
missing expected signal, identity ambiguity, stale evidence, unavailable fallback, or
provider drift.
Remove coordinator routing without reconstructing the FullCI path.

Check the native required checks in GitHub yourself to detect a missing or failed
expected signal. The coordinator stores the policy's rules, expected signals and
time windows but does not evaluate them yet, so it reports no such event. That
evaluation is open work under [CI-073](../../ROADMAP.md).

Treat the pilot as production-admission evidence only when the evaluation of every
pilot repository exits with `0`, the workbench and durable replay confirm exact
run-attempt identity, and the external owner also provides fallback-chaos,
stable-gate, rollback, non-vacuous observation-window, and approval evidence. Local
counters or an unscoped provider URL are not a substitute for those predicates.

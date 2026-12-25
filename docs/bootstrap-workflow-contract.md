# Bootstrap Workflow Contract

Status: normative adoption fixture contract

Date: 2026-09-05

## 1. Purpose

`Dynamic CI Bootstrap` is the single stable GitHub required check that selects
either a signed, statically authorized witness execution or the complete
repository-owned FullCI path.

The adoption fixture consists of:

```text
fixtures/target-repository/.github/workflows/ci-coordinator-bootstrap.yml
fixtures/target-repository/.ci-coordinator/ci-coordinator.cjs
fixtures/target-repository/.ci-coordinator/execution-registry.v1.json
fixtures/target-repository/.ci-coordinator/plan-trust-root.v1.json
fixtures/target-repository/.ci-coordinator/run
```

The last path is a required target-owned executable and is intentionally not
implemented by this repository fixture.

## 2. Formal Contract

Let:

- `E` be an Ed25519-valid, unexpired envelope bound to the current repository,
  event, ref, run, attempt, and OIDC workflow identity;
- `R@workflowSha` be the canonical target execution registry loaded from the
  authenticated workflow revision;
- `C` be the complete configured validation catalog admitted by the coordinator
  before issuance;
- `S` be a selected execution whose `targetRegistryHash = H(R)`;
- `StaticJob(p)` be the reviewed workflow job named by the registry binding for
  execution profile `p`;
- `PlanJob(R)` be the one registry-bound routing job directly required by every
  registered execution job;
- `PlanRequestJob(R)` be the one registry-bound immutable external reusable
  workflow call that is the sole holder of OIDC minting authority;
- `FullCI(R)` be the target-owned complete validation route: the one
  registry-bound fallback job for witness shards, or every registered
  execution job for native execution.

```text
SelectedAdmitted(E, R) :=
  ValidEnvelope(E)
  and E.execution.mode = "selected"
  and E.verifiedPlanId = E.planId = E.execution.verifiedPlanId
  and E.productionAdmissionReceiptId matches ^production_admission_[0-9a-f]{32}$
  and E.fallbackReason = null
  and E.execution.targetRegistryHash = H(R)
  and ExactGitObjectAdapterSnapshot(R@workflowSha)
  and ExactGeneratedControlPlane(R@workflowSha)
  and ExactCompleteNeeds(R@workflowSha)
  and needs(PlanJob(R)) = {PlanRequestJob(R)}
  and ExactTrustedPlanRequester(
        R.planRequestWorkflowRef,
        E.authenticatedRun.jobWorkflowRef,
        E.authenticatedRun.jobWorkflowSha)
  and OidcAuthority(PlanRequestJob(R))
  and not OidcAuthority(PlanJob(R))
  and forall job in R.executionJobs: PlanJob(R) in job.needs
  and forall profile in E.execution.profiles:
        ExactComponentBinding(profile, R)
        and StaticJob(profile.id) exists
  and exactly one:
        E.execution.executionKind = "witness-shards"
        and ExactShardCoverage(E.execution)
        and forall shard: DerivedProviderSignal(shard)
      or
        E.execution.executionKind = "native-job-set"
        and NonEmptyCanonicalStaticJobSelection(E.execution, R)
        and SelectedJobs(E.execution)
              = TransitiveDependencyClosure(E.execution.profiles, R)
        and NoShardMatrix(E.execution)
  and RequiredJobs(R) subset SelectedJobs(E.execution)
  and BoundedDownloadAndStableRead(E)
  and Utf16Bytes(AllPlanJobOutputs(E)) <= SafeProviderOutputBudget
  and forall shard: Utf8Bytes(ShardDocument(shard)) <= SafeProcessValueBudget

FallbackAdmitted(E) :=
  ValidEnvelope(E)
  and E.execution.mode = "full-ci"
  and E.verifiedPlanId = null
  and E.productionAdmissionReceiptId = null
  and E.verifierVersion = null
  and E.fallbackReason = E.execution.reason != null

CoordinatorSelectedIssuanceAdmitted(E, R, C) :=
  SelectedAdmitted(E, R)
  and ids(R.profiles) = ids(C.executionProfiles)
```

Execution law:

```text
SelectedAdmitted(E, R) and kind = witness-shards
  => run only StaticJob(profile) with signed shard IDs
SelectedAdmitted(E, R) and kind = native-job-set
  => run exactly TransitiveDependencyClosure(selected profile jobs, R)
FallbackAdmitted(E) and kind = witness-shards
  => run exactly R.fallbackJobId, whose needs = {PlanJob(R)}
FallbackAdmitted(E) and kind = native-job-set
  => R.fallbackJobId = null and run every registered native execution job
PlanJob ended without a usable plan, including by its own timeout => FullCI
RunCancelled => no execution or FullCI job starts or continues
Unavailable(Coordinator or OIDC or key or registry) => FullCI
Invalid(E or R or selected closure) => FullCI
StaticJobSetMismatch => FullCI
NonRegularOrMismatchedAdapterBlob => FullCI
InvalidGeneratedControlPlane => FullCI
MissingRequiredJob => FullCI
ProviderOutputBudgetExceeded => FullCI
ProcessValueBudgetExceeded => FullCI
Missing(.ci-coordinator/run) => failure
```

Execution and FullCI jobs therefore use `!cancelled()`. With `always()` they
would also start after a failed plan job, but GitHub does not stop a job whose
condition stays true when the run is cancelled. Only the aggregate gate uses
`always()`. It fails while a required job is unfinished; a run cancelled after
every required job succeeded keeps its result.

No plan field can supply a command, executable path, argument vector, action,
workflow reference, runner label, permission, credential, fixture, or service.

The [typed envelope verification contract](architecture/modules/plan-issuance.md#typed-envelope-verification)
binds the Python helper's independent key identity and target-compatible temporal
projection. It does not replace this target's raw-wire, trust-root, run or execution
gates. The existing JavaScript admission language and 300-second skew remain
unchanged; the helper retains its additional original Python lifetime conjunct.

The generated gate validator admits exactly one terminal route:

```text
SelectedGreen :=
  PlanSucceeded
  and PlanValid
  and not Fallback
  and PlanJob.runAttempt = Gate.runAttempt
  and SelectedJobs is non-empty
  and forall static job:
        result = success iff job is selected
        result = skipped iff job is not selected
  and exactly one:
        executionKind = "witness-shards"
        and FullCI.result = skipped
      or
        executionKind = "native-job-set"
        and NoSeparateFullCIResult

FallbackGreen :=
  not (PlanSucceeded and PlanValid and not Fallback)
  and SelectedJobs is empty
  and exactly one:
        executionKind = "witness-shards"
        and forall static job: result = skipped
        and FullCI.result = success
      or
        executionKind = "native-job-set"
        and forall static job: result = success
        and NoSeparateFullCIResult

GateGreen := exactly_one(SelectedGreen, FallbackGreen)
```

GitHub keeps the outputs of a successful plan job when only failed jobs or one
job run again. The plan job therefore publishes its own run attempt, and the
gate compares it with the current one. A selected plan from an earlier attempt
fails the gate, because its expiry, policy and omission authority were not
checked again; `Re-run all jobs` requests a new plan. A partial re-run of
FullCI stays valid, because FullCI does not depend on plan authority.

## 3. Revision Separation

The repository revisions have different owners:

```text
workflowSha  -> workflow, control bundle, plan trust root, and target execution registry authority
headSha      -> code diff and dependency graph subject
executionSha -> tree the jobs check out, and therefore the test manifest and an equal dependency graph
```

The credential-free invocation classifier first compares caller and
defining-job workflow refs exactly. The immutable platform request job performs
OIDC and the plan HTTP exchange without checking out target bytes only when
that comparison admits a direct invocation. The dependent unprivileged plan job checks
out `job.workflow_sha`, consumes bounded plan chunks, and validates the
registry and trust root. The coordinator
loads the registry, every top-level workflow, the complete local
reusable-workflow closure, and the generated control bundle through the
exact Git commit/tree/blob chain at `workflow_sha`; it loads the test manifest
from `execution_sha`, so a shard list always matches the tests of the tree it
runs on. A diff that changes the manifest or the dependency graph selects
FullCI. Therefore a pull request cannot obtain new adapter authority merely by
changing hot policy or target test data.

A target that allows any omission also owns one check of its dependency graph.
The policy declares it as an obligation with `omitAllowed: false` whose
responsibility paths contain `.ci-coordinator/dependency-graph.v1.json`
literally. Its job checks out `execution_sha`, rebuilds the graph from the
sources of that tree with the target's own generator, and fails unless the
result has the same bytes as the committed file. A change that adds a dependency
must therefore commit the rebuilt graph, which selects FullCI for that change.
The coordinator verifies that the obligation exists and is selected; it cannot
verify what the job does. Without the obligation every check stays selected.
`invalidatesWhenChanged` does not replace the check, because it compares only the
current diff.

Every adapter member must be a regular Git blob whose recomputed SHA-256 equals
the registry binding. Registry self-description alone is not proof. The
workflow-list endpoint is not used on this path because its mutable
default-branch view cannot strengthen an immutable-revision proof.

## 4. Static Jobs And Signals

The fixture contains two example profile jobs:

```text
profileId: python-linux
workflowPath: .github/workflows/ci-coordinator-bootstrap.yml
jobId: selected-python-linux

profileId: python-postgres
workflowPath: .github/workflows/ci-coordinator-bootstrap.yml
jobId: selected-python-postgres
```

Their runners, permissions, credentials, fixtures, and services are static YAML.
Only the signed shard documents enter their profile-specific matrices. The
visible job name is the derived `providerSignal.jobName`, allowing
reconciliation to observe the exact same run and attempt.

`selected-python-postgres` adds one PostgreSQL service container with
throwaway credentials. Its steps run directly on the runner, where the service
name does not resolve, so the job publishes port 5432 and connects to
`127.0.0.1`. Use the service name only when the job itself runs in a container.

For more than one profile, the target workflow adds one static selected job per
registry binding. The validator emits canonical maps keyed by those static job
ids plus the exact selected-job set. Every static job selects only its own
matrix entry, and the aggregator admits exactly the selected jobs. A target
cannot combine profiles with different static authority in one dynamic job.

The internal FullCI job has the stable diagnostic name:

```text
ci/full-ci/ed96dc58121d215d5431
```

That diagnostic name is not reconciliation authority. `Dynamic CI Bootstrap`
is the aggregate provider signal for FullCI and native-job-set execution, and
remains the sole branch-protection gate. Selected witness-shard jobs provide
additional reconciliation evidence but are not independently configured
required checks. A native adapter uses the same gate validator but runs every
registered static execution job during fallback; replacing those jobs with the
fixture's monolithic FullCI entrypoint is not semantics-preserving by default.

## 5. Required Properties

The fixture must:

1. run on `pull_request`, `push`, `merge_group`, and manual dispatch without path filters;
   request a selected plan only for direct dynamic events after exact non-empty
   equality between caller and defining-job workflow refs, while manual or
   same-repository reusable invocation reaches native FullCI;
   the `pull_request` activity types include `edited`, because a changed base
   branch changes the plan subject without changing the head commit and is not
   one of the provider's default types;
2. avoid `pull_request_target`, repository secrets, and write permissions;
3. grant `id-token: write` only to an exact full-SHA platform reusable workflow
   job that executes no target-controlled bytes;
4. pin third-party actions to immutable commit SHAs;
5. bound OIDC and coordinator response bytes while downloading, bound stable
   local-file reads before allocation, and bound plan validation, selected
   execution, and FullCI time;
6. use the immutable platform requester as the sole OIDC and plan HTTP
   implementation, bind the OIDC audience to the exact HTTPS plan URL, and
   convert every post-resolution unavailable, non-successful, malformed, or
   oversized response to local FullCI;
7. serialize request JSON structurally rather than by shell interpolation;
8. validate exact envelope and payload shapes before selected execution;
9. validate a bounded canonical repository-local Ed25519 trust root,
   `targetRegistryHash`, static profile components, shard closure, and every
   `providerSignal`;
10. invoke only `.ci-coordinator/run witness` or `.ci-coordinator/run full-ci`;
11. execute FullCI for every unavailable, malformed, stale, mismatched, or unsupported state;
12. end in one always-run aggregator named `Dynamic CI Bootstrap`;
13. call the generated registry-bound gate validator and accept only when
    exactly one execution path succeeded and the other was skipped;
14. reject selected execution before writing outputs when the complete UTF-16
    plan-job output exceeds the conservative provider transport budget;
15. require an exact registry-to-static-job set and support every selected
    execution profile through its own statically authorized matrix job;
16. require every registry-declared mandatory job in selected execution;
17. accept selected execution only from coordinator issuance that proved exact
    equality between registry and configured validation-catalog profile sets.
    The target independently verifies the signed envelope and exact registry
    hash; it does not claim to receive or re-evaluate the complete catalog;
18. match one generated normalized classifier/request/plan/gate safety
   projection; every workflow
   in the reachable local closure declares no workflow ambient
   environment/defaults and no job-level or step-level `continue-on-error`.
19. bind `planRequestJobId` and `planRequestWorkflowRef` in the target registry,
    require exact `job_workflow_ref` and `job_workflow_sha` equality, and carry
    plan bytes only through bounded canonical chunks that target validation
    treats as data.
20. require the fixed classifier to have no permissions, checkout, network
    command, or dependency; require the requester to depend exactly on it; and
    reject empty, case-different, or unequal caller/defining workflow refs.
21. bind plan and gate checkout and validation to `job.workflow_ref` and
    `job.workflow_sha`; reusable caller identity cannot replace the workflow
    file that defines those jobs.
22. install only Node.js in the plan and gate jobs with
    `package-manager-cache: false`. The default of the setup action reads the
    target `package.json` and enables an npm cache there, which fails without a
    root lock file and otherwise saves an empty cache under the target's key.

## 6. Control Runtime Decision

The trust-edge control sources remain CommonJS because the hosted runner already
provides Node.js, whose standard library supplies Ed25519 verification and the
same JSON number serialization used by the signing contract. Replacing it with
Python would require either installing a cryptographic dependency before trust
is established or maintaining a second canonical-number implementation.

Bounded I/O and canonicalization, envelope and run binding, execution
projection, plan transport, and gate validation remain separate source modules.
An exact esbuild projection packages them behind one closed command dispatcher
without making the generated file an architectural owner. The target therefore
reviews and executes one artifact while source ownership remains decomposed.

This is a bounded target integration exception. Backend code, repository proof
tooling, generators, mutation runners, container checks, and internal scripts
remain Python.

## 7. Adoption

A target repository generates and checks its artifacts with:

```text
ci-coordinator-target-artifacts render --source SOURCE --output-directory .ci-coordinator
ci-coordinator-target-artifacts check --source SOURCE --output-directory .ci-coordinator
```

These commands own three repository-specific JSON artifacts and one versioned
CommonJS control bundle. The bundle originates from a visible wheel resource
and is rendered as a byte-exact `.ci-coordinator` mirror; target repositories
do not maintain an independent control implementation.

Keep the rendered bytes and exclude these files from code formatters. The
coordinator and the target controls admit the registry only as canonical JSON
with one final line feed. After reformatting, workflow discovery reports an
invalid target, no plan can select jobs, and the aggregate gate fails with
`target_registry_not_canonical`. The gate prints such a reason for every input
that it cannot admit; render the artifacts again to repair the registry.

It renders the reviewed plan-signing trust root separately because key rotation
has a different owner and lifecycle from execution-registry generation:

```text
ci-coordinator-target-artifacts render-trust-root --key-id KEY_ID --public-key PLAN_PUBLIC_KEY_PEM --output .ci-coordinator/plan-trust-root.v1.json
ci-coordinator-target-artifacts check-trust-root --key-id KEY_ID --public-key PLAN_PUBLIC_KEY_PEM --output .ci-coordinator/plan-trust-root.v1.json
```

The canonical trust root stores only the key id, algorithm, and DER-encoded
public key. It is reviewed and version-controlled at the authenticated workflow
revision. Rotation is an explicit repository change; ambient variables cannot
replace the verifier's trust root.

It must implement a version-controlled executable `.ci-coordinator/run` with a
closed mode and witness dispatch table. The `witness` mode reads the bounded
`CI_COORDINATOR_SHARD_JSON` document as data and never evaluates it as shell.
The document has at most 131,000 bytes, so on Linux it fits in one variable whose
name has at most 70 bytes. A larger document selects FullCI with the reason
`execution_shard_size_exceeded`; reduce `maxItemsPerShard` when this occurs.
The `full-ci` mode executes the complete repository-owned validation path.

The [shard document schema](specs/ci-coordinator-runtime/shard-document.schema.v1.json)
defines every field. The validator writes the document as compact JSON; this
example is formatted for reading:

```json
{
  "schemaVersion": "dynamic-ci-shard/v1",
  "shardId": "ci_shard_0123456789abcdef0123456789abcdef",
  "manifestId": "test_manifest_0123456789abcdef0123456789abcdef",
  "executionProfileId": "python-linux",
  "witnessIds": ["python-quality"],
  "testIds": ["backend/quality"],
  "providerSignal": {
    "signalId": "provider_signal_374435de9d767c4950ea57e6cf588ee6",
    "jobName": "ci/python-linux/374435de9d767c4950ea",
    "kind": "derived-shard",
    "executionProfileId": "python-linux",
    "shardId": "ci_shard_0123456789abcdef0123456789abcdef",
    "workflowPath": null,
    "jobId": null
  }
}
```

`testIds` lists `testId` values of the target's `test-manifest.v1.json`, and
`witnessIds` lists the witnesses of those tests. The `witness` mode must run
every listed test and must fail when it does not know the schema version, a
witness or a test, or cannot run one of them: the aggregate gate sees only the
job result. `manifestId` identifies the tests that the plan selected and is not
a field of the manifest file. `providerSignal` is the identity of the current
job; `providerSignal.jobName` is its visible name.

Required repository variables are:

```text
CI_COORDINATOR_INSTALLATION_ID
CI_COORDINATOR_PLAN_URL
```

`CI_COORDINATOR_PLAN_URL` is also the exact OIDC audience. The service requires
every configured identity: the top-level `workflow_ref`, the called
`job_workflow_ref`, or both. Selected execution always requires the registry-bound
called `job_workflow_ref`. A service with a
[repository admission](architecture/modules/runtime-settings.md#3-public-api)
answers a repository outside it with `403`; the request then ends in FullCI. Target registry selection, aggregate-gate
authority, and reconciliation remain bound to the selected direct top-level
workflow path. Repository and run claims, or either workflow namespace alone,
do not grant execution authority. Same-repository reusable invocation does not
request selected execution; its plan and gate jobs use defining-job identity
and totalize through native FullCI.

If GitHub cannot resolve or authorize the reusable workflow, the caller never
starts and cannot execute local fallback code. During adoption the repository
therefore retains an independently runnable native Full Check. This is a
provider hard failure, not a successful FullCI result.

The plan-signing trust root is independent from the production-admission key.
The former lets a target repository verify service envelopes; the latter lets
the service authenticate an external production-evidence assertion. Reusing a
key across those authority domains is not implied or recommended.

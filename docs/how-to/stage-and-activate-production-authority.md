# Stage And Activate Production Authority

Status: candidate HTTP procedure; native and deployment qualification pending

## Outcome

Replace one repository's selected-execution authority without allowing old and
new generations to overlap. Staging is not activation. Beginning a cutover
forces FullCI; only a successful activation releases that cutover's latch.
Activation never releases a `disable_omission` that an operator sent.

The [generation-fenced authority design](../features/generation-fenced-production-authority.md)
owns the contract. This procedure neither provisions an instance nor authorizes
a deployment, GitHub App change, or live webhook request.

## Preconditions

- A qualified `enforcing` instance with Keycloak control-plane identity and the
  successor database capabilities. Startup registration alone activates nothing.
- An active repository configuration and a signed v2 production receipt for
  its exact scope, next generation, target workflow relation, and evidence.
- The complete canonical evidence bundle, its exact provider path inventory,
  and an authorized independent owner able to attest the external drain facts.
  The built-in observation producer cannot supply this bundle yet: it leaves
  safety facts of every workflow and job unknown, and the relation admits no
  unknown field. See the
  [producer contract](../architecture/modules/target-authority-producers.md#4-observation-producer).
  Without separately owned, attributed values for those fields, stop here and
  keep FullCI. The observed candidates must also
  [cover the retained workflow manifest](../architecture/modules/target-authority-evidence.md#manifest-coverage);
  staging rejects a bundle that omits a workflow file, all jobs of a workflow,
  or the provider repository.
- No retained shadow record that contradicts the receipt.
  [Evaluate the repository](run-shadow-pilot.md#6-evaluate-the-evidence-of-one-repository)
  under the profile of the receipt before you sign and before you stage it.
- A short-lived workload token with the exact API audience, scope permission,
  and the operation-specific roles below. Browser sessions additionally use
  the configured CSRF and origin admission; a static operator token is not a
  substitute for these production administration permissions.

Retain tokens outside version control. The examples below describe request
construction only; they must not be run against an unapproved deployment.

## Inspect Before Writing

Read `GET /api/v1/production/scopes/{installationId}/{repositoryId}` with a
`read` role. Retain its complete `state`, especially `revision`, `generation`,
`stagedAuthorityId`, and `latchOverrideId`. An absent scope returns `not_found`;
its first stage uses `expectedRevision: 0` and successor generation one. Do not
infer production readiness from this read.

Every command uses this common body:

```json
{
  "schemaVersion": "ci-coordinator.production-cutover-request/v1",
  "installationId": 100,
  "repositoryId": 200,
  "operationId": "replace-with-one-logical-command-id",
  "authorityId": "production_admission_00000000000000000000000000000000",
  "expectedRevision": 0,
  "reason": "Replace with the authorized change reason."
}
```

Replace the illustrative identities with the actual receipt and inspected
revision. A command is identified by its scope, operation kind, operation id,
actor, reason, expected revision, authority, and exact input digest. Use a
different operation id for a different logical command.

## Stage, Drain, Activate

| Step     | Endpoint                              | Role        | Additional fields or evidence           |
|----------|---------------------------------------|-------------|-----------------------------------------|
| Stage    | `POST /api/v1/production/stages`      | `configure` | `envelope`, `evidence`, `providerPaths` |
| Begin    | `POST /api/v1/production/cutovers`    | `override`  | Common command body only                |
| Activate | `POST /api/v1/production/activations` | `activate`  | `drainEnvelope`                         |

For stage, `envelope` and `evidence` are UTF-8 strings containing the exact
canonical signed receipt and evidence bytes. The receipt includes its final
newline; the evidence bundle has none and is rejected with one.
`providerPaths` is the complete admitted array of workflow paths, not a sample;
it includes the workflows that are disabled in GitHub. It holds 1 to 64 unique
paths in ascending order; another order or a repeated path is `invalid_evidence`.
Use a structured JSON encoder, such as `jq --rawfile`, rather than shell
interpolation. The evidence must fit within 3 MiB of canonical bytes, and the
complete HTTP body, including escaping and metadata, within 8 MiB. Replay has a
ten-second deadline, so keep `CI_COORDINATOR_REQUEST_TIMEOUT_SECONDS` at 15 or
more. A repeated `unavailable` for the same bundle on an otherwise healthy
service means that the host replays more slowly than this profile assumes;
retrying does not help.

After each successful command, retain its receipt and use the returned revision
for the next command. Stage checks active configuration and replays the supplied
provider evidence before retaining it; fresh provider observation is a separate
activation and request-time obligation. Stage does not enable selected execution. Begin
revokes the predecessor generation and installs a durable FullCI latch.

After begin, the independent drain owner must establish all three facts:

1. Old coordinator replicas cannot receive new relevant requests.
2. Their previously admitted requests have completed.
3. Predecessor target executions have ended.

The owner signs a drain statement bound to the exact scope, authority, subject,
successor and predecessor generations, current revision, and latch. Its
observation cannot precede latch application; its validity interval is at most
300 seconds. A boolean assertion without the owner signature is not a receipt.
The API does not produce or independently observe these external facts.

The [drain envelope schema](../specs/ci-coordinator-runtime/production-drain-envelope.schema.v1.json)
defines every field. This example is formatted for reading:

```json
{
  "schemaVersion": "ci-coordinator.production-drain-envelope/v1",
  "algorithm": "EdDSA",
  "keyId": "production-key-1",
  "statement": {
    "schemaVersion": "ci-coordinator.production-drain-statement/v1",
    "installationId": 100,
    "repositoryId": 200,
    "authorityId": "production_admission_00000000000000000000000000000000",
    "admissionSubjectDigest": "0000000000000000000000000000000000000000000000000000000000000000",
    "generation": 1,
    "predecessorGeneration": 0,
    "expectedScopeRevision": 2,
    "latchOverrideId": "override_00000000000000000000000000000000",
    "observedAt": "2026-09-06T12:00:00.000Z",
    "expiresAt": "2026-09-06T12:05:00.000Z",
    "oldReplicasUnroutable": true,
    "oldReplicaRequestsCompleted": true,
    "predecessorExecutionsEnded": true
  },
  "signature": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
}
```

- `algorithm` is `EdDSA`. The production receipt names the same Ed25519
  signature `Ed25519`; that value is rejected here.
- `keyId` is the configured `CI_COORDINATOR_PRODUCTION_ADMISSION_KEY_ID`, and the
  signature must verify with the configured production-admission public key.
- `admissionSubjectDigest` and `generation` come from the staged receipt: the
  scope grant and its `relation`. `predecessorGeneration`,
  `expectedScopeRevision` and `latchOverrideId` are `generation`, `revision` and
  `latchOverrideId` of the scope state after begin.
- Times are UTC with exactly three fractional digits and `Z`. `observedAt` is
  not earlier than the state's `latchAppliedAt` and not in the future.
- `signature` is the unpadded base64url signature of the canonical JSON, with
  sorted members and no insignificant whitespace, of the envelope without
  `signature` and without a final newline.

Submit the signed envelope as `drainEnvelope`: a UTF-8 string with its canonical
JSON and exactly one final newline, at most 16 KiB. Activation also checks
local reconciliation state, retained leases, unexpired signed plans, fresh
provider evidence, and active configuration under the generation fence.
A terminal reconciliation result alone does not prove that its signed plan has
expired or that a target execution has ended.

A selected run whose gate never reports a result, for example after a cancellation,
stays unresolved until its retained reconciliation deadline, seven hours after
registration with the shipped policy. Activation reports `drain_incomplete` until then.

Before it reads fresh provider evidence, activation decodes every retained result
of the outgoing generation and of the runs without a generation, which a
non-enforcing service registers. For many thousands of runs this can exceed the
request deadline: the answer is then `503` with `unavailable`. Repeat the exact
command while the drain statement is valid. The service process remembers which
results it has already checked, so each attempt continues the work; a restarted
or different process starts again.

## Handle Retries And Rejections

- After an uncertain response, replay the exact command with the same actor,
  operation id, reason, revision, and bytes. An admitted duplicate returns its
  historical result and writes nothing; it is not a new freshness attestation.
- On `revision_changed`, `stage_changed`, or `generation_changed`, inspect state
  and reconcile the authorized change before constructing a new command. Never
  replace the expected revision automatically until something succeeds.
- On `unavailable`, the database did not complete the command: for example, another
  transaction held the repository lock for longer than five seconds, or a
  connection was lost. Replay the exact command. If activation keeps answering
  `unavailable` at once on a healthy database, a retained reconciliation row may
  fail its integrity check. The latch stays in place; do not edit or delete the
  row, and escalate to the owner of the database.
- On `shadow_evidence_blocked`, the database holds an unsafe omission or an
  unattributed FullCI failure for a check that the active policy may omit. Keep FullCI
  and [list the blocking records](run-shadow-pilot.md#6-evaluate-the-evidence-of-one-repository).
  A new receipt under the same rollout profile is rejected again. Correct the cause,
  then open a [new profile identity](run-shadow-pilot.md#1-precommit-the-evidence-profile)
  and observation window, or forbid the omission in the policy.
  Begin is never rejected for this reason, so the latch stays available.
- On `drain_incomplete`, leave the latch in place and establish the missing
  premises. A refreshed signed envelope is a new command, not an exact replay.
- On stale authority, changed configuration, invalid current evidence, or
  unavailable dependencies, retain FullCI and obtain newly admissible evidence.
- On `capacity_exhausted`, do not delete retained evidence or bypass limits.
  Escalate to the retention/capacity owner; this API performs no eviction.
- On `override_conflict`, nothing changed. Either a cutover of this repository
  already holds its latch, or a retained operator command carries a time ahead of
  the database clock. The second case only delays the cutover, and the repository
  stays on FullCI. In the repository snapshot, `observedAt` is the database clock and
  each override shows its `appliedAt`. Repeat the exact command when no `appliedAt`
  of a repository-wide override is later than `observedAt`. If the drain statement
  expires first, the drain owner must sign a new one.

An ordinary enable override cannot clear a production cutover latch. A failed
activation must not be worked around by clearing rows or reusing an old grant.

## Verify The Result

Inspect the scope again. A successful new activation advances the generation,
sets the exact active authority and subject, and clears the matching latch.
If an operator disabled omission before or during the cutover, that disable is
still in force and the repository stays on FullCI. The overrides of the repository
snapshot show it. Release it only as in
[emergency controls](emergency-controls.md#4-release-only-the-intended-disable).
Read the retained canonical evidence through
`GET /api/v1/production/scopes/{installationId}/{repositoryId}/evidence/{authorityId}`.
These authenticated reads are scoped and marked `no-store`.

Selected execution still requires request-time evidence and durable checks at
registration and plan issuance. Unknown or stale evidence yields FullCI.
API success is not proof of CPU savings, working webhook delivery, target
execution, or production capacity; obtain those receipts through the qualified
pilot and deployment procedures.

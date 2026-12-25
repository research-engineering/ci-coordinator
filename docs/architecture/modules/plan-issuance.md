# Plan Issuance Module Specification

Status: module specification

Date: 2026-07-08

## 1. Owned Invariant

Bootstrap receives a signed plan envelope that is bound to the authenticated
workflow run, or it receives a signed FullCI fallback envelope.

## 2. Public API

```text
parse_plan_request(value) -> PlanRequest | reason
SignedPlanIssuer.issue(request, trusted_identity, context) -> Issued | IssuanceConflict | IssuanceRejected
IssuanceStore.save(attempted, guard?) -> existing record | None | IssuanceGuardRejected
verify_signed_plan(envelope, *, public_key_pem, expected_key_id, clock) -> reason | None
```

Idempotency is a property of `IssuanceStore.save`: it inserts the attempted record or
returns the record that already holds its idempotency key.

## 3. Envelope Binding

Signed payloads must bind:

- schema versions.
- key id and algorithm.
- repository identity.
- event, ref, base SHA, head SHA.
- pull request or merge group identity where applicable.
- workflow run id and run attempt.
- OIDC issuer and audience.
- workflow ref and workflow SHA.
- config epoch, input hash, diff hash, graph hash, policy hash, and configured
  validation catalog hash.
- verifier version.
- fallback state and reason.

The payload does not carry the validation depth of an obligation or witness.
Depth is planner evidence and
[does not change execution](execution-identity.md#3-laws).

For a pull-request request, `ref` and `pull_request_number` are one identity,
not independent caller fields:

```text
event = pull_request
=> ref = refs/pull/{pull_request_number}/merge
```

An inconsistent pair is not a fallback candidate; it is an invalid request.

The parser is the request boundary for values that later stages cannot hash,
store or display. Integers stay within the safe JSON range, text contains only
Unicode scalar values without NUL, and `requestId` has at most 512 code points.
`PlanRequest` itself has no length limit, so retained records stay readable.

The configured and directly constructed signer TTL must be in `[1, 300]`
seconds, matching the delivered target validator. A selected plan may expire
earlier at its production authority deadline; a fallback plan has no such
mandatory clamp. Reject an incompatible setting or signer constructor input
instead of silently shortening it or widening the target security window.
An idempotent replay returns its persisted envelope without re-signing it.
Reusing a nonempty issuance store created under an older lifetime rule therefore
requires an explicit compatibility or migration receipt; an empty-store claim
must be verified for the exact deployment, not inferred from source history.

### Typed Envelope Verification

The exported Python helper requires an independently admitted expected key ID
and public key. Under the pre-first-release support reset, calls without
`expected_key_id` reject; there is no compatibility or candidate-derived default.
Expected IDs use the target trust-root grammar `[A-Za-z0-9._-]{1,128}`. Runtime
settings and the signer constructor admit only the same grammar, so the service
cannot sign with an ID that no target trust root can hold.
Signature admission reuses the kernel Ed25519 primitive: exactly 86 unpadded
base64url characters, 64 decoded bytes and exact canonical re-encoding.

One captured unsigned mapping supplies both signing bytes and temporal strings.
One injected clock sample supplies now. Aware datetimes are admitted by their
original ISO numeric whole-minute offset and representable UTC projection, not
by `tzinfo` class. Integer UTC milliseconds Q enforce the unchanged target law:

```text
Q(issued) <= Q(now) + 300000
Q(expires) > Q(now)
0 < Q(expires) - Q(issued) <= 300000
```

The original Python expiry/order/exact-300-second TTL predicate remains an
additional conjunct on the original datetime operands. Thus a sub-millisecond
TTL excess or same-ZoneInfo fold can remain Python-invalid while the target
envelope primitive accepts. Equality is scoped to values satisfying that old
conjunct, not every Python value or JavaScript date string. Neither signed
strings nor signer/replay bytes are normalized. Malformed/unprojectable times
reject explicitly. Repository, run, execution and raw-wire shape admission
remain separate target gates; this helper cannot authorize selected execution.

The independent native table is
`fixtures/conformance/v1/signed-plan-envelope-admission.v1.json`; literal outcomes
and valid signatures must precede comparison of Python and target results.

## 4. Failure Behavior

```text
MissingContext => signed FullCI fallback
InvalidIdentity => no selected plan
EnforcementDisabled => signed FullCI fallback
IdempotentSameRequestAndMode => return existing envelope
SameKeyDifferentRequest => conflict, never a second envelope under that key
SignerUnavailable => explicit failure if bootstrap cannot fallback locally
```

A signed FullCI fallback names its cause in this order: an explicit operator or
service decision, an unavailable verified plan, the planner's own FullCI
decision, then disabled enforcement or unavailable selected execution. For a
planner decision the payload carries only its first machine code, for example
`graph_invalidated_by_diff`, or `unknown_changed_path`. The planner text itself
can name repository files and has no length limit, so it is never signed.

The idempotency key covers the authenticated run and attempt, `mode`, the plan
identity and the production authority. It does not make a run attempt unique: a
request with another `baseSha`, a new active policy or a new authority gives
another plan, and each plan has its own key and envelope. This does not widen
execution, because every envelope signs its complete request and the target
validator rejects one whose base, head, execution SHA, run or attempt differs
from its own event.

`mode` is `selected` or `fallback`. A transition from selected issuance to
disabled enforcement uses the fallback idempotency partition, so a retained
selected envelope cannot bypass a current safety disablement.

## 5. Proof Obligations

| Obligation                              | Falsifier                                        |
|-----------------------------------------|--------------------------------------------------|
| Payload mutation invalidates signature. | Modified selected check still verifies.          |
| Expired plan is rejected by bootstrap.  | Old plan starts selected checks.                 |
| Wrong run id is rejected.               | Plan for run A accepted by run B.                |
| Non-fallback plan has proof metadata.   | Selected execution without input or policy hash. |

## 6. Implementation Mapping

Current pure-core files:

```text
ci_coordinator/plan_issuance/request_parser.py
ci_coordinator/plan_issuance/trusted_identity.py
ci_coordinator/plan_issuance/model.py
ci_coordinator/plan_issuance/signer.py
ci_coordinator/plan_issuance/issuer.py
ci_coordinator/plan_issuance/store.py
```

`trusted_identity.py` validates that a request consumes an
`identity_admission` result for the same repository/run/ref. It must not verify
OIDC tokens or webhook signatures; those operations are owned by
`identity_admission`.

Selected issuance consumes the public opaque capability exported by
`production_admission` and the public subject identity exported by
`reconciliation`. This dependency is necessary because a selected signed plan
must bind both authorities. It is one-way: neither context imports
`plan_issuance`, and issuance cannot construct, deserialize, or widen the
capability. FullCI issuance requires neither dependency value.

```text
SelectedPlan(p) => ExactProductionAuthority(p) and ExactReconciliationSubject(p)
NoProductionAuthority => SignedFullCI
```

The enforcing application service must durably register that exact subject
before invoking the issuer. Registration failure monotonically widens to
FullCI. A committed registration followed by issuance failure is safe because
the subject cannot mint an authority or an envelope. Consequently, a shared
cross-aggregate transaction would add coupling but would not strengthen the
selected-plan safety predicate; authority-and-scope persistence remains the
database-owned foreign-key boundary.

FastAPI transport and target-workflow consumption remain outside this pure issuance
slice. Persistence provides a PostgreSQL `IssuanceStore` adapter at the
persistence boundary; it retains canonical envelopes and performs the same-key
comparison, but does not make this module responsible for SQL, transactions,
or route composition.

## 7. Acceptance Tests

- golden signed envelope fixtures under fixed key and clock.
- tamper, expiry, wrong-key, wrong-run, wrong-repo negative cases.
- idempotency and conflict tests.
- selected/fallback consistency tests.

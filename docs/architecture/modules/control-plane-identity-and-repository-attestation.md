# Control-Plane Identity And Repository Attestation

Status: as-built local runtime; live external receipts pending

Date: 2026-09-02

## 1. Owned Invariant

Every administrator request has exactly one admitted credential plane, one
immutable actor identity, and the exact roles required by its operation.
Repository-owner attestation remains independent from administrator identity
and never requires retention of a provider bearer.

```text
AdmittedAdministratorRequest(r, o) :=
  ExactlyOneCredential(r)
  and TrustedPrincipal(r.principal)
  and RequiredRoles(o) subsetOf r.principal.roles
  and RequestIntegrity(r, r.principal)

AdmittedRepositoryAttestation(a) :=
  KeycloakInitiator(a)
  and ExactProposalBinding(a)
  and FreshGitHubManagerEvidence(a)
  and BoundedReceipt(a)
  and NoRetainedProviderBearer(a)
```

Neither predicate implies the other.

## 2. Public Contracts

The domain exposes exact tagged principals:

```text
KeycloakHumanPrincipal(issuer, subject, sid, actor, roles, session, expiry)
KeycloakWorkloadPrincipal(issuer, azp, subject, actor, roles, expiry)
GitHubReviewerPrincipal(user_id, login, actor, permission)
BreakGlassPrincipal(actor)
```

Actor identities are derived only from immutable authority coordinates:

```text
human   = keycloak-human:v1:sha256(issuer || 0x00 || subject)
machine = keycloak-workload:v1:sha256(issuer || 0x00 || azp || 0x00 || subject)
review  = github-reviewer:v1:<immutable-user-id>
break   = break-glass:v1:<deployment-owned-id>
```

Display names, email addresses, usernames, token text, and request fields are
never actor authority. The retained reviewer login is only the coordinate of the permission
recheck. It may be a personal login or the login of a managed enterprise account, which ends
with an underscore and the short code of the enterprise, for example `mona-cat_octo`.

The exact runtime roles are `read`, `configure`, `activate`, `override`, and
`audit`. A principal carries role evidence; the operation owner selects the
required subset. Repository scope, optimistic concurrency, state transition,
and provider-effect policy remain with the capability that owns the command.

## 3. Credential Admission

### 3.1 Human Browser Identity

```text
start
  -> exact issuer discovery
  -> state + nonce + PKCE S256
  -> bounded authenticated-encrypted transaction cookie

callback
  -> exact code/state/iss/cookie multiplicity and configured issuer equality
  -> optional bounded session_state metadata, never token sid authority
  -> client_secret_basic code exchange
  -> exact ID-token verification
  -> token-free opaque server session
```

The ID token is admitted only after exact signature algorithm, key id, issuer,
audience, authorized party, subject, Keycloak session id, nonce, issue time,
expiry, and role-claim validation. Access and refresh tokens are discarded
before the session write. The session expiry is the minimum of ID-token expiry
and the configured maximum of 900 seconds.

Production login and reviewer transaction cookies use the exact names
`__Host-ci_coordinator_oidc_transaction` and
`__Host-ci_coordinator_reviewer_transaction`. Both are Secure, HttpOnly,
SameSite=Lax, Path=/ and have no Domain. Their settings-bound readers accept
only the current name, with existing exact multiplicity. The shared reader
removes only optional SP and HTAB around a Cookie member, so any other byte
belongs to the name and makes it a different cookie. Native route issuance
and outer response cleanup preserve the same name/host/path tuple. Explicit
loopback HTTP development retains its distinct non-Secure names and callback
paths. Transaction cryptography, issuer/nonce/PKCE/time checks and the existing
reviewer session binding are unchanged.

The [isolation design](../../features/browser-credential-isolation.md) and
[implementation plan](../../features/browser-credential-isolation-implementation-plan.md)
define the finite repair and its native browser oracle. Old in-flight production
transactions must be restarted after all old serving replicas are replaced;
there is no legacy cookie fallback. This cookie cutover does not rotate session
keys, change profile identity, delete sessions or rewrite completed receipts.

Browser reads require the opaque session. Browser mutations additionally
require the exact configured `Origin`, canonical session-bound CSRF proof, and
`application/json`. Personalized responses are `Cache-Control: no-store`.

When Keycloak is enabled, GET/HEAD on either workbench page path checks the
current human session and the `read` role before returning HTML. Missing or
expired sessions redirect to the fixed local login-start route. Ambiguous
credentials or insufficient roles reject without redirect; unavailable or
overloaded session admission returns 503. Static assets remain public and API
clients keep their JSON failure contracts.

Login start, both callbacks and the workbench page are reached by top-level
navigation, where a JSON payload or an empty body strands the person. A GET to
one of them whose `Accept` names `text/html` therefore receives the same failure
status as a static page: the workbench security headers, one reason from a
closed list and one same-origin link to the console or to sign-in. The page
covers rate limiting, deadlines and unexpected failures as well, keeps
`Retry-After`, `WWW-Authenticate` and transaction-cookie deletion, and reflects
no request or provider text. It never redirects: a persistent rejection with a
live Keycloak session would otherwise become a login loop. Requests without that
preference, including the console's own API calls, keep JSON.

Keycloak callback query fields use one strict Pydantic model and matching
OpenAPI projection: code, state and issuer are required exactly once;
session_state is optional and bounded. Duplicate, unknown or invalid fields
reject before exchange, including missing or unequal issuer metadata. Token and
transaction validation remain independently required.

Browser recovery is specified by `REQ-CI-UI-009` and the
[bounded recovery design](../../features/browser-session-recovery.md). It
revalidates the existing opaque session and may repeat ordinary top-level SSO;
it does not extend the session, retain provider tokens or replay mutations.
Its non-authoritative navigation hint cannot affect any server admission.

The shared Keycloak HTTP owner retains its first shielded close outcome and
never reopens admission after failure or cancellation. The integration's outer
cleanup retains its existing retry so an earlier failure cannot abandon an
unattempted component. Retrying that outer sequence does not retry an already
unsuccessful HTTP client. Both close tasks have non-rendering terminal observers;
cancelled waiters neither cancel shared work nor leave a late failure unobserved.
Discovery and key-cache closure continue to fence public identity work. The
[close-outcome design](../../features/http-close-outcome.md) changes no identity,
session, reviewer or provider authority.

### 3.2 Machine Identity

One workload obtains an access token from Keycloak through its own confidential
client. The coordinator never accepts the client credential itself. An API
bearer is admitted only when it has the exact issuer, API audience, allowlisted
`azp`, stable non-empty subject, bounded temporal claims, a positive lifetime
not exceeding 300 seconds, and the exact required roles.

`iat` and `exp` remain mandatory exact integer NumericDates. `nbf` is optional
on the provider wire, not nullable: when present it must pass the same numeric
and interval checks as before. When absent, the adapter supplies `issued_at`
as the evidence's effective `not_before`. This is a local admission bound, not
a claim that the provider signed an `nbf` member. No zero or current-time
default is used, and the domain evidence type remains non-optional.

An ID token, browser cookie, GitHub token, target-workflow OIDC token, or
break-glass bearer cannot be reinterpreted as a machine credential.

### 3.3 Break Glass

The deployment bearer maps only to `BreakGlassPrincipal`. Authorization is
true only for `force-full-ci` and `disable-omission`. No configuration,
activation, rollback, omission enablement, attestation, broad read, evidence
export, or provider effect accepts this principal.

## 4. Discovery, Keys, And Token Verification

`integrations.keycloak` owns remote OIDC mechanics:

- discovery is loaded only from the configured issuer's fixed well-known URL;
- discovered issuer equality is byte exact and endpoint origins are admitted;
- discovery and JWKS responses have finite byte, item, timeout, and cache-age
  limits;
- refresh is single-flight; an unknown `kid` permits exactly one fresh JWKS
  load;
- only the configured algorithm set is passed to the JOSE engine;
- token-supplied `jku`, `x5u`, embedded `jwk`, critical extensions, or an
  ambiguous key selection are rejected; and
- dependency failure is distinct from invalid credentials.

Authlib owns OAuth client protocol mechanics. `joserfc` owns JOSE primitives.
Project code owns endpoint, header, claim, role, time, and failure admission.
No library default is itself an authorization decision.

## 5. Durable State

The pre-release database contains these identity relations:

```text
control_plane_sessions
  handle_digest, issuer, subject, keycloak_sid, actor_id, roles,
  display_name?, profile_digest, issued_at, expires_at

control_plane_logout_replays
  issuer, jti, retain_until

repository_attestation_transactions
  transaction_digest, session_handle_digest, scope, operation_id,
  proposal_manifest_id, provider_revision, proposal_digest,
  expected_active?, issued_at, expires_at
```

No relation contains a Keycloak access token, ID token, refresh token, GitHub
user token, OAuth client secret, private key, verifier plaintext, session
handle plaintext, or CSRF secret.

Session lookup uses trusted database time after compatibility admission.
Expiry, profile mismatch, malformed state, logout, and key rotation all remove
authority. Back-channel logout replay identity is durable until no accepted
clock interpretation can make the token valid. A logout also retains a
revocation marker for its exact target, so a sign-in whose ID token was issued
no later than that logout cannot create a session after it.

Anonymous login diagnostics update only fixed hourly counters. They retain the
bounded inline cleanup of expired diagnostic buckets but neither acquire the
activity journal mutex nor delete activity events. PostgreSQL UPSERT owns
same-bucket increment atomicity and saturation; cleanup and the increment share
one admitted transaction. Bucket-row contention remains a bounded best-effort
diagnostic failure, not a reason to hold the journal mutex during that wait.
Principal role-denial/export diagnostics retain ordered journal writes and full
cleanup. Required session, logout replay and journal effects remain atomic.
Existing maintenance and ordered writers retain activity-event cleanup; counter
retention, timeouts, admission limits and cursor semantics are unchanged.

Proposal-review transactions require the identity-state capability as well as
their review, configuration, audit, and compatibility capabilities. Common
admission attests identity schema facts under the same compatibility fence
before exposing the repository. Session and activity transactions use that
same attestor once per admission, without a second wrapper-level catalog pass.
Earlier authentication is not schema admission for a later transaction.

`workflow_proposal_reviews` is the durable repository-attestation receipt. In
addition to the existing exact proposal and audit binding it retains reviewer
identity, observed `maintain` or `admin` permission, initiating Keycloak actor,
issue time, and bounded expiry. Receipt creation, proposal registration,
transaction consumption, and the audit event are one database transaction.

## 6. Repository-Attestation Flow

The start mutation requires an admitted Keycloak human with the `configure`
role and exact browser integrity. It binds a one-use transaction to:

```text
session + repository + installation + provider revision + proposal digest
+ proposal manifest + expected active revision + operation id
```

Current starts require ci-repository-attestation-start/v2. The exact original
unversioned body is replay-only: a retained operation returns its historical
result, while an unknown operation returns legacy_new_operation_unsupported
before new provider, clock or pending work. Null or unknown schemaVersion never
falls back to that legacy body. Explicit renewal uses a new operation and a
fresh one-use attestation; it never rewrites an earlier actor's proof.
The coordinated [renewal cutover](../../features/explicit-review-renewal.md)
invalidates only unconsumed pending challenges, which must be restarted by the
user. Completed receipts, sessions and audit are retained.

The callback query admits exactly one bounded code, one canonical state and at
most one `iss`, which must equal `https://github.com/login/oauth`. Repeated,
unknown or invalid fields reject before any provider exchange. Two choices
deliberately differ from the standards: rejecting unknown fields is stricter
than [RFC 6749 section 4.1.2](https://www.rfc-editor.org/rfc/rfc6749.html#section-4.1.2),
and admitting an absent issuer is weaker than
[RFC 9207 section 2.4](https://www.rfc-editor.org/rfc/rfc9207.html#section-2.4)
for a server that advertises the parameter. State, PKCE and the sealed
session-bound transaction are required in both cases. Make the issuer mandatory
once a retained callback receipt shows that the deployed GitHub App sends it.

The callback terminates exactly one transaction. It exchanges the GitHub code
with PKCE, resolves the immutable reviewer, proves current `maintain` or
`admin` permission for the same repository and installation, reproduces the
proposal, commits one receipt and audit event, and discards the user token.
Every terminal rejection also retires the exact pending row. This includes a
callback without a usable code, which GitHub sends when the reviewer cancels: a
valid transaction cookie of the same session retires its row without a provider
request, so cancelled attempts do not use up the session's pending limit. Such a
callback must carry the one state sealed in that cookie and name no other
issuer; otherwise it may answer a different attempt and the row is left to
expire. If the store is unavailable, expiry remains the bounded cleanup fallback
and grants no authority. The redirect carries the original operation id only as an untrusted
navigation hint; the UI must replay that id through the authenticated start
endpoint before it may display retained review authority.
The same hint carries reviewBaseEpochId and reviewBaseRevision, both empty for
an absent original baseline. These are not authority: exact authenticated
replay must compare them. The UI cannot substitute a newer active read for the
original baseline or automatically submit after callback or reauthentication.

Current activation/v2 supplies required reviewOperationId. Activation loads
that exact unexpired receipt, never a manifest-only or latest match, and compares its complete expected
active pointer with current durable state before any provider call. It then
uses the GitHub App to recheck the recorded reviewer's current repository
permission. A built-in role is matched by its name. A custom organization role
counts as `maintain` or `admin` only when the response states that base
permission explicitly and its legacy permission agrees; a missing or
contradictory base permission proves nothing. A changed proposal, revision,
installation, reviewer, permission, profile, baseline, or expiry rejects
activation. Provider unavailability cannot become approval. The same active-pointer comparison is repeated under
the final repository lock before mutation.

## 7. State Machines

```mermaid
stateDiagram-v2
  [*] --> Anonymous
  Anonymous --> Authorizing: start Keycloak code flow
  Authorizing --> Anonymous: invalid or expired callback
  Authorizing --> Active: valid ID token and durable session
  Active --> Anonymous: local logout or expiry
  Active --> Anonymous: admitted back-channel logout
```

```mermaid
stateDiagram-v2
  [*] --> Absent
  Absent --> Pending: bind exact reviewer transaction
  Pending --> Absent: expiry or any terminal rejection
  Pending --> Consumed: winning one-use callback
  Consumed --> Attested: atomic receipt and audit commit
  Attested --> Rejected: expiry or failed activation recheck
```

Only the winning transaction-consumption compare-and-swap may commit a receipt.
A provider call made by a losing callback has no durable authority.

## 8. HTTP Projection

Exact identity and attestation routes are:

```text
GET  /api/v1/auth/keycloak/start
GET  /api/v1/auth/keycloak/callback
GET  /api/v1/auth/session
POST /api/v1/auth/keycloak/logout
POST /api/v1/auth/keycloak/backchannel-logout
POST /api/v1/repository-attestations/github/start
GET  /api/v1/repository-attestations/github/callback
```

HTTP owns headers, cookies, redirects, form and query multiplicity, content
types, status codes, and bounded wire models. It does not own token claims,
roles, proposal validity, repository permission, durable time, or receipt
semantics.

The development browser proxy projects two distinct callback query contracts:
Keycloak requires bounded code, state and issuer with optional bounded
session_state; GitHub requires its bounded ASCII code and state and admits at
most one issuer equal to its fixed public value. Both reject duplicate, unknown
and structurally invalid fields before forwarding. This is structural capability
admission under `REQ-CI-UI-002`, not identity verification: configured Keycloak
issuer equality, transaction, token and session checks remain backend-owned. The
proxy neither injects credentials nor becomes part of the production bundle's
authentication boundary.

## 9. Failure Algebra

```text
InvalidCredential       -> 401 without internal reason disclosure
InsufficientRole        -> 403
InvalidRequestIntegrity -> 403
InvalidCallback         -> 400 and transaction-cookie deletion
ReviewerNotManager      -> 400 reviewer_forbidden, distinct from invalid_callback
ExpiredOrReplayed       -> 409 or 401 according to route semantics
AdmissionOverloaded     -> 503 without queueing
IdentityUnavailable     -> 503
UnexpectedFailure       -> correlated 500 with redacted diagnostics
```

`reviewer_forbidden` means that GitHub hid the repository from the selected
account or reported neither `maintain` nor `admin`. A cancelled, expired or
rejected authorization stays `invalid_callback`, and `forbidden` stays the
console role or repository-scope decision.

Authentication dependency failure is never converted to invalid credentials,
and invalid credentials never expose whether issuer, key, claim, role, replay,
or session lookup failed.

## 10. Ownership And Imports

| Owner                    | Sole responsibility                                                         |
|--------------------------|-----------------------------------------------------------------------------|
| `control_plane_identity` | principals, role evidence, pure transitions, crypto-safe handles            |
| `integrations.keycloak`  | bounded OIDC discovery, exchange, JWKS, JOSE verification, logout transport |
| `persistence`            | identity rows, database time, replay and one-use transitions                |
| `api.http`               | request credential selection and wire projection                            |
| `proposal_review`        | exact proposal receipt and durable review semantics                         |
| `runtime_settings`       | process-input and secret-file admission                                     |
| `runtime`                | concrete wiring and resource lifecycle                                      |

The domain cannot import FastAPI, HTTPX, SQLAlchemy, environment readers,
provider adapters, or runtime composition. Keycloak integration cannot decide
repository scope or configuration policy. Runtime composition contains no
identity or role policy.

## 11. Required Witnesses

- a field-by-field ID-token, access-token, and logout-token mutation matrix;
- key-selection, unknown-`kid`, stale-cache, response-bound, and timeout tests;
- actor derivation and token-confusion laws;
- session expiry, profile change, logout, replay, and concurrent replacement;
- a logout that commits while an earlier sign-in is still in progress;
- exact cookie, Origin, CSRF, callback multiplicity, and redaction tests;
- machine role and workload-client allowlist tests;
- break-glass operation matrix with every forbidden operation;
- reviewer transaction binding and callback-race tests;
- user-token non-persistence and receipt-expiry tests;
- activation permission-recheck and provider-unavailability tests;
- schema capability, ACL, migration, and catalog-attestation integration tests;
- exact OpenAPI and generated TypeScript contract witnesses; and
- provider exercises for discovery, login/logout, machine tokens, callback,
  and back-channel logout before production admission.

## 12. Falsifiers And Non-Claims

The design is invalid if any general administrator route accepts GitHub OAuth,
any broad operation accepts break glass, a retained row or observable output
contains bearer material, a Keycloak role implies repository ownership, or an
activation succeeds without an exact current attestation recheck.

Local implementation evidence does not prove configured Keycloak clients,
live GitHub installation state, secret rotation, provider availability,
deployment, or production readiness.

## 13. Provider Compatibility

Keycloak's optional `nbf` follows
[RFC 7519 section 4.1.5](https://www.rfc-editor.org/rfc/rfc7519.html#section-4.1.5).
Only absence normalizes to `iat`; explicit null, malformed or out-of-range
values fail. Thus an absent `nbf` adds no authority beyond the retained
`iat <= now + skew` check. Required expiry, positive bounded lifetime,
issuer, audience, workload allowlist and roles remain unchanged.

The pinned Keycloak 26.7.4
[back-channel sender](https://github.com/keycloak/keycloak/blob/26.7.4/services/src/main/java/org/keycloak/services/managers/ResourceAdminManager.java)
uses the form-entity constructor without a charset. Its selected Apache
HttpClient emits the bare media type accepted by this route. No parameterized
media-type extension is inferred from a hypothetical sender mismatch. Custom
senders and live revocation delivery require their own evidence; revisit on
provider changes or a concrete contrary wire receipt.

Regression witnesses use signed tokens with absent, present and malformed
`nbf` through the adapter and machine service. Logout witnesses cover bare
case-insensitive media type, duplicate headers, unadmitted parameters and
credential ambiguity before verifier invocation. They do not prove immediate
revocation of offline machine tokens or deployed provider interoperability.

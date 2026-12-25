# API HTTP Module Specification

Status: module specification

Last updated: 2026-09-02

## 1. Owned Invariant

HTTP routes translate authenticated transport requests into application use-case
calls and translate typed results back into stable HTTP responses without owning
domain policy.

## 2. Public API

The [HTTP reference](../../reference/http-surface.md) summarizes operations
and links to their guides. The conditional router composition in
[`api/http/app.py`](../../../backend/src/ci_coordinator/api/http/app.py)
determines which route families exist for an admitted dependency set; the
summary is not a second complete route catalog.

The provider inventory routes project
an authorized installation catalog and one bounded repository page; they do not
create repository command authority. The repository workbench route projects
bounded plans, reconciliation runs, config history, overrides, and scoped audit
events. The workflow-discovery route returns one exact-commit static evidence
report and a reviewable observe-only proposal or typed blockers; it adds no
mutation authority. Governance observation projects bounded best-effort current
provider evidence. Governance baseline read and approval separately expose an
explicit append-only expected state; they do not classify compliance or drift.
The optional Keycloak routes create and resolve only opaque server sessions;
back-channel logout consumes one verified logout token. Control-plane
mutations require one exact credential plane, the operation's role, and browser
integrity where applicable. Repository review separately requires a one-use
GitHub reviewer step-up bound to the exact session and proposal. Config
activation then requires the `activate` role, the retained receipt, unchanged
proposal identity, and a fresh GitHub App permission recheck. Current economics operations are described by
[Measure And Compare A CI Command](../../how-to/measure-and-compare-ci.md);
an available measurement API does not establish consumer savings. The plan route accepts
`dynamic-ci-plan-request/v2` and returns
`dynamic-ci-signed-plan-envelope/v1`. Route-path equality does not create an
external compatibility contract; only the versioned schemas do.

The configuration lifecycle exposes a finite API-first projection before its
UI consumer: effect-free validation, operation-idempotent registration,
activation, rollback, bounded status traversal, and exact retained-source
export. Validation and registration share one policy-admission capability.
Status never returns source bytes; export scope-filters and re-admits the
retained draft before emitting it. The exact operation map and bounds are owned
by `config-lifecycle-http-profile.v1.json` and checked against OpenAPI before
the TypeScript projection is generated.

The runtime origin does not serve `/openapi.json`, Swagger UI, ReDoc, or the
Swagger OAuth redirect. Schema generation remains an in-process build and test
surface through `app.openapi()`; it is not an origin route and cannot load
third-party executable assets in a session-bearing browser context.
The operator UI projection invokes the same `create_app` composition root with
an exact UI-only dependency set. A second manually assembled router graph is
forbidden because it could diverge from middleware and generic error policy.
Its startup-admitted in-memory asset snapshot serves only manifest members.
Build and runtime admit the exact path/size inventory, every per-file limit,
and the aggregate bundle limit before materializing any asset payload. An
unversioned member returns a `no-store` redirect into the exact canonical
manifest SHA-256 namespace; only that content-addressed namespace receives
one-year immutable caching. GET and HEAD expose the same length, media type,
validator, cache, and security metadata, but HEAD transfers no body. Weak and
wildcard validators across all repeated `If-None-Match` field lines use HTTP
conditional-request semantics.

The no-store shell projects parsed `script`, `link` and `img` resource
`src`/`href` attributes directly into that namespace once at startup, after raw
snapshot verification. References
must identify manifest members exactly; URL aliases, absent members, duplicate
attributes, inline scripts, and `base` elements fail admission. Both the
projected index and final snapshot retain the existing byte bounds. The raw
index remains hashed by the unchanged manifest; the derived shell does not
feed back into the bundle digest. JavaScript, CSS and on-disk files are unchanged.

The production Vite build uses its native [relative base](https://vite.dev/guide/build.html#relative-base),
`./`, for intra-bundle imports, preloads and assets. The
[HTML module map](https://html.spec.whatwg.org/multipage/webappapis.html#fetch-a-single-module-script)
keys modules by request URL but resolves imports against response URL. Therefore
the built graph must request the canonical namespace directly, without using
compatibility redirects. Neither a `base` element nor inline script/CSP changes
are allowed. Authentication, no-follow snapshot admission, raw hashes and exact
inventory, GET/HEAD metadata, immutable asset ETags and old-bundle 404 remain
unchanged. Deployment recovery and automatic reload are separate contracts.

The native browser oracle uses the actual `mount_operator_ui` transport, not
Vite preview or a lookalike asset server. It checks canonical module identity,
single entry evaluation, actual CSP and state retention across lazy navigation.
Mocked API responses establish neither authentication nor provider evidence.

Any production consumer must bind to these schemas explicitly. A future schema
replacement requires a versioned contract or an admitted atomic consumer
migration; local OpenAPI evidence cannot prove that external migration occurred.

Formally:

```text
CanonicalProtocol :=
  dynamic-ci-plan-request/v2
  + dynamic-ci-signed-plan-envelope/v1

ProtocolReplacement
=> NewVersion or AtomicConsumerMigration

not ExternalDeploymentEvidence
=> CanonicalProtocol is not a production-availability claim
```

## 3. Private Boundary

The `api.http` package initializer is an inert namespace. Internal callers
import `create_app` from `api.http.app`, dependency records from
`api.http.dependencies` and the plan authenticator from
`api.http.plan_authentication`. Importing the namespace or body-limit middleware
must not load the application or router graph. Explicit application import
retains the existing single composition root. The rationale and bounded
source-contract change are in [HTTP Import Startup](../../features/http-import-startup.md).

The module owns FastAPI routers, transport-shaped authenticators, dependency
wiring, request/response DTOs, OpenAPI generation, generic middleware assembly,
and transport error mapping. It also owns the narrow webhook ingress port whose
input is only canonical duplicate-capable header lines and exact body bytes;
this port exists because its runtime adapter crosses the process-isolation
lifecycle and grants no trusted identity or domain authority. Behavioral input
ports belong to their capability or to cross-context application orchestration.
HTTP must not own those ports, planning semantics, identity verification
internals, persistence transactions, concrete service implementations, or
GitHub API adaptation.

### Representation Models

Every public Pydantic DTO of this module derives from the request or response policy
in `api/http/model_contracts.py`. Economics and archive routes also use payload
models that `ci_economics` shares between retained and HTTP forms; they keep the
strict `EconomicsPayloadModel` policy. Where wire and Python names differ, request
models admit only an explicit canonical validation alias and reject the
Python-name alternative. Only the plan request retains serialization aliases
because its exact parser path consumes a serialized projection. Response
models accept only internal Python names and emit
lower-camel serialization aliases through one JSON-mode mapping operation. The
bounded `ProjectedResponseModel` role additionally admits trusted immutable
record attributes for an exhaustive DTO inventory. The historical readiness
key `unavailable_dependencies` is no longer part of the public readiness DTO;
that response contains only `ok` and `status`. Dependency identifiers remain
behind the private diagnostics and protected metrics boundary.
Four discriminator fields retain explicit `executionKind` or `sourceKind` aliases
solely because FastAPI uses field alias metadata for OpenAPI discriminator names;
alias validation remains disabled.

Both policies reject extras, undeclared scalar coercion, invalid defaults, and
non-finite numbers. Request and response models are shallow frozen; response
models revalidate nested model instances but make no deep-immutability claim. The
only admitted request conversion is canonical extended ISO-8601 datetime text
to `datetime` for the force-full-CI expiry; domain policy still decides
timezone and temporal validity.

The exhaustive policy witness rejects direct `BaseModel`, local `ConfigDict`,
unowned or aliased Pydantic imports, Pydantic module imports,
escape or shadowing of admitted Pydantic policy callables,
`populate_by_name`, Pydantic field aliases outside the exact discriminator
inventory, redundant strict scalar wrappers, and direct model dumping outside
the owner module. A second witness follows the mounted routes and checks the shared
payload models. Generated OpenAPI and TypeScript remain exact consumer
projections. The design and alternatives are owned by
[HTTP Model Contracts](../../features/http-model-contracts.md).

## 4. Input Completeness Rules

Every route must validate:

```text
schema version
request id or idempotency key when required
repository and run identity references when required
payload size limits
authentication context dependency
```

Incomplete or invalid transport input must fail before application use cases are
called.

Control-plane routes reject ambiguous credential planes. Safe reads require one
admitted Keycloak human session or workload bearer with the exact role. Browser
logout, repository-attestation start, config mutation, override mutation, and
governance baseline approval additionally require the exact configured
`Origin` and session-derived CSRF header. Each mutation route has a dedicated
raw body ceiling before DTO parsing or authentication.

Body, request, public-rate, cookie-cleanup and repository-access policies
select their route with the compiled path expression and match operation that
the router uses, so every path spelling that reaches a handler carries that
handler's policies.

`POST /api/v1/dynamic-ci/plan` additionally admits at most `65,536` raw body
bytes. The bound applies to both declared `Content-Length` and incrementally
received body chunks, before DTO parsing or authentication. A malformed
duplicate or non-decimal `Content-Length` is `400`; an oversized body is the
redacted typed error `413 {"code":"request_too_large"}`. This preserves the
prior route's byte ceiling while not trusting a client-provided length. Decimal
length admission is itself bounded: an arbitrarily long digit sequence is
classified without first materializing an unbounded integer.

The route parses the bounded body before authentication and passes the exact
`PlanRequest` to `PlanRequestAuthenticator.authenticate(authorization, plan_request)`.
Exactly one raw `Authorization` field is required. Missing or repeated fields
are rejected before the authenticator, every `401` carries
`WWW-Authenticate: Bearer`, and OpenAPI names the GitHub Actions OIDC security
scheme. This prevents a proxy and the application from selecting different
credentials from an ambiguous field set.
The authenticator derives expected OIDC repository, ref, run, attempt, event,
and workflow claims from that parsed value; it does not reparse transport JSON.
The `PlanRequest` domain contract requires
`ref = refs/pull/{pull_request_number}/merge` before key resolution. Thus a
token whose trusted ref names PR 42 cannot authenticate a body naming PR 43.

```text
ParsedPlanRequest = P
and AuthenticatorAccepts(authorization, P) = TrustedRun
=> UseCaseReceives(TrustedRun, P)

AuthenticatorAccepts(authorization, P) without P
=> a token for one run can be presented with another request
```

This order is necessary because a cryptographically valid token is insufficient
unless its claims bind the same immutable run identity consumed by issuance.

`POST /webhooks/github` first requires exactly one canonical signature field
line. A delivery without it receives the typed `401` before any body byte is read
and before it can occupy a body lane or the verification worker. This is a shape
check only: a well-formed but wrong signature still costs one bounded body read
and one verification. The route then applies the profile-owned raw-body maximum
before signature verification, preserves the received bytes and duplicate header
field-lines, rejects any `Content-Encoding`, and admits only the exact JSON
media contract. Signature verification, body hashing, strict JSON parsing,
event-family binding, and normalization execute in one cancellable worker process
per backend process, one delivery at a time. The runtime worker composes
`identity_admission` with the capability-owned `github_ingestion`
preparation function; the HTTP boundary owns only the immutable ingress command
and result port, and no application pass-through owns the same call. Its
transport failures are a separate redacted contract:
invalid trust input is `401`, body-limit failure is `413`, delivery conflict is
`409`, busy or unavailable admission is `503`, and an unexpected route failure
is `500`. A webhook failure never adopts the dynamic plan route's response
schema.

One push makes GitHub send many deliveries at almost the same time, and GitHub does
not repeat a refused one. An admitted delivery may therefore wait for the worker in
arrival order. This queue holds at most 32 deliveries, and the wait for the worker ends
after half of the route deadline, so the other half remains for admission and the
commit. A delivery over either bound is refused as `busy`. The runtime starts the
worker before the application serves requests, because a cold start can take longer
than that wait. At most 8 deliveries commit at once, so a longer queue does not take
more database connections than before. A prepared delivery has left the queue; if all
8 commits are in use, it waits for one of them until the route deadline.

Waiting deliveries hold their body permits. The webhook lane therefore admits 48
requests instead of the common 8, which is more than the queue, the worker and the
running commits hold together. While commits keep up with the worker, an overflow of
the queue thus reaches the admission and is counted there. With a slow store, the
deliveries that wait for a commit fill the lane instead. The full lane refuses new
ones before the admission, and a delivery without a finished commit ends at the route
deadline. Both answers are `503` without a refusal reason and appear only in the HTTP
`5xx` count. They are not counted as `busy`, because `busy` alone does not raise
`CIWebhookDeliveryUnavailable` and would hide the slow store.

All webhook bodies together may retain at most the route maximum of 25 MiB; a body
over this share is also refused before the admission. At the default process budget of
32 MiB this leaves at least 7 MiB to plan requests and the other routes, whatever
number of webhooks wait.

The HMAC authenticates body bytes, not the delivery or event headers. Durable
idempotency therefore admits the body hash as replay identity and uses delivery
id only as provider correlation. The parsed payload family must equal the exact
event header. Repeating the same signed body under another delivery id emits no
new effect; reusing one delivery id with different body bytes is a conflict.

The current webhook use case completes synchronously. A `200` response proves
signature admission, bounded normalization, and a durable delivery claim only;
the response reports `downstream: best_effort_preparation` only when an
admitted seed was offered to the process-local preparation worker, otherwise
`downstream: none`. Neither outcome proves durable queuing, completed
preparation, a reconciliation transition, or a planning decision. `202` is forbidden until a durable inbox owns later processing.

GitHub [stops waiting](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)
10 seconds after it sends a delivery. The webhook route therefore has its own
deadline of 8 seconds, or the configured request timeout when that is shorter. A
delivery that cannot finish in time is refused with `503` while GitHub still
listens, instead of being recorded here and marked as failed there.

Every non-liveness HTTP route is inside one runtime-owned absolute deadline.
Body-bearing routes additionally require an exact method-and-path byte maximum,
a path-isolated no-queue body lane, and one process-wide weighted retained-body
lease; a route policy can also cap its own part of that budget. A full path lane rejects before reading. The weighted lease starts at
zero for both declared and absent lengths and grows atomically by each valid
received increment before retention or copying. Invalid length headers and
oversized declarations retain their pre-read 400/413 precedence. For received
chunks, exact byte type, route maximum, declared overrun and final length
equality are checked before growth. Failed growth returns the route's typed
overload 503 without a capacity waiter or downstream dispatch; unlike the old
forecast reservation, it can require receiving one unadmitted chunk first.
Both leases remain held through downstream completion or unwind. The sum of
admitted logical payload weights never exceeds `maximum_retained_body_bytes`.
Lanes remain path-isolated; idle requests still occupy their own path permits,
but no speculative body bytes. Real-byte floods can still exhaust the shared
budget; no fairness or emergency-route availability guarantee follows.

One nonempty chunk reuses its immutable `bytes` even with surrounding empty
chunks. A second nonempty chunk promotes storage to one growing `bytearray`,
converted once to immutable bytes at completion. No per-chunk list or lease
collection is retained. Superseded chunk/message references are dropped before
the next receive; every 64 processed messages an AnyIO checkpoint permits
cancellation even when receive is always ready. This does not make synchronous
copies or downstream work preemptible. The retained-body budget does not bound
the ASGI chunk already delivered before validation, conversion/reallocation
copies, buffer capacity, allocator overhead, upstream buffering, or RSS.
Capacity qualification measures that envelope separately. The absolute deadline
continues across
admission, buffering, authentication, provider/database work, and response
completion. Deadline expiry and admission overload have distinct stable typed
responses. A downstream `TimeoutError` without owner-deadline expiry remains
an unexpected `500` defect.

Request admission reserves the smaller of one second and 10% of its configured
budget for a failure response. This reserve is inside the absolute budget;
ordinary work therefore stops earlier rather than extending the request after
timeout. Overload and timeout sends have a finite deadline, and a timeout
releases its work-class permit before attempting delivery. If delivery itself
exhausts the budget, cancellation propagates without another application-level
generic error response. This ASGI admission bound does not prove socket delivery,
Uvicorn fallback I/O, scheduler latency or the completion of independently owned
cleanup; those require their declared cooperative/cleanup and deployment bounds.

Every operation has a finite class or body-lane bound before its work starts.
The exceptions are named in the composed-application test: liveness and metrics
do no database or provider work, the browser identity service bounds session
lookups itself, and public browser navigation is rate-limited. Operator console
reads form two classes of four concurrent requests: the repository snapshot and
active baseline share the retained-state class; the installation and repository
catalogs, governance observation and governance comparison share the GitHub-backed
class. Every class, including the economics and activity reads, answers overload
with `503` and `overloaded`, distinct from `unavailable` for an expired deadline
or an unobservable provider. Public readiness is the exception: it discloses only
`not_ready`. Both bodies satisfy the route's published error schema, including its
nullable `retryAfterSeconds` where the schema has one.

Native JSON and model validation run synchronously on the event loop, where the
request deadline cannot interrupt them, and allocate one error per unknown
member. The configuration and production-cutover routes therefore count lexical
JSON elements in one linear pass before the framework parses the body. More
elements than the largest valid command can contain, or an unclosed string,
return the typed `422 {"code":"invalid_request"}`. This bounds the number of
parsed values and validation errors; it is not a CPU or allocator-peak claim.

A body that the framework cannot decode for a reason other than its syntax, such
as invalid text, an integer with too many digits or excessive nesting, receives
the same typed `no-store` answer as a syntax error. Routes with their own strict
decoder keep their own typed answer.

Configuration registration admits source validity by UTF-8 bytes, not Python
character count. Its transport envelope allows the worst-case six-byte JSON
escape expansion plus fixed framing, while the DTO and domain both enforce the
same 2,097,152-byte source ceiling. CPU-bound policy admission executes in one
no-queue cancellable worker process per backend process, so the absolute
request deadline can terminate the worker instead of waiting for synchronous
event-loop parsing. A concurrent registration receives typed unavailability
without submitting more parser work. Activation and rollback retain the
smaller operator-command body bound.

The observability routes are read-only projections. `/healthz` asserts process
liveness only. `/readyz` returns only `ready` or `not_ready`; exact dependency
classification remains inside bounded metrics and private diagnostics. A
connected runtime requires one distinct, header-safe constant-time metrics
bearer that cannot reuse another configured credential secret before rendering
`/metrics`; token comparison uses fixed-length digests and every
metrics projection is `no-store`, while deployment network isolation remains
independently required. Disabled local runtime may expose process metrics without that
connected credential. These routes neither decide planning nor claim
compatibility with an unadmitted external observability payload.

The workbench route authenticates the operator before use-case execution,
admits positive safe-integer path identities and a per-section limit in `[1,
20]`, and authorizes the exact repository scope before any persistence or replay
access. `401`, `403`, `422`, and `503` are typed and redacted. A successful
response is not a whole-ledger success claim: its replay status is explicitly
bound to the snapshot ledger revision.

The installation catalog route authenticates before resolving a bounded
installation grant and before any GitHub request. A complete empty catalog is
valid only for an empty grant; an independently failed installation remains a
typed partial row. The repository catalog route admits a positive safe
installation identity, page in `[1, 10000]`, and `perPage` in `[1, 100]`, then
revalidates installation identity and eligibility before using that exact
installation's credential. Its `401`, `403`, `404`, `409`, `429`, and `503`
responses are typed and redacted; provider bodies never cross the route.

The workflow-discovery route authenticates and delegates exact scope
authorization before provider reads, admits only an optional lowercase 40-hex
revision, and returns the exact resolved revision. Direct discovery and
proposal review share one capability-owned no-queue snapshot-reader admission
before credential or provider I/O; the direct route's local limiter only sheds
earlier and is not the resource invariant. Saturation is a distinct typed
unavailable outcome. Discovery therefore cannot consume the complete shared
GitHub exchange budget through an alternate entry point. CPU-bound analysis of
the acquired snapshot executes in one cancellable worker process while that
admission is still held, so the absolute request deadline terminates a long
analysis with the typed unavailable outcome and other requests stay served. Its
DTO omits source bytes, scripts, credentials, durable review state, and internal
policy compiler objects.

The governance-observation route resolves an exact current repository read
grant before provider access and projects only a bounded, re-bound,
best-effort, unbaselined state. Baseline read requires a fresh exact scope
grant before persistence. Baseline approval additionally requires exact
Origin and CSRF admission, binds one requested observation digest and complete
active predecessor pointer, and accepts no provider rule bytes from the
browser. Exact operation replay precedes a fresh provider observation. Every
successful retained response round-trips the complete canonical state and is
explicitly expected state rather than compliance evidence.

Browser login start redirects only to the profile-admitted Keycloak
authorization endpoint. Callback query multiplicity, transaction-cookie state,
OIDC code flow with PKCE, token verification, and identity are delegated to the
control-plane identity capability; the route clears the transaction cookie and
emits `Cache-Control: no-store` on every admitted result. Session and logout
responses are bounded and no-store. Repository-attestation start binds the
submitted operation and proposal before redirecting to GitHub; callback
consumes the exact transaction once, so a concurrent loser cannot relabel or
duplicate the retained review.

For secure production transaction cookies, both route setters and the two
callback cleanup policies use Path=/, the current settings-owned `__Host-`
name, Secure, HttpOnly, SameSite=Lax and no Domain. Development HTTP retains
its own names and callback-specific paths. Cleanup is attached at outer response
start, including classified errors, overload, deadline and redacted failures;
it is not limited to successful router returns. One cookie per callback
route/method remains sufficient. Old production transaction names are not read
or separately erased: interrupted attempts restart and expire naturally. The
session cookie and all current V2/legacy-completed operation contracts remain
unchanged. See [browser credential isolation](../../features/browser-credential-isolation.md).

Login start and callback each own an independent finite process-local token
bucket and return `429` with `Retry-After` without queueing when exhausted.
This bounds one process contribution; the ingress owner still owns source-wide
and replica-wide abuse controls. Back-channel logout has no such bucket, because
anonymous requests would spend it before the signed token is read and a real
logout would be refused. Its body lane admits eight requests at a time, holds each
permit from body reception through token verification and revocation, and answers
the next request with `503` and `overloaded` without queueing. A request whose body
has not arrived keeps its permit until the request deadline, so the lane bounds
concurrency and does not guarantee that a signed logout is admitted.

Uvicorn access logging is disabled so OAuth
`code` and `state` query values do not enter generic access logs. Forwarded
header trust is disabled; the edge owner validates public hosts and forwarding
metadata, while application authorization never derives authority from `Host`.

## 5. Fallback Behavior

```text
InvalidTransportInput => 4xx typed error
Unauthenticated => 401 typed error
Unauthorized => 403 typed error
UseCaseUnavailable => 503 typed error or FullCI fallback envelope when the route owns bootstrap response translation
UnexpectedException => 500 {"code":"internal_error"} with no-store plus one bounded private diagnostic
```

For the dynamic-plan authentication boundary, the transport algebra is exact:

```text
InvalidCredential => 401 {"code":"unauthenticated"}
ForbiddenIdentity => 403 {"code":"forbidden"}
AuthenticationDependencyUnavailable => 503 {"code":"plan_unavailable"}
UnknownOidcRejectionReason => 500 {"code":"internal_error"}
```

These bodies disclose only the HTTP class. OIDC reason codes, token content,
claim values, JWKS failure kinds, provider messages, and unexpected internal
classification details remain confined to internal typed handling and bounded
metrics.

`503` requires a declared unavailable result or exception owned by the relevant
capability contract. An arbitrary exception does not prove temporary dependency
failure or retry safety and therefore remains the generic redacted `500`. OIDC
rejection reasons are admitted by exact finite sets; any other reason is an
internal classifier defect and cannot enter the availability algebra.

CI economics, history, analytics, observation, budget and source routes map only
the refusals that their use case declares. Behind them only a declared access or
storage failure, unknown repository authority and the service's own expired
deadline are unavailability. A foreign or undeclared store result, a calculation
that fails outside storage and a downstream `TimeoutError` stay defects.
History, analytics and purpose-settings storage reports a stored row that cannot
be decoded as unavailable and does not translate a `TypeError` raised elsewhere
in a request transaction. A `ValueError` raised anywhere in that transaction,
including a model validation error, is still unavailable, because storage also
uses it for contradictory evidence found outside the row decoders. A defect that
surfaces there as a `ValueError` is therefore a `503` without a private diagnostic.

Routes cannot convert domain rejection into selected validation.

## 6. Audit And Replay Facts

The API layer may record request id, route id, response class, authenticated
principal reference, and redacted error code. It must not persist raw secrets,
tokens, signatures, or request bodies that contain credentials.

Every HTTP request receives a service-generated 128-bit correlation identity.
The service ignores caller-supplied correlation identities for internal
authority, binds its identity to the async request context, exposes it as
`X-Correlation-ID`, and clears the context after completion. Correlation is
diagnostic metadata and never participates in authentication or planning.

## 7. Forbidden Imports

```text
sqlalchemy
integrations and provider clients
runtime composition
known concrete service implementations
planning_core internals
verification_core internals
GitHub SDK clients
domain private modules
```

## 8. Proof Obligations

| Obligation                                                     | Falsifier                                                                                                                        |
|----------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------|
| Routes call public capability or application input ports only. | Route imports a provider adapter or concrete service implementation.                                                             |
| OpenAPI matches public DTOs.                                   | Snapshot changes without contract review.                                                                                        |
| Every retained route has one implementation owner.             | A supported route is absent from the stage-to-route inventory.                                                                   |
| Invalid transport input is rejected.                           | Missing repository identity reaches planner.                                                                                     |
| OIDC identity binds the parsed request.                        | A token for run A authenticates parsed request B.                                                                                |
| Bearer fields are unambiguous and documented.                  | Duplicate Authorization fields reach authentication or OpenAPI declares no security.                                             |
| Workbench scope and bounds precede persistence.                | An ungranted scope or limit above 20 reaches the repository.                                                                     |
| Provider inventory authority precedes GitHub I/O.              | An unauthenticated actor, foreign installation, or empty grant reaches the provider.                                             |
| Catalog partiality is truthful.                                | A failed installation or contradictory page becomes complete empty success.                                                      |
| Workflow discovery remains exact and read-only.                | Cross-scope or cross-revision evidence returns success, or the route registers or activates policy.                              |
| Governance observation remains read-only provider evidence.    | A provider observation persists expected state or claims compliance.                                                             |
| Governance baseline approval is explicit and request-bound.    | Wrong scope, Origin, CSRF, digest, predecessor, operation identity, or retained-state digest reaches accepted output.            |
| Governance baseline remains expected state only.               | A baseline response claims compliance, drift, provider enforcement, release readiness, or omission authority.                    |
| Control-plane credential planes remain disjoint.               | Session, workload bearer, or break-glass bearer are ambiguous or one authenticates as another plane.                             |
| Browser mutations are request-bound.                           | Wrong Origin/CSRF, insufficient role, mismatched scope, or an oversized body reaches mutation work.                              |
| Repository attestation remains proposal-bound.                 | GitHub reviewer evidence authorizes a different proposal, direct activation, provider write, dispatch, or omission.              |
| Config activation rechecks authority.                          | Activation succeeds without an exact retained receipt, unchanged proposal, current reviewer permission, and optimistic revision. |
| Error responses are typed and redacted.                        | Raw JWT or signature appears in response.                                                                                        |

## 9. Implementation Mapping

Target files:

```text
ci_coordinator/api/http/app.py
ci_coordinator/api/http/body_limits.py
ci_coordinator/api/http/control_plane_authentication.py
ci_coordinator/api/http/control_plane_security.py
ci_coordinator/api/http/dependencies.py
ci_coordinator/api/http/operator_ui.py
ci_coordinator/api/http/operator_ui_bundle.py
ci_coordinator/api/http/plan_authentication.py
ci_coordinator/api/http/routers/
ci_coordinator/api/http/contracts.py
ci_coordinator/api/http/errors.py
```

## 10. Acceptance Tests

- OpenAPI snapshot tests.
- route-to-use-case import-boundary tests.
- invalid request DTO tests.
- declared and chunked request-body bound tests.
- lexical-element bound tests at the largest admitted body size.
- path-lane and process-wide weighted retained-body saturation tests.
- non-liveness deadline, overload, cancellation, and timeout-ownership tests.
- composed-application tests for the login rate, retained-body budget, readiness,
  configuration-mutation and operator-read bulkheads, and body reception under
  the deadline.
- composed-application tests that every operation declares its exact caller roles
  or its other authority, that no single other role reaches it, and that every
  browser mutation needs its exact Origin and CSRF token.
- composed-application tests that every operation is bounded or a named exception
  and that every edge-owned `400`, `413`, `429` and `503` answer is published with
  a schema which its body satisfies.
- redacted error response tests.
- bootstrap fallback response contract tests.
- browser cookie, callback, dual-credential, Origin/CSRF, role, replay,
  governance-state identity, predecessor race, and response-binding tests.

## 11. Non-Claims

This module does not prove a deployed ASGI process, live bootstrap behavior, or
dynamic-omission authority. Its in-process limit also does not prove that an
ASGI server, reverse proxy, or load balancer rejects an oversized connection
before supplying a body chunk. The replay-payload bound excludes allocator
overhead, upstream buffering, transient conversion copies, and deliberate
post-request payload copies made by downstream code.

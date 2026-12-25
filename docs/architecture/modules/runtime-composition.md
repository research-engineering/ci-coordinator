# Runtime Composition Module Specification

Status: module specification

Last updated: 2026-08-21

## 1. Owned Invariant

The runtime composition module creates an executable process only for behavior
whose complete dependency closure is concrete, lifecycle-owned, and fail-closed.
It never substitutes an in-memory adapter for a durable or provider port merely
to make a route start.

```text
Runnable(mode) iff
  SettingsAdmitted(mode)
  and EveryMountedRouteHasConcreteUseCase(mode)
  and EveryUseCaseDependencyHasConcreteAdapter(mode)
  and EveryConstructedResourceHasExactlyOneLifecycleOwner(mode)
  and InitialReconciliationSucceededWithinBound(mode)
  and EveryUnavailableDependencyPreventsItsRouteFromClaimingSuccess(mode)
```

`SettingsAdmitted` is necessary but not sufficient. A process configuration can
be syntactically complete while the corresponding database, authenticated
provider, durable idempotency, or policy-projection adapter is absent.

## 2. Modes

| Mode                                            | Mounted behavior                                                                 | Readiness                                               | Forbidden behavior                                                         |
|-------------------------------------------------|----------------------------------------------------------------------------------|---------------------------------------------------------|----------------------------------------------------------------------------|
| `disabled`                                      | `/healthz`, `/readyz`, `/metrics`, `/api/v1/health`, `/api/v1/ready` only        | false with `runtime_mode_disabled`                      | webhook intake, plan issuance, operator mutation, selected dispatch        |
| `non_enforcing` before adapter closure          | no ASGI process                                                                  | typed startup rejection with sorted adapter identifiers | partial route mounting, in-memory durability substitute, selected dispatch |
| `non_enforcing` after adapter closure           | the complete candidate route set                                                 | derived from concrete dependency facts                  | selected dispatch or omitted-check success                                 |
| `enforcing` without production admission        | no ASGI process                                                                  | typed startup rejection                                 | selected dispatch, partial authority, fallback suppression                 |
| `enforcing` after admission and adapter closure | complete route set with receipt-bound selected issuance only for active scopes   | derived from concrete dependency facts, not receipt age | unscoped omission, receipt-free selected plans, override bypass            |

The second row is a deliberate safety boundary. Mounting only a subset of
stateful routes would make the deployment appear available while silently
dropping a promised protocol surface; using ephemeral state would make retry
and restart behavior contradict its idempotency contract.

Readiness does not include the receipt lifetime. A process whose receipt expired
still issues FullCI plans, so withdrawing it would remove the fallback. An expired
receipt authorizes no selected plan, and the next restart with it is refused. The
enforcing process therefore exports the expiry of its startup receipt, and an alert
reports it one day ahead. A receipt that was staged later has its own lifetime,
which this series does not show.

## 3. Ownership

| File                                   | Responsibility                                                                                                            |
|----------------------------------------|---------------------------------------------------------------------------------------------------------------------------|
| `runtime/environment.py`               | the sole source-level read of process environment values and immutable mapping snapshot                                   |
| `runtime/application.py`               | entrypoint-evidence validation, mode selection, redacted composition-failure projection                                   |
| `runtime/composition.py`               | production-admission preflight, durable authority registration, and the shared connected dependency graph                 |
| `runtime/control_plane_composition.py` | optional Keycloak human and workload identity, opaque-session persistence, role admission, and mutation integrity closure |
| `runtime/identity_preparation.py`      | startup without an available identity provider and its repeated background preparation                                     |
| `runtime/readiness.py`                 | single-flight inductive database, background-service, and JWKS dependency probes                                          |
| `runtime/reconciliation_service.py`    | periodic single-flight reconciliation ownership                                                                           |
| `runtime/resources.py`                 | startup, shutdown, drain, and external-resource close order                                                               |
| `runtime/server.py`                    | withdrawal of an unfinished startup when a termination signal arrives                                                     |
| `runtime/__main__.py`                  | executable server invocation and redacted startup-rejection projection                                                    |
| `runtime/__init__.py`                  | intentionally small public composition surface                                                                            |

The runtime module may import public composition APIs from the owning contexts,
HTTP DTOs, observability projections, admitted settings, and server
infrastructure. It may not import private predicates, execute SQL, or perform
provider HTTP directly; planning, verification, identity, persistence, GitHub,
and authorization decisions remain in their owners.

The executable main module imports the server application only when `main()` is
invoked. Replaying that module under a worker's guarded main name does not import
the server application through this edge. Interpreter admission, settings and
composition rejection, server options and shutdown ordering remain unchanged;
this does not bound worker startup duration or change worker isolation.

## 4. Constructive Non-Enforcing Closure

Both admitted modes are now constructible. Before either mode is constructed,
the composition root parses the bundled caller inventory and its finite
entrypoint disposition. Missing, malformed, unknown, or unmatched evidence
causes one redacted startup rejection. This remains local package evidence and
does not transfer an external caller.

`disabled` constructs only observability routes. `non_enforcing` constructs one
typed graph containing PostgreSQL units of work, GitHub App transport, bounded
OIDC JWKS retrieval, request-bound authentication, signed fallback issuance,
hot config registration and activation, audited operator controls, capacity
shaping, reconciliation, shadow evidence, provider inventory, exact-commit
workflow discovery, readiness, and lifecycle ownership.
The graph constructs exactly one shared workflow snapshot reader for direct
discovery and proposal review. Its capability-owned no-queue admission bounds
provider work and the following worker-process analysis across both entry points;
route-local admission is only earlier load shedding and cannot replace this
composition invariant.
When the complete control-plane identity block is admitted, the same graph also
constructs Keycloak human and workload identity, opaque PostgreSQL sessions,
role admission, one-use GitHub reviewer attestation, and proposal activation.
No Keycloak or GitHub bearer token is persisted in a session. When the block is
absent, identity, repository-attestation, and configuration-mutation routes are
not mounted; break-glass remains limited to its emergency safety operations and
Actions OIDC remains independent.
Only these identity paths need Keycloak. Startup waits at most five seconds for its
discovery document and keys. When either is unavailable, the process serves plans,
webhooks and break-glass controls, no sign-in can complete, and the preparation is
recorded as `identity_provider_prepare` and repeated in the background. The start of
sign-in reads only the discovery document: without it the route returns 503, but
without the keys it still redirects to the realm, and the callback fails. Only the
diagnostic therefore shows missing keys. Keycloak is not a readiness dependency,
because withdrawing the replica would also stop the traffic that does not need it.
Any other preparation failure refuses the startup.
Connected composition passes the one admitted optional outbound proxy URL to
the shared GitHub App transport, GitHub Actions JWKS provider, Keycloak clients,
and GitHub reviewer OAuth adapter. Every client retains `trust_env=False`.
Absence preserves direct routing; presence cannot create a mixed direct/proxied
graph for these owned clients. At client construction, an injected test
transport and an explicit proxy are mutually exclusive: `not (T and P)`.
This is at most one, not exclusive-or; `T = false, P = false` is the
ordinary direct-client case.
The graph receives no production request authority, so the planning service can issue
only FullCI. It has no selected-dispatch or successful omitted-check publisher
capability.

`enforcing` is a separate composition path. Before allocating provider clients
or the serving engine it reads one bounded final-component-no-symlink canonical receipt,
verifies its Ed25519 signature and temporal bounds, binds it to the packaged
production build identity and exact deployment and scope inputs, and derives a
production-admission authority. One bootstrap coroutine creates, uses, and
disposes a short-lived registration engine in one event loop while registering
the exact verified authority and scope bindings transactionally. Only after
that engine is disposed does composition allocate the fresh serving engine and
GitHub or JWKS clients. Any expiry, conflict, or registration failure rejects
startup before those runtime resources exist. The shared connected dependency
graph receives the opaque authority value; it never
receives an ambient boolean. A request outside its scope or under a subject
force-FullCI or repository omission-disable control has no selected-execution
authority.
Composition is synchronous and must run before an event loop starts. That
precondition is checked before the first external resource is allocated. If
construction fails after any subset of engine or HTTP owners exists, the
composition root closes that subset in reverse construction order before it
returns a redacted rejection; the original failure remains primary.
The ASGI lifespan yields only after one reconciliation round succeeds within
the admitted startup timeout. First-round failure, scheduler failure, stop, or
timeout raises a redacted startup error and drains before any route is served.
The first round budgets its own share of that timeout and succeeds with runs still
due; [Reconciliation](reconciliation.md#6-runtime-and-failure-behavior) owns the shares.
Preparation before that round also starts the webhook worker process, so the first
burst of deliveries does not wait for a cold start. This is bounded to 10 seconds and
is only an optimization: if it fails, startup continues and the first delivery starts
the worker.
Preparations run one after another before the round and outside its startup timeout.
The webhook worker and an unavailable identity provider therefore add at most 15
seconds to it, and neither can shorten the budget of the first round.
`SIGTERM` or `SIGINT` during the ASGI startup withdraws it: a running
preparation or first round is cancelled, the owned resources drain within the
cleanup partition, and no listener opens. This includes a signal that arrives
after the startup outcome is published, up to the last check before Uvicorn
creates the listener. A signal after that check takes the normal stop: a
listener that is just being opened closes again without entering the serving
loop. In both cases, as after any graceful stop, a process stopped by `SIGTERM`
then ends by that signal, and one stopped by `SIGINT` exits with status 0. PID 1
of a container ignores a signal without a handler, so a runtime that is PID 1
exits with status 0 after `SIGTERM` too. A startup that fails on its own still
exits with status 3.
A later failed round makes readiness false until a successful recovery round.
Each transaction of a round, from pool checkout to commit, has a client-side
bound of 90 seconds. The bound is longer than the server-side transaction timeout,
so a responsive server reports its own failure first; a connection that accepts
bytes but never answers fails the round, and the next round uses another
connection. The bound applies to each transaction and not to the round, because a
full claim batch can legitimately run for hours. A running round that completes no
transaction within the stall bound, which is the provider poll bound plus two
transaction bounds, makes background health false until it makes progress. Waiting
between rounds is not a stall.
Readiness samples background health after its asynchronous dependency probes,
which defines one final-observation linearization point. Periodic cadence begins
after terminal completion, not after a round is merely started.

While resources are constructed, composition binds exactly one readiness
lifetime participant to the same managed database probe used by the authorized
workbench. After preparation and first reconciliation, startup rechecks its
authority, activates resources and the probe synchronously, and yields without
another suspension. Close revokes readiness admission and publication before
its first await. It joins startup, the runtime wave and its direct probe
children, then the database worker and retained public connection finalizer,
before background drain or external resource closure. A failed connection close
blocks this mandatory barrier, including repeated cleanup attempts.

Readiness retains one demand-driven wave with at most eight runtime waiters and
sixteen database waiters. Cancelling an individual waiter leaves shared work
alive; shutdown cancels and joins it. A waiter rechecks lifetime after shielding.
Completed dependency facts are distinct from unresolved slots; overload and
caller cancellation do not create dependency observations. No sampler, response
cache, zero-demand freshness or restart guarantee is introduced. Background
health is the exception: every metrics exposition reads its current in-memory
state.

The admitted shutdown timeout partitions the server's graceful drain, runtime
cleanup and orchestration reserve. With an admitted total of 30 seconds, these
are 15, 14 and 1 seconds respectively. Background drain receives 7 seconds
inside the original 14-second cleanup partition, after the readiness barrier
and followed by GitHub transport close,
JWKS close and engine disposal within that same cleanup deadline. A
deadline breach is terminal and redacted; the deployment may then terminate the
process. The reconciliation drain receives half of the cleanup partition,
not half of the process total. A deadline with an
unsettled cleanup child enters `cleanup_pending`; the runtime remains not ready,
cannot restart or retry cleanup, and advances to `deadline_exceeded` only when
the child settles. A deadline fence prevents that child from initiating any
later close operation, although one already active third-party close can finish
after the deadline. Cleanup exception objects and causes never cross the
lifespan logging boundary. This is a cooperative asynchronous bound and does not
claim control over code that blocks the event loop or suppresses cancellation
indefinitely.

Generic pre-deadline cleanup retry remains valid for unattempted or independently
retry-capable resources, while completed resources are skipped. GitHub, Keycloak
and Actions JWKS HTTP clients instead retain their first close outcome because
their pinned client may make a repeated close a no-op after partial failure.
Such failure or cancellation remains terminally incomplete and cannot set the
runtime's successful-close marker. The existing process shutdown/operator owner
handles that uncertainty; no physical-release or automatic-recovery guarantee
is implied. Keycloak's outer component sequence remains retryable without
resetting its consumed HTTP child. Late settlement cannot renew an expired
cleanup deadline or reactivate the runtime. Details and native oracles are in
the [close-outcome design](../../features/http-close-outcome.md) and its
[implementation plan](../../features/http-close-outcome-implementation-plan.md).

```text
ConstructedNonEnforcingRuntime
and ProductionRequestAuthority = absent
and NoSelectedDispatchCapability
and NoOmittedSuccessPublisher
=> RunnableShadowCandidate
and not AuthoritativeDynamicCI
```

```text
ConstructedEnforcingRuntime
and RepositoryScopeAdmitted
and ActiveScopeGeneration(RepositoryScope, Receipt)
and ValidProductionAdmissionReceipt(Receipt)
and CurrentSourceAndProviderObservationEquals(Receipt)
and not ForceFullCI(Subject)
and not DisableOmission(RepositoryScope)
=> SelectedExecutionMayBeIssued

otherwise => FullCI
```

`Receipt` is the retained receipt that the active generation of the scope names; it
is verified again for each request. Registering a receipt at startup activates no
generation. [Production admission](../cross-cutting/production-admission.md#6-request-and-issuance-admission)
owns the transactional predicate and its time bound.

Constructive evidence is the typed graph plus native unit, PostgreSQL restart,
HTTP/OIDC, readiness, lifecycle, and full-composition witnesses. The
full-composition witness starts the ASGI lifespan against real PostgreSQL,
proves readiness, authenticates a request, obtains an exact durable signed
FullCI replay, and registers and activates a config epoch without a process
restart. Its enforcing path additionally consumes a real signed receipt,
registers the exact authority and scope rows before serving, and proves that a
tampered receipt cannot allocate the database or provider clients.

### Dedicated Server Diagnostics

Before serving, the executable installs one bounded server-record adapter on
the dedicated `uvicorn` logger, with `uvicorn.error` propagating only to that
parent. It then passes `log_config=None` so Uvicorn cannot reinstall its default
raw formatter. Access logging stays disabled; root and unrelated logger owners
are untouched. Foreign handlers or a conflicting server logger configuration
are rejected rather than silently replaced. This is a fresh dedicated-process
profile, not an integration contract for an arbitrary embedding host.

The Uvicorn 0.53 template catalog maps exact native-severity/template pairs to
finite reasons. It never formats arguments or copies message text, extras,
source paths, `exc_text`, `stack_info`, exception notes or locals. With genuine
`exc_info`, only exception class is retained. Already-formatted Starlette
failed-lifespan messages, unknown strings and non-string messages instead emit
`unclassified_server_event` at the original supported level. They are not
silently dropped or labelled as success. When the message is itself an exception,
as for a listener address that cannot be opened, the event also retains its class.
A refused startup names its cause in a separate `unexpected_failure` event under
the [observability failure contract](observability.md#8-failure-behavior).
Malformed projection inputs produce a fixed ERROR diagnostic-contract event.
Server-generated correlation metadata does not claim the HTTP request's
correlation identity.

This projection preserves HTTP error handling before/after response start,
lifespan failure messages' control semantics, startup refusal, shutdown, drain,
cancellation and readiness/metric decisions. It does not turn every shutdown
failure into a new nonzero process exit. Sink failure remains non-authoritative
under the [observability failure contract](observability.md#8-failure-behavior),
with no raw fallback. Real pinned h11 and Starlette lifespan witnesses through
the installer/entrypoint are required in native CI, including message-only and
failing-handler paths. TestClient or formatter-only tests do not qualify that
boundary. Rich stack coordinates and process-wide logging secrecy are not
claimed.

## 5. Container Artifact Contract

The supported deployment artifact is the digest-addressed OCI image built by
the root `Dockerfile`. A source checkout, editable development environment, or
standalone wheel is not a deployment artifact.

```text
DeployableImage(i) :=
  ImmutableDigest(i)
  and ContainsLockedRuntime(i)
  and ContainsAlembicConfigAndRevisionChain(i)
  and RunsAsNonRoot(i)
  and StartsWithoutSourceMount(i)
  and ExposesBoundedLiveness(i)
```

The image contains `/app/backend/alembic.ini`, the Alembic environment, and the
complete revision chain. Migration is a separate deployment action using
`CI_COORDINATOR_MIGRATION_DATABASE_DSN`; the default placeholder fails closed.
The migration principal owns DDL and declaration changes. The service uses
`CI_COORDINATOR_DATABASE_DSN` for a separately attested runtime principal that
cannot perform DDL.

The container witness builds without a source mount, starts disabled mode,
proves CPython and non-root identity, executes liveness, admits the embedded
operator UI bundle without publishing it in disabled mode, admits the migration
CLI, and verifies the exact packaged revision inventory. It does not migrate a
production database or prove a registry digest, signature, platform rollout,
or backup policy.

A separate bounded build-input command qualifies the actual
pinned Node/Corepack bootstrap, the pnpm owner hash with a cold wrong-hash
negative, the fresh-home boundary against an actual installed cache, and the
native Docker context with synthetic excluded markers and required-source byte
positives. Existing Node images, Python/uv pins and isolated frozen build steps
remain unchanged. The independent final-image smoke rejects the finite named
distribution/executable set: setuptools, debugpy, pytest, Ruff, mypy, Proofkit,
uv and the Node/npm/Corepack/pnpm toolchain.
See [build input admission](../../features/build-input-admission.md).
Source counterguards for uv are not adversarial native qualification; this
witness does not implement a package installer, trust registry or general
reproducibility/secret scanner. The standalone qualification has a 570s internal
total under a separate 600s catalog budget; it does not consume container.smoke's
own 1800s, of which one emulated image build may use 1500s. Work reserves 60s for
Docker/host cleanup and child termination. Late completion or uncertain cleanup cannot produce a qualification receipt;
the first failure or cancellation remains primary. The CI command catalog owns
independent wiring in the same 45-minute job. No absolute OS-kill guarantee is implied.

## 6. Failure Algebra

```text
RuntimeSettingsRejection(field) -> process exits 2 with code and field identity
RuntimeDependencyConfigurationError -> redacted runtime_dependencies_unavailable
InvalidEntrypointEvidence -> process exits 2 with a resource category only
DisabledRuntime -> liveness 200; readiness 503; no mutable or planning route
InitialReconciliationFailureOrTimeout -> ASGI startup rejected; no route served; exit 3
TerminationSignalDuringStartup -> drained without a listener; ends by SIGTERM; exit 0 after SIGINT
IdentityProviderUnavailableAtStartup -> startup continues; no sign-in completes; preparation repeated every 30 seconds
NonEnforcingDependencyFailure -> readiness false or typed unavailable/FullCI-safe response
InvalidProductionAdmission -> process exits 2 with production_admission_unavailable
```

No failure projection contains a settings value, DSN, private key, webhook
secret, bearer token, raw request body, or stack trace.

## 7. Required Falsifiers

- a module other than `runtime/environment.py` reads `os.environ`;
- a malformed bundled caller inventory reaches ASGI construction;
- a malformed, unknown, or caller-unmatched entrypoint disposition reaches ASGI construction;
- disabled mode mounts a plan, webhook, override, workbench, or asset route;
- non-enforcing mode starts with an invalid key or missing required process fact;
- a partial or disabled control-plane identity block mounts an identity or
  repository-mutation route;
- control-plane identity is enabled while a session repository, Keycloak
  adapter, reviewer-attestation dependency, or role admission is absent or
  ephemeral;
- non-enforcing mode serves before its first successful reconciliation round;
- an unavailable identity provider refuses the startup, delays it beyond its bound,
  or makes readiness false, or a later available provider needs a restart;
- shutdown wins before first-round publication but startup is still admitted;
- a termination signal arrives during the ASGI startup and a listener still opens;
- concurrent close changes startup state but lifespan later reactivates it;
- a failed periodic round leaves readiness true before a recovery succeeds;
- readiness returns success from a background-health sample taken before a
  blocking dependency probe that observes a later failed round;
- a composition rejection leaks a secret-bearing setting value;
- a failure after engine, GitHub, or JWKS construction leaves any previously
  constructed resource open;
- connected composition supplies different proxy identities to GitHub API,
  GitHub reviewer OAuth, Keycloak, and Actions JWKS clients, or ambient proxy or
  certificate variables affect any of those clients;
- composition starts inside an active event loop and allocates a resource;
- a constructed external resource has no shutdown owner;
- the complete shutdown sequence can exceed its configured owner deadline, or
  its rendered failure traceback contains a provider diagnostic;
- reconciliation drain receives the complete outer shutdown budget;
- unsettled cancellation is hidden or a new close operation starts after the
  cleanup deadline fence;
- a timed-out reconciliation drain makes a later safe close impossible;
- one failed external close causes already closed resources to be closed twice
  or makes an unattempted or independently retry-capable resource unreachable;
- repeated HTTP close hides a retained unsuccessful outcome, falsely marks the
  child closed, or renders an orphaned close-task failure;
- a composed route dispatches selected work or marks an omission successful;
- an enforcing runtime starts from a mode string or credential presence without
  a valid same-binding production-admission receipt;
- a valid receipt reaches provider-client allocation without exact durable
  authority and scope registration;
- a tampered receipt allocates a database engine, GitHub client, or JWKS client;
- a selected plan omits the exact production-admission receipt identity;
- an out-of-scope repository or durable force-FullCI override receives selected execution;
- shadow evidence is recorded under an epoch id instead of the precommitted rollout-profile id.
- the image starts only when repository source is mounted;
- the default Alembic placeholder can reach a database;
- the service runtime principal can perform migration DDL;
- the image omits any admitted Alembic revision.

## 8. Non-Claims

This module owns local composition and authenticated receipt consumption. It does not
authenticate live deployment credentials, prove provider availability or SLOs,
publish a successful coordinator check, migrate an external bootstrap caller,
satisfy the precommitted rollout profile, or make receipt evidence true. Those
predicates remain external deployment evidence asserted by the configured
admission authority.

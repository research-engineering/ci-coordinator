# Observability Module Specification

Status: as-built backend specification

Date: 2026-07-17

## 1. Decision

The service exports bounded Prometheus metrics, service-owned correlation
identities, and redacted JSON request diagnostics. Durable PostgreSQL state and
the audit ledger remain the authority for product facts; telemetry is a
loss-tolerant operational projection.

```text
ObservableOperations :=
  StandardMetricsProtocol
  and BoundedCardinality
  and ActionableObjectives
  and ExecutableAlerts
  and RedactedCorrelation
  and TelemetryCannotChangeDomainDecision
```

The official Python Prometheus client is preferred to a custom exporter because
it supplies a concurrency-safe registry, standard metric types, process
collectors, and the current text exposition contract. A custom implementation
would duplicate protocol and concurrency ownership without adding product
meaning.

OpenTelemetry is not a runtime dependency in this release. GitHub Actions does
not carry an admitted W3C trace context through the complete planning and
reconciliation loop, and no deployment-owned OTLP collector or retention policy
is selected. Adding an SDK and exporter would therefore add lifecycle and
failure modes without proving end-to-end causality. A later deployment may add
zero-code OpenTelemetry instrumentation when it owns the collector, sampling,
retention, and data-classification policy.

## 2. Owned Invariant

Operators can diagnose degraded safety, availability, latency, and optimization
state without exposing secrets, creating unbounded series, or allowing
telemetry to influence a CI decision.

```text
For every domain decision d and telemetry outcome t:
  decide(input, t=success) = decide(input, t=failure)
```

Any telemetry write exception is contained at the projection boundary. Metric
construction failure is a startup failure because a process that promises an
operability surface must be able to construct it.

## 3. Dataflow

```mermaid
flowchart LR
  HTTP["HTTP request"] --> CORR["Service correlation identity"]
  CORR --> ROUTE["Bounded route template"]
  ROUTE --> METRICS["Prometheus counters, gauges, histograms"]
  ROUTE --> LOG["Redacted JSON completion event"]
  PLAN["Issued plan result"] --> METRICS
  PLAN --> ID["Durable issued-plan identity"]
  ID --> LOG
  READY["Dependency readiness facts"] --> METRICS
  RECON["Reconciliation outcomes"] --> METRICS
  METRICS --> SCRAPER["Deployment-owned Prometheus"]
  SCRAPER --> RULES["Recording and alerting rules"]
  STATE["PostgreSQL state and audit ledger"] -. "authoritative investigation" .-> OPERATOR["Operator"]
  LOG -. "correlation lookup" .-> OPERATOR
  RULES --> OPERATOR
```

No arrow returns from `METRICS`, `LOG`, `SCRAPER`, or `RULES` to planning,
verification, issuance, or reconciliation decisions.

## 4. Public API

```text
GET /healthz       -> JSON liveness
GET /api/v1/health -> JSON liveness
GET /readyz        -> generic JSON readiness
GET /api/v1/ready  -> generic JSON readiness
GET /metrics       -> authenticated Prometheus text exposition in connected runtime
```

`/readyz` returns HTTP 503 exactly when a dependency required by the selected
runtime path is unavailable, but its public body exposes only `ready` or
`not_ready`. Exact dependency classes remain bounded internal metric labels and
private diagnostics. Every readiness response is `no-store`, so neither a stale
ready state nor a stale failure can be reused across dependency transitions.

Runtime waves project completed true facts as one and completed false facts as
zero. A still-unresolved dependency removes only its named gauge child; it is
not a dependency failure and cannot reuse an earlier ready sample as current
evidence. Missing required facts still make the overall response not ready.
Only the current live wave can publish partial or final facts, and its overall
result samples background health after probes. Overload and caller cancellation
publish no sample.
Stop can publish lifecycle unavailability, but not fabricated database or
provider failures; obsolete completions cannot overwrite a later observation.
Late database-only prefix progress does not refresh an expired runtime sample.
This is demand-driven observation, not a freshness or zero-traffic guarantee:
`ci_coordinator_ready` and `ci_coordinator_dependency_ready` describe the last
readiness wave, and `ci_coordinator_ready` is zero before the first one. A
deployment must therefore request `/readyz` on every replica at the interval that
the [deployment obligations](../../reference/service-level-objectives.md#6-deployment-obligations)
require.

The background-health gauges do not depend on readiness requests. Each metrics
exposition reads them from the in-memory state of the background owner, without
a timer or a database query.

`/metrics` uses the content type emitted by
`prometheus-client`; it is not a product JSON API.
After exact bearer admission, an ordinary exposition failure returns an empty
503 with `Cache-Control: no-store` and a redacted `metrics_exposition`
diagnostic. Cancellation propagates; an authentication rejection never renders
metrics or diagnoses a collector. A failed optional diagnostic cannot change
the response.

Connected runtime requires one deployment-owned, header-safe bearer whose value
cannot reuse any configured credential secret before metric rendering.
Comparison uses fixed-length digests and every metrics response is `no-store`. Disabled local runtime may
expose process metrics without this connected credential. The deployment must
still restrict the endpoint at the network boundary: application
authentication does not prove scrape-source identity, distributed abuse
control, or observability-network isolation. The endpoint has no repository,
actor, credential, source, signature, or token labels.

## 5. Cardinality Contract

| Dimension                                                 | Admitted source                                                           |                       Bound |
|-----------------------------------------------------------|---------------------------------------------------------------------------|----------------------------:|
| `result`, `reason`, `mode`, `state`, `surface`, `outcome` | Closed code-owned set plus `other`                                        |                    Constant |
| HTTP `method`                                             | Seven standard methods plus `OTHER`                                       |                           8 |
| HTTP `route`                                              | FastAPI route templates captured before router inclusion plus `unmatched` | Application route count + 1 |
| HTTP `status_class`                                       | `1xx` through `5xx` plus `unknown`                                        |                           6 |
| readiness `dependency`                                    | Constructor-admitted process dependency identifiers                       |    Runtime dependency count |

Repository names, refs, SHAs, pull request numbers, workflow run identifiers,
plan identifiers, audit identifiers, exception messages, and caller paths are
forbidden metric labels. They belong in bounded logs or authenticated read
models.

## 6. Required Signals

- plan requests by terminal result;
- FullCI fallback by bounded reason;
- planner FullCI decisions that the verifier admitted, by bounded reason;
- verifier rejections of a planner candidate by bounded reason, never including an
  admitted FullCI decision of the planner;
- omitted checks of an admitted candidate by the state of their responsibility
  paths: `paths_matched` when each has a graph node, `path_unmatched` when one has
  none, and `not_compared` above the path-matching work limit. Patterns for future
  files are legal, so `path_unmatched` is a reason to review, not a failure;
- signed-envelope outcomes;
- invalid OIDC by bounded reason;
- configuration activation and compare-and-set conflict outcomes;
- shadow comparisons by terminal classification and the unsafe-omission counter;
- runner-snapshot freshness and shard capacity decisions, only for plans whose
  production authority was prepared;
- failed target proofs, including unavailable execution inputs, as conservative
  capacity decisions with their reason, for authorized plans and for unauthorized
  plans with omissions;
- planning unavailability by a closed stage and reason algebra;
- GitHub API unavailability by bounded surface;
- webhook deliveries refused as unavailable, by a full or expired queue, failed worker or
  unavailable store;
- webhook deliveries ignored without a record by repository admission;
- HTTP count and duration by method, route template, and status class;
- overall and dependency readiness gauges;
- completed database readiness checks by closed private reason;
- reconciliation background health, terminal transitions, and round outcomes;
- CI-economics subjects registered for collection and collection-item attempts by
  the closed capability outcome algebra;
- expiry time of the production-admission receipt, only in a process that was
  admitted with one;
- standard process, Python runtime, and garbage-collection collectors.

The normative objective formulas and alert thresholds are owned by
[`docs/reference/service-level-objectives.md`](../../reference/service-level-objectives.md).
Executable Prometheus rules are owned by
[`deploy/observability/ci-coordinator.rules.yml`](../../../deploy/observability/ci-coordinator.rules.yml).

## 7. Correlation Contract

Every HTTP response receives a fresh 128-bit service-generated correlation
identity. A caller-supplied correlation header is ignored. The completion log
contains:

```text
event, observedAt, service, level,
correlationId, method, route, statusCode, durationMs
responseCompleted, termination
```

After successful plan issuance it additionally contains:

```text
issuedPlanRecordId, planId, repositoryId, workflowRunId, runAttempt
```

`issuedPlanRecordId` joins to durable issued-plan state and its pair-owned audit
event. The provider run identity joins to reconciliation subjects. These fields
are diagnostic coordinates, not authorization evidence.

An `unexpected_failure` diagnostic that is recorded while a request is handled
carries the identity of that request, so every planning stage joins to the response
that it changed. A shared readiness wave keeps the identity of the request that
started it. Work without a request, such as a reconciliation round, receives a fresh
identity that matches no response.

`http_request_completed` records invocation termination, not client receipt.
`statusCode` is the status of a successfully returned ASGI response-start
send, or null if none returned. `responseCompleted` requires a successfully
returned final body send, or final trailers when declared. `termination` is
one of `completed`, `work_timeout`, `response_timeout`, `cancelled`,
`exception`, or `incomplete`. Only the request owner's existing timeout
handles establish owned expiry; cancellation text and bare downstream
`TimeoutError` do not. First owned expiry is retained. No 499 or 503 is
invented, and observation never sends a response.

One outer HTTP observer sees the existing error middleware's actual response.
The plan route supplies authenticated/typed-result facts without counting a
terminal result. The observer counts once after completion or failure;
signed-envelope, fallback and durable diagnostic observations remain at
issuance. An admitted Issued envelope is not a completed response. Timely
completion freezes the result and success latency before later cleanup;
owned expiry before a late completion remains `timed_out`, even if the
application suppressed cancellation. A failed send preserves the original
exception and cannot cause issuance to run again.

HTTP counts describe acknowledged starts, not completed successes. Only
completed `issued` plan responses enter the plan success histogram, using
duration through final send; other route histograms retain invocation duration.
HTTP and plan sinks are configured independently, including standalone plan
applications. Telemetry is lossy, process-local and never authorization.
The bounded rationale and alternatives are in
[request outcome observation](../../features/request-outcome-observation.md).

## 8. Failure Behavior

| Failure                              | Required behavior                                                                                                                 |
|--------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------|
| Metric update fails                  | Preserve the product outcome; omit only that observation.                                                                         |
| Metric exposition fails              | Return 503; never fabricate a successful empty registry.                                                                          |
| Required dependency unavailable      | Readiness false and dependency gauge zero.                                                                                        |
| Required dependency unresolved       | Readiness false; remove only its named dependency sample.                                                                         |
| Structured logging fails             | Preserve the product outcome; count the lost record; no raw fallback print.                                                       |
| Secret-like field reaches logger     | Recursively replace the value with `[REDACTED]`; whole words, their plurals and common aliases match, substrings do not.          |
| Final record exceeds its byte budget | Replace deterministic largest caller fields with `[RECORD_LIMIT]`, consider `event` last, and record `record_limit` sanitization. |
| Unknown route or method              | Project to `unmatched` or `OTHER`; never use caller text as a label.                                                              |
| Process restarts                     | Counters restart; deployment-owned Prometheus handles resets through `rate`/`increase`.                                           |

Ordinary structured events default to native and JSON `INFO`. The emitter's
trusted severity parameter admits only `INFO`, `WARNING`, and `ERROR`; caller
fields cannot override it. `unexpected_failure` uses native and JSON `ERROR`,
retaining only exception class, a closed stage and fixed reason plus service,
build, time and correlation metadata. A class whose name cannot be read is reported
as `unavailable` and does not replace the public error response. Messages, arguments, causes, notes,
tracebacks, source lines, locals and frame coordinates remain excluded.
`reconciliation_loop` distinguishes an unexpected terminal periodic-loop
exception from an ordinary failed `reconciliation_round`.

A refused startup names the stage where it stopped: `resource_prepare` when a
process-lifetime resource could not be prepared, `reconciliation_startup` when the
first reconciliation round did not finish within its startup bound, and
`reconciliation_round` when that round failed. `identity_provider_prepare` records an
unavailable identity provider, which does not refuse the startup: one event for the
first attempt and one for each unsuccessful repetition.

Every completed database readiness wave increments
`ci_coordinator_database_readiness_results_total` by its closed reason. When the
reason differs from the previous one, the process emits one
`database_readiness_changed` event with the same reason: `ERROR` for
`audit_chain_invalid` and `audit_head_invalid`, `INFO` for `ready` and
`audit_verification_in_progress`, and `WARNING` for every other reason. The wave
owns this signal, so a failure that is found while no request waits is also
reported. The public readiness body stays identical for every reason.

The dedicated runtime's stream handler reports formatting/write/flush failure
back to the structured boundary without stdlib's raw `handleError` output.
The boundary counts each failed record and attempts at most one fixed ERROR
fallback. In a composed runtime, a failed request or diagnostic record also increments
`ci_coordinator_instrumentation_failures_total{surface="logging"}`, so a dead log
stream stays visible to the scraper. The logger of server lifecycle messages exists
before the metrics and has no such series. A failed fallback or failed counter
is contained without recursion or raw printing; failure to construct safe metadata
is also contained. This is loss-tolerant telemetry, not delivery acknowledgement or a
new alert/SLO.
A completed record is bounded canonical JSON; an interrupted stream write can
leave partial safe bytes and does not prove an atomic or durable record.
Foreign handlers on the dedicated event logger are not silently adopted.

Application boundaries that deliberately convert dependency or projection
exceptions into FullCI must propagate cancellation and emit one bounded
planning-unavailability observation. Exception type, message, repository, and
request identity are not metric labels:

```text
CaughtPlanningFailure(stage, reason)
  => FullCI or withheld selected execution
  and planning_unavailable_total{stage, reason} += 1

CancelledPlanningWork => propagate cancellation
```


## 9. Proof Obligations

| Claim                           | Smallest falsifier                                                    |
|---------------------------------|-----------------------------------------------------------------------|
| Exposition is standard.         | `/metrics` returns JSON or a non-Prometheus content type.             |
| Cardinality is bounded.         | A raw path, repository, ref, or exception becomes a label.            |
| Telemetry is non-authoritative. | A metric or logger exception changes an issued plan.                  |
| Readiness is observable.        | A failed required dependency leaves `ci_coordinator_ready` at one.    |
| Correlation is service-owned.   | A caller controls the response correlation identity.                  |
| Readiness state is epoch-local. | A readiness response is cacheable across a dependency transition.     |
| Issuance is traceable.          | A successful plan log lacks provider-run or durable-plan coordinates. |
| Safety failures are alertable.  | Unsafe omission has no executable alert, or no outcome can raise it.  |
| Ledger failure is attributable. | A changed audit row and ordinary catch-up have the same signals.      |
| Rules match emitted series.     | A rule references a metric or label value the runtime cannot emit.    |

## 10. Implementation Mapping

```text
ci_coordinator/observability/metrics.py
ci_coordinator/observability/runtime_metrics.py
ci_coordinator/observability/request_observation.py
ci_coordinator/observability/logging.py
ci_coordinator/observability/readiness.py
ci_coordinator/api/http/correlation.py
ci_coordinator/api/http/routers/observability.py
ci_coordinator/runtime/readiness.py
ci_coordinator/runtime/reconciliation_service.py
deploy/observability/ci-coordinator.rules.yml
```

## 11. Non-Claims

- Process-local metric state is not durable product state.
- Local rule validation does not prove a production Prometheus scrape,
  Alertmanager route, notification delivery, retention policy, or dashboard.
- Request correlation is not distributed tracing and does not establish trust.
- SLO formulas do not authorize dynamic omission or prove provider correctness.
- Metrics do not replace the authenticated workbench, audit replay, or database
  evidence.

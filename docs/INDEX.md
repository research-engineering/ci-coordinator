# Documentation Index

Status: documentation navigation router

This index provides progressive navigation. Product order and capability state
remain owned by the [roadmap](../ROADMAP.md); architecture and specification
routing remain owned by the [architecture index](architecture/INDEX.md).

## Start Here

- [Understand the product and its limits](../README.md)
- [Evaluate locally](how-to/evaluate-locally.md)
- [Adopt the coordinator in a repository](target-repository-migration.md)
- [Find HTTP operations](reference/http-surface.md)
- [Find architecture and contract owners](architecture/INDEX.md)

The [single task register](../ROADMAP.md#8-next-work) owns remaining work,
stable task IDs, state, prerequisites and closure. Start there to choose work;
the catalog below is reference navigation, not another backlog. Dated
assessments and implementation history are not prerequisites for evaluation.

## Architecture

- [Visual architecture overview](architecture/ARCHITECTURE.md)

### Foundations

- [System premises and platform facts](architecture/00-system-axioms.md)
- [Meta-specification](architecture/01-meta-specification.md)
- [Context map](architecture/02-context-map.md)
- [Dataflow and state machines](architecture/03-dataflow-and-state-machines.md)

### Modules

- [Agent risk advice](architecture/modules/agent-risk-advice.md)
- [API and HTTP](architecture/modules/api-http.md)
- [Application use cases](architecture/modules/app-use-cases.md)
- [Audit replay](architecture/modules/audit-replay.md)
- [Control-plane identity and repository attestation](architecture/modules/control-plane-identity-and-repository-attestation.md)
- [Capacity qualification](architecture/modules/capacity-qualification.md)
- [CI economics](architecture/modules/ci-economics.md)
- [Configuration control](architecture/modules/config-control.md)
- [Configuration epoch lifecycle](architecture/modules/config-epoch-lifecycle.md)
- [Database access provisioning](architecture/modules/database-access-provisioning.md)
- [Database migration protocol](architecture/modules/database-migration-protocol.md)
- [Database principal attestation](architecture/modules/database-principal-attestation.md)
- [Execution identity](architecture/modules/execution-identity.md)
- [Execution orchestration](architecture/modules/execution-orchestration.md)
- [GitHub ingestion](architecture/modules/github-ingestion.md)
- [GitHub integration](architecture/modules/github-integration.md)
- [Governance baseline](architecture/modules/governance-baseline.md)
- [Governance comparison](architecture/modules/governance-comparison.md)
- [Governance observation](architecture/modules/governance-observation.md)
- [Identity admission](architecture/modules/identity-admission.md)
- [JWKS provider](architecture/modules/jwks-provider.md)
- [Kernel](architecture/modules/kernel.md)
- [Observability](architecture/modules/observability.md)
- [Operator controls](architecture/modules/operator-controls.md)
- [Persistence](architecture/modules/persistence.md)
- [Plan issuance](architecture/modules/plan-issuance.md)
- [Planning core](architecture/modules/planning-core.md)
- [Proposal review registration](architecture/modules/proposal-review-registration.md)
- [Provider inventory](architecture/modules/provider-inventory.md)
- [Reconciliation](architecture/modules/reconciliation.md)
- [Repository context](architecture/modules/repo-context.md)
- [Runner capacity](architecture/modules/runner-capacity.md)
- [Runtime composition](architecture/modules/runtime-composition.md)
- [Runtime settings](architecture/modules/runtime-settings.md)
- [Shadow mode](architecture/modules/shadow-mode.md)
- [Target authority relation](architecture/modules/target-authority-relation.md)
- [Target authority evidence](architecture/modules/target-authority-evidence.md)
- [Verification core](architecture/modules/verification-core.md)
- [Workbench read models](architecture/modules/workbench-read-models.md)
- [Workflow discovery](architecture/modules/workflow-discovery.md)

### Cross-Cutting Contracts

- [Architecture decision quality](architecture/cross-cutting/architecture-decision-quality.md)
- [Authority transition safety](architecture/cross-cutting/authority-transition-safety.md)
- [Database compatibility](architecture/cross-cutting/database-compatibility.md)
- [FastAPI Production assurance](architecture/cross-cutting/fastapi-production-assurance.md)
- [Documentation authority graph](architecture/cross-cutting/documentation-authority.md)
- [GitHub Actions semantics](architecture/cross-cutting/github-actions-semantics.md)
- [Module ownership and decomposition](architecture/cross-cutting/module-ownership-and-decomposition.md)
- [Organization control plane](architecture/cross-cutting/organization-control-plane.md)
- [Production admission](architecture/cross-cutting/production-admission.md)
- [Proof command execution](architecture/cross-cutting/proof-command-execution.md)
- [Proofkit adoption](architecture/cross-cutting/proofkit-adoption.md)
- [CI trigger policy](features/ci-trigger-policy.md)
- [Periodic advisory checks](how-to/periodic-advisory-checks.md)
- [Release artifact publication](architecture/cross-cutting/release-artifact-publication.md)
- [Security and OIDC](architecture/cross-cutting/security-and-oidc.md)
- [Testing and Proofkit](architecture/cross-cutting/testing-and-proofkit.md)
- [Schema-driven API testing](features/schema-driven-api-testing.md)
- [API testing implementation plan](features/schema-driven-api-testing-plan.md)
- [API campaign cancellation and oracle hardening](features/api-contract-oracle-hardening.md)

## Product And Adoption

### Product Features

The [analytics exploration design](features/analytics-exploration.md) and
[delivery plan](features/analytics-exploration-plan.md) cover readable historical
graphs, metric selection and source inspection using existing archive data.

These documents are designs and execution/acceptance references. A design
explains the intended relation; a retained plan supplies local sequencing,
protected behavior and falsifiers for a task in ROADMAP. Its steps are not a
second queue, independent priority or current completion claim. Preserve useful
contracts when removing redundant task prose; a filename ending in `plan.md`
does not by itself make the document obsolete.

Some retained designs keep a statement that the product has since replaced.
Use the current owner for that part and the design for everything else:

| Retained design                                                                                                                                                                                                                                          | Replaced part                                                                                                  | Current owner                                                                                                                                                                                                                                                                 |
|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [History retention](features/actions-history-retention.md), its [plan](features/actions-history-retention-implementation-plan.md), [storage](features/actions-history-storage.md) and [policy resolution](features/actions-history-policy-resolution.md) | Status and text that call the archive, its writers or its public controls undelivered                          | [History administration](features/actions-history-administration.md)                                                                                                                                                                                                          |
| [Archive read and retention](features/archive-read-retention-product.md)                                                                                                                                                                                 | The retention event is not registered, so an apply request fails closed                                        | [CI economics module](architecture/modules/ci-economics.md)                                                                                                                                                                                                                   |
| [History population](features/actions-history-population.md) and its [recovery hardening](features/actions-history-recovery-hardening.md)                                                                                                                | The maintenance service drains each lane for at most 16 items and 45 seconds                                   | [History worker progress](features/history-worker-progress.md)                                                                                                                                                                                                                |
| [Proof workbench UI](features/proof-workbench-ui.md), [workflow discovery UI](features/workflow-discovery-ui.md) and [repository adoption UX](features/repository-adoption-ux.md)                                                                        | The browser sends one mutation and has no activation or rollback control; the server holds a GitHub user token | [Operator UI requirements](specs/ci-coordinator-operator-ui/overview.md), [navigation](features/operator-navigation.md), [configuration workspace](features/configuration-operator-workspace.md) and [identity cutover](features/control-plane-identity-authority-cutover.md) |
| [Consumer contract laboratory](features/consumer-contract-laboratory.md), its [plan](features/consumer-contract-laboratory-implementation-plan.md) and the [thin consumer plan](features/thin-target-consumer-control-implementation-plan.md)            | Exact Node.js 24.18.1 or 24.20.0                                                                               | [Supported runtime decision](decisions/lts-dependency-consolidation.md)                                                                                                                                                                                                       |

- [CI assurance convergence](features/ci-assurance-convergence.md)
- [CI assurance convergence plan](features/ci-assurance-convergence-plan.md)
- [Operator capability completion plan](features/ci-operator-capability-completion-plan.md)
- [Runtime admission cost](features/runtime-admission-cost.md)
- [Runtime base qualification and security repairs](features/runtime-base-qualification.md)
- [Build input admission](features/build-input-admission.md)
- [ARM CI runner migration](features/arm-ci-runner-migration.md)
- [Assurance audit hardening and finding dispositions](features/assurance-audit-hardening.md)
- [Assurance audit hardening implementation plan](features/assurance-audit-hardening-plan.md)
- [Current-source audit validation and repair recipe](features/current-source-audit-validation.md)
- [Runtime admission cost plan](features/runtime-admission-cost-plan.md)
- [Concurrent archive reads](features/concurrent-archive-reads.md)
- [Concurrent archive reads plan](features/concurrent-archive-reads-plan.md)
- [History worker progress](features/history-worker-progress.md)
- [History worker progress plan](features/history-worker-progress-plan.md)
- [Recorded history gap recovery](features/history-gap-recovery.md)
- [Recorded history gap recovery plan](features/history-gap-recovery-plan.md)
- [Partial history capture](features/partial-history-capture.md)
- [Partial history capture plan](features/partial-history-capture-plan.md)
- [Database observation snapshots](features/database-observation-snapshots.md)
- [Database observation snapshot plan](features/database-observation-snapshots-plan.md)
- [Total collection-state admission](features/total-collection-state-admission.md)
- [Collection-state admission acceptance](features/total-collection-state-admission-plan.md)
- [Coverage cost attribution](features/coverage-cost-attribution.md)
- [Coverage measurement acceptance](features/coverage-cost-attribution-implementation-plan.md)
- [Immutable evidence fixture lifetime](features/immutable-evidence-fixture-lifetime.md)
- [Evidence fixture acceptance](features/immutable-evidence-fixture-lifetime-implementation-plan.md)

- [Automatic App inventory](features/automatic-app-inventory.md)
- [Bounded browser session recovery](features/browser-session-recovery.md)
- [Browser session recovery implementation plan](features/browser-session-recovery-implementation-plan.md)
- [Workspace session continuity](features/workspace-session-continuity.md)
- [Workspace session continuity plan](features/workspace-session-continuity-plan.md)
- [HTTP import startup](features/http-import-startup.md)
- [HTTP import startup implementation plan](features/http-import-startup-implementation-plan.md)
- [Administrator repository access](features/administrator-repository-access.md)
- [Administrator repository access plan](features/administrator-repository-access-implementation-plan.md)
- [GitHub runner observation](features/github-runner-observation.md)
- [GitHub repository pagination identity](features/github-pagination-identity.md)
- [GitHub repository pagination identity plan](features/github-pagination-identity-plan.md)
- [History time authority](features/history-time-authority.md)
- [History time authority plan](features/history-time-authority-plan.md)
- [Containing run time for measurement sources](features/run-source-time.md)
- [Run source time implementation](features/run-source-time-plan.md)
- [Historical job projection](features/history-job-projection.md)
- [Historical job projection implementation](features/history-job-projection-plan.md)
- [Blocking browser proof admission](features/browser-proof-admission.md)
- [Browser proof admission implementation](features/browser-proof-admission-plan.md)
- [Documentation diagram validation](features/diagram-validation.md)
- [Documentation diagram validation plan](features/diagram-validation-plan.md)
- [History stage telemetry](features/history-stage-telemetry.md)
- [History stage telemetry implementation](features/history-stage-telemetry-plan.md)
- [Request outcome observation](features/request-outcome-observation.md)
- [Request outcome observation acceptance](features/request-outcome-observation-implementation-plan.md)
- [GitHub runner observation plan](features/github-runner-observation-implementation-plan.md)
- [Automatic App inventory implementation plan](features/automatic-app-inventory-implementation-plan.md)
- [Proof-preserving CI efficiency](features/proof-preserving-ci-efficiency.md)
- [CI efficiency implementation plan](features/proof-preserving-ci-efficiency-implementation-plan.md)
- [Evidence-led operational closure plan](features/evidence-led-operational-closure-implementation-plan.md)
- [Causal proof oracles](features/causal-proof-oracles.md)
- [Causal proof oracle implementation plan](features/causal-proof-oracles-implementation-plan.md)
- [Response-owned cache freshness](features/refresh-result-freshness.md)
- [Response freshness implementation plan](features/refresh-result-freshness-implementation-plan.md)
- [Keycloak refresh failure budget](features/keycloak-refresh-failure-budget.md)
- [Keycloak refresh failure budget plan](features/keycloak-refresh-failure-budget-implementation-plan.md)
- [Durable admission linearization](features/durable-admission-linearization.md)
- [Recoverable service boundaries](features/recoverable-service-boundaries.md)
- [Recoverable service boundaries plan](features/recoverable-service-boundaries-implementation-plan.md)
- [Covered persistence single pass](features/covered-persistence-single-pass.md)
- [Covered persistence single pass plan](features/covered-persistence-single-pass-implementation-plan.md)
- [Operator visual system](features/operator-visual-system.md)
- [Operator visual system implementation plan](features/operator-visual-system-implementation-plan.md)
- [Operator recovery and feedback](features/operator-recovery-and-feedback.md)
- [Operator recovery and feedback plan](features/operator-recovery-and-feedback-implementation-plan.md)
- [Isolated Node executable admission](features/isolated-node-executable-admission.md)
- [Isolated Node executable admission plan](features/isolated-node-executable-admission-implementation-plan.md)
- [Bounded runtime recovery](features/bounded-runtime-recovery.md)
- [Bounded runtime recovery plan](features/bounded-runtime-recovery-implementation-plan.md)
- [Webhook recovery boundaries](features/webhook-recovery-boundaries.md)
- [Webhook recovery delivery plan](features/webhook-recovery-boundaries-implementation-plan.md)
- [API-first configuration lifecycle](features/api-first-configuration-lifecycle.md)
- [API-first configuration lifecycle implementation plan](features/api-first-configuration-lifecycle-implementation-plan.md)
- [Dynamic CI enforcement](features/dynamic-ci-enforcement.md)
- [Execution and contract integrity hardening](features/execution-and-contract-integrity-hardening.md)
- [Execution and contract integrity hardening implementation plan](features/execution-and-contract-integrity-hardening-implementation-plan.md)
- [Developer state schema evolution](features/developer-state-schema-evolution.md)
- [Developer state schema evolution implementation plan](features/developer-state-schema-evolution-implementation-plan.md)
- [Control-plane identity authority cutover (current successor)](features/control-plane-identity-authority-cutover.md)
- [Control-plane identity authority cutover implementation plan](features/control-plane-identity-authority-cutover-implementation-plan.md)
- [Governance, drift, and release evidence](features/governance-drift-release-evidence.md)
- [Governance baseline implementation plan](features/governance-baseline-implementation-plan.md)
- [Governance comparison implementation plan](features/governance-comparison-implementation-plan.md)
- [Governance observation implementation plan](features/governance-observation-implementation-plan.md)
- [Bounded policy admission implementation plan](features/bounded-policy-admission-implementation-plan.md)
- [Consumer contract laboratory](features/consumer-contract-laboratory.md)
- [Consumer contract laboratory implementation plan](features/consumer-contract-laboratory-implementation-plan.md)
- [CI economics and regression telemetry](features/ci-economics-and-regression-telemetry.md)
- [Source-aware measured comparisons](features/ci-economics-measured-comparisons.md)
- [Measured comparisons implementation plan](features/ci-economics-measured-comparisons-implementation-plan.md)
- [Persistent economics budget policies](features/economics-budget-policies.md)
- [Persistent budget implementation plan](features/economics-budget-policies-implementation-plan.md)
- [Continuous repository observation](features/repository-observation.md)
- [Actions history retention](features/actions-history-retention.md)
- [Actions history retention implementation plan](features/actions-history-retention-implementation-plan.md)
- [Actions history population](features/actions-history-population.md)
- [Actions history population implementation plan](features/actions-history-population-implementation-plan.md)
- [Actions history storage](features/actions-history-storage.md)
- [Actions history policy resolution](features/actions-history-policy-resolution.md)
- [History review convergence](features/history-review-convergence.md)
- [History review convergence implementation plan](features/history-review-convergence-plan.md)
- [History detail boundary closure](features/history-detail-boundary-closure.md)
- [History detail boundary closure plan](features/history-detail-boundary-closure-plan.md)
- [Inspect retained history details](how-to/inspect-history-details.md)
- [Archive read and retention](features/archive-read-retention-product.md)
- [Archive read and retention plan](features/archive-read-retention-product-plan.md)
- [Archive analytics](features/archive-analytics-product.md)
- [Archive analytics plan](features/archive-analytics-product-plan.md)
- [History operational alerts](features/history-operational-alerts.md)
- [History operational alerts plan](features/history-operational-alerts-plan.md)
- [Cleanup fixture preparation](features/cleanup-fixture-preparation.md)
- [Cleanup fixture preparation plan](features/cleanup-fixture-preparation-plan.md)
- [Own-CI input coverage](features/own-ci-input-coverage.md)
- [Own-CI input coverage plan](features/own-ci-input-coverage-plan.md)
- [Developer watch phase admission](features/developer-watch-phase-admission.md)
- [Developer watch phase admission plan](features/developer-watch-phase-admission-plan.md)
- [Developer witness failure boundaries](features/developer-witness-diagnostics.md)
- [Developer witness diagnostics plan](features/developer-witness-diagnostics-plan.md)
- [Readiness wave budget](features/readiness-wave-budget.md)
- [Analytics purpose configuration](features/analytics-purpose-configuration.md)
- [Analytics purpose configuration plan](features/analytics-purpose-configuration-plan.md)
- [Archive operator workspace](features/archive-operator-workspace.md)
- [Archive operator workspace plan](features/archive-operator-workspace-plan.md)
- [Administrator activity product](features/administrator-activity-product.md)
- [Administrator activity product plan](features/administrator-activity-product-plan.md)
- [Administrator activity workspace](features/administrator-activity-workspace.md)
- [Administrator activity workspace plan](features/administrator-activity-workspace-plan.md)
- [Configuration operator workspace](features/configuration-operator-workspace.md)
- [Configuration operator workspace plan](features/configuration-operator-workspace-plan.md)
- [Observation implementation plan](features/repository-observation-implementation-plan.md)
- [Observe repository Actions runs](how-to/observe-repository-runs.md)
- [CI economics and regression telemetry implementation plan](features/ci-economics-and-regression-telemetry-implementation-plan.md)
- [CI economics collection proof closure](features/ci-economics-collection-proof-closure.md)
- [CI economics collection proof closure implementation plan](features/ci-economics-collection-proof-closure-implementation-plan.md)
- [Exact runner capacity evidence](features/exact-runner-capacity-evidence.md)
- [Exact runner capacity evidence implementation plan](features/exact-runner-capacity-evidence-implementation-plan.md)
- [Compact proof route authority](features/compact-proof-route-authority.md)
- [Compact proof route authority implementation plan](features/compact-proof-route-authority-implementation-plan.md)
- [Developer experience convergence](features/developer-experience-convergence.md)
- [Confirmed synthetic page closure](features/synthetic-page-closure.md)
- [Synthetic page closure plan](features/synthetic-page-closure-plan.md)
- [Developer experience convergence implementation plan](features/developer-experience-convergence-implementation-plan.md)
- [GitHub Actions JWKS admission implementation plan](features/github-actions-jwks-admission-implementation-plan.md)
- [HTTP model contracts](features/http-model-contracts.md)
- [HTTP model contracts implementation plan](features/http-model-contracts-implementation-plan.md)
- [Qodana confirmed contract remediation](features/qodana-confirmed-contract-remediation.md)
- [Qodana confirmed contract remediation implementation plan](features/qodana-confirmed-contract-remediation-implementation-plan.md)
- [Module ownership candidate ledger implementation plan](features/module-ownership-candidate-ledger-implementation-plan.md)
- [Organization control plane implementation plan](features/organization-control-plane-implementation-plan.md)
- [Perimeter runtime safety implementation plan](features/perimeter-runtime-safety-implementation-plan.md)
- [Explicit outbound proxy implementation plan](features/explicit-outbound-proxy-implementation-plan.md)
- [Proof workbench UI](features/proof-workbench-ui.md)
- [Release artifact publication implementation plan](features/release-artifact-publication-implementation-plan.md)
- [Repository adoption UX](features/repository-adoption-ux.md)
- [Revision-bound adapter admission](features/revision-bound-adapter-admission.md)
- [Revision-bound adapter admission implementation plan](features/revision-bound-adapter-admission-implementation-plan.md)
- [Exact workflow invocation admission (current successor)](features/exact-workflow-invocation-admission.md)
- [Exact workflow invocation admission implementation plan](features/exact-workflow-invocation-admission-implementation-plan.md)
- [Runtime and HTTP contract hardening (historical predecessor)](features/runtime-http-contract-hardening.md)
- [Runtime and HTTP contract hardening implementation plan (historical predecessor)](features/runtime-http-contract-hardening-implementation-plan.md)
- [Runtime reliability and architecture hardening (current successor)](features/runtime-reliability-and-architecture-hardening.md)
- [Runtime reliability and architecture hardening implementation plan (current successor)](features/runtime-reliability-and-architecture-hardening-implementation-plan.md)
- [Production quality closure (dated decisions)](features/production-quality-closure.md);
  its request-body reservation was replaced by the
  [HTTP API contract](architecture/modules/api-http.md)
- [Production quality closure implementation plan (dated)](features/production-quality-closure-implementation-plan.md)
- [Selective planning safety](features/selective-planning-safety.md)
- [Selective planning safety implementation plan](features/selective-planning-safety-implementation-plan.md)
- [Target authority relation implementation plan](features/target-authority-relation-implementation-plan.md)
- [Generation-fenced production authority](features/generation-fenced-production-authority.md)
- [Generation-fenced production authority implementation plan](features/generation-fenced-production-authority-implementation-plan.md)
- [Deployment entrypoint admission](features/deployment-entrypoint-admission.md)
- [Deployment entrypoint admission implementation plan](features/deployment-entrypoint-admission-implementation-plan.md)
- [Thin target consumer control](features/thin-target-consumer-control.md)
- [Thin target consumer control implementation plan](features/thin-target-consumer-control-implementation-plan.md)
- [Signed plan envelope admission](features/signed-plan-envelope-admission.md)
- [Signed plan envelope admission implementation plan](features/signed-plan-envelope-admission-implementation-plan.md)
- [Target-local plan requester](features/target-local-plan-requester.md)
- [Target-local plan requester implementation plan](features/target-local-plan-requester-implementation-plan.md)
- [Pre-CI context preparation](features/pre-ci-context-preparation.md)
- [Pre-CI context preparation implementation plan](features/pre-ci-context-preparation-implementation-plan.md)
- [Unactivated target authority evidence implementation plan](features/unactivated-target-authority-evidence-implementation-plan.md)
- [Secrets and incident prevention](features/secrets-incident-prevention.md)
- [Universal workflow adoption](features/universal-workflow-adoption.md)
- [Universal workflow adoption implementation plan](features/universal-workflow-adoption-implementation-plan.md)
- [Workflow discovery UI](features/workflow-discovery-ui.md)

Closed designs and plans preserve their original argument and execution epoch.
Some retained baselines and bare PR numbers belong to pre-export history,
not this public repository's Git/PR namespace, and are not publicly reproducible
from this checkout. They are historical context, not current qualification.
Do not substitute a new commit or PR number for an unavailable old receipt;
use the roadmap's explicit current public evidence and the current owners below.
For current target-job dependencies use
[GitHub Actions semantics](architecture/cross-cutting/github-actions-semantics.md),
including the separate requester before the plan job. For the current target
pipeline use the [architecture overview](architecture/ARCHITECTURE.md); for
direct versus proxied clients use [runtime composition](architecture/modules/runtime-composition.md).
These current routes take precedence when interpreting older universal-workflow,
thin-target and explicit-proxy design diagrams or formulas.

### Adoption Evidence

- [Snapshot-review validation and repair intake, 2026-09-13](adoption/snapshot-review-validation-2026-09-13.md)
- [Control-plane audit closure](features/control-plane-audit-closure.md)
- [Production readiness evidence contract](adoption/production-readiness-review.md)
- [Temporal and test-oracle audit, 2026-09-06](adoption/temporal-and-oracle-audit-2026-09-06.md)
- [Independent audit adjudication, 2026-09-05](adoption/independent-sota-adjudication-2026-09-05.md)
- [Qodana High findings, 2026-09-20](adoption/qodana-high-adjudication-2026-09-20.md)
- [Three-repository assessment](adoption/three-repository-assessment.md)
- [Bootstrap workflow contract](bootstrap-workflow-contract.md)
- [Target-repository migration](target-repository-migration.md)

### Architecture Decisions

- [Review decision reuse and register](decisions/review-decision-reuse.md)
- [Backend architecture style](decisions/backend-architecture-style.md)
- [Local development environment](decisions/local-development-environment.md)
- [PostgreSQL platform baseline](decisions/postgresql-platform-baseline.md)
- [Platform reusable workflow library](decisions/platform-reusable-workflow-library.md)
- [Provider inventory authorization](decisions/provider-inventory-authorization.md)
- [Python proof tooling](decisions/python-proof-tooling.md)
- [Current Proofkit version admission](specs/ci-coordinator-proofkit-adoption/overview.md#proofkit-01418-revalidation)
- [Previous Proofkit 0.14.12 admission](decisions/proofkit-0-14-12-consumer-admission.md)
- [Comprehensive CI matrix](decisions/comprehensive-ci-matrix.md)
- [Self-CI pilot and cost qualification](features/self-ci-pilot-cost-qualification.md)
- [Self-CI pilot implementation plan](features/self-ci-pilot-cost-qualification-plan.md)
- [Supported runtime lines and dependency consolidation](decisions/lts-dependency-consolidation.md)
- [CI input, property and advisory coverage](decisions/ci-coverage-and-advisory-closure.md)
- [Previous Proofkit 0.14 admission](decisions/proofkit-0-14-consumer-admission.md)
- [TypeScript frontend toolchain](decisions/typescript-toolchain.md)
- [Typed Promise analysis](decisions/typed-promise-analysis.md)

The runtime-version clauses in the local-development and Python-tooling
decisions are preserved historical inputs. The current singleton CPython
3.13.18 authority is owned by the
[runtime machine profile](specs/ci-coordinator-runtime/python-runtime-profile.v1.json)
and the [supported runtime decision](decisions/lts-dependency-consolidation.md).

## Operations

- [Discover installed organizations](how-to/discover-installed-organizations.md)
- [Recover webhook deliveries](how-to/recover-webhook-deliveries.md)
- [Measure and compare a CI command](how-to/measure-and-compare-ci.md)
- [Deploy the container](how-to/deploy-container.md)
- [Configure GitHub App and Keycloak identity](how-to/configure-provider-identity.md)
- [Apply emergency validation controls](how-to/emergency-controls.md)
- [Discover repository workflows](how-to/discover-repository-workflows.md)
- [Evaluate locally](how-to/evaluate-locally.md)
- [Developer workflows and adoption](how-to/development-workflows.md)
- [Editor dictionaries, table formatting and inspection exceptions](how-to/editor-documentation-quality.md)
- [Configure JetBrains inspections](how-to/jetbrains-inspections.md)
- [Adoption and assurance completion](features/recovered-work-admission.md)
- [Test API contracts](how-to/test-api-contracts.md)
- [Automatic mutation discovery](features/automatic-mutation-testing.md)
- [Update the toolchain](how-to/toolchain-updates.md)
- [Coordinate this repository](how-to/coordinate-this-repository.md)
- [Repository utility checks](../tooling/quality/README.md)
- [Manage repository policy](how-to/manage-repository-policy.md)
- [Operate production observability](how-to/operate-production-observability.md)
- [Qualify production capacity](how-to/qualify-production-capacity.md)
- [Replay audit evidence](how-to/replay-audit-evidence.md)
- [Review a workflow proposal](how-to/review-workflow-proposal.md)
- [Run a shadow pilot](how-to/run-shadow-pilot.md)
- [Stage and activate production authority](how-to/stage-and-activate-production-authority.md)
- [Service-level objectives](reference/service-level-objectives.md)

## Reference

- [HTTP methods and operation guides](reference/http-surface.md)
- [Service-level objectives](reference/service-level-objectives.md)

## Requirement Packages

- [Control-plane requirements](specs/ci-coordinator-control-plane/overview.md)
- [Core requirements](specs/ci-coordinator-core/overview.md)
- [Developer-environment requirements](specs/ci-coordinator-developer-environment/overview.md)
- [Operator UI requirements](specs/ci-coordinator-operator-ui/overview.md)
- [Proofkit-adoption requirements](specs/ci-coordinator-proofkit-adoption/overview.md)
- [Release requirements](specs/ci-coordinator-release/overview.md)
- [Runtime requirements](specs/ci-coordinator-runtime/overview.md)

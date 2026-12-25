# Operator Controls Module Specification

Status: module specification

Date: 2026-07-17

## 1. Owned Invariant

`operator_controls` admits only authenticated, repository-scoped, audited state
transitions. `force_full_ci` and `disable_omission` preserve or increase
validation. `enable_omission` is the one command that can reduce it: it releases
one exact earlier disable, after which a plan may omit checks again if every
other admission condition holds.

```text
ControlAdmissible(c) iff
  ActorAuthorized(c.actor, c.kind, c.scope)
  and CommandShapeValid(c)
  and TransitionAdmitted(c)
  and StateAndAuditCommitAtomically(c)

TransitionAdmitted(c) iff
  c.kind = force_full_ci
  or (c.kind = disable_omission and no operator disable is in force in c.scope)
  or (c.kind = enable_omission
      and c names an operator disable that is in force in c.scope
      and no retained omission control of c.scope has a later application time)
```

No control can select tests, broaden credentials, publish provider success, or
create production authority. A release only removes the named restriction. It does
not by itself make an omission admissible.

## 2. Command Algebra

```text
force_full_ci(scope, subject, operation, actor, reason, expiry)
disable_omission(scope, operation, actor, reason)
enable_omission(scope, disabled_override_id, operation, actor, reason)
```

The commands form a closed discriminated union:

| Kind               | Scope                                        | Lifetime                           | Transition                                                |
|--------------------|----------------------------------------------|------------------------------------|-----------------------------------------------------------|
| `force_full_ci`    | one reconciliation subject in one repository | explicit aware expiry              | independent validation-increasing override                |
| `disable_omission` | complete repository                          | latched; expiry is forbidden       | admitted only when no operator disable is already latched |
| `enable_omission`  | complete repository                          | release event; expiry is forbidden | must name the exact id of a disable that is in force      |

The latch is deliberate:

```text
DisableApplied(scope) and not ExactEnableApplied(scope, disableId)
  => OmissionDisabled(scope)
```

Process restart, elapsed time, a new production receipt, or an unrelated enable
command cannot weaken the control. This is safer than expiry for a
repository-wide incident because time passage is not evidence that the incident was
resolved.

A production cutover installs a `disable_omission` of its own as its latch. The
latch and the disable of an operator are independent records. A disable that an
operator sends before or during a cutover is retained next to the latch, and
activation releases only the latch. Omission stays disabled until every retained
disable has its own exact release:

```text
exists d: DisableApplied(scope, d) and not ExactEnableApplied(scope, d)
  => OmissionDisabled(scope)
```

An operator command cannot release the latch of a running cutover. It can release
an operator disable at any time; the latch then still keeps FullCI.

Command shape admission also covers durability: the operation and subject
identifiers contain no NUL, the expiry is representable in UTC while keeping
its original offset, and the canonical command fits the bounded state record.
A violation is `invalid_override`, never `unavailable`.

An operation identity is unique only inside exact
`(installation_id, repository_id)` scope. Independent repositories may reuse
the same caller-generated identity without aliasing.

## 3. Atomic Persistence And Replay

The HTTP route authenticates first and derives `actor`; no caller-owned actor
field exists. The application owner authorizes the exact action and scope. The
persistence owner then locks the repository scope and operation identity before
reading or changing state.

A successful transition writes the immutable override and its pair-owned audit
event in one PostgreSQL transaction. The generic audit repository cannot append
`operator_override_applied` independently. An unauthorized or expired command
is reported only after its rejection event is durably recorded; unavailable
audit persistence yields `unavailable`, not an unaudited decision. A rejection
does not reserve the operation identity: the audit key covers the outcome and the
exact command, so a corrected command that is rejected again gets its own event
and reason, while a repeated identical rejection adds no event.

```text
ExactOperationReplay => duplicate with original override and applied_at
DivergentOperationReplay => conflict and no write
UnknownCommitRetry => exact replay rules above
```

Server clock time is not part of caller operation identity. Therefore retrying
the same command later cannot create another event or change `applied_at`.

## 4. Planning And Issuance Projection

Planning resolves the current subject force and repository latch before
candidate reduction. Selected issuance repeats the decisive control check in
its repository-locked database transaction:

```text
ActiveForceFullCI(subject, now) or LatchedDisableOmission(scope)
  => SelectedIssuanceRejected
```

This second check is necessary. An application-only read could race a control
commit between planning and selected-envelope insertion.

A retained, unexpired force for the exact subject whose `applied_at` is later
than the reader instant makes override knowledge unavailable, not absent or
active. The latest unexpired force by application time and identity is sufficient
to detect that uncertainty. Unavailable knowledge preserves
the existing FullCI policy and rejects selected persistence under the same scope
lock. This does not change `applies_at`, durable timestamps, audit bytes or replay;
force commands expose an expiry, not a scheduled start time.

Repository omission controls are ordered by durable audit sequence, without first
excluding future application times. Decode the latest retained row and validate an
enable's exact disable predecessor before projecting current state. That release
covers only the disable that it names: any other disable without a later exact
release is still in force.
If that latest disable or enable is later than the reader instant, knowledge is
unavailable; it is neither absence nor permission to reuse an older projection.
At equal application times the audit sequence remains decisive. Scope locks,
original timestamps, exact replay and audit bytes are unchanged. A local clock
behind a committed control must not restore selected execution authority.

The application time of a command comes from the replica that received it, and
the command can wait for the scope lock, so it can be earlier than the time of a
control that is already retained. This never rejects a `disable_omission`: the
disable only adds validation, and the ledger places it after the earlier control.
An `enable_omission` conflicts while its time is earlier than any retained
omission control of the repository. Otherwise a reader behind that control could
see omission enabled.

## 5. Policy Rollback Boundary

Config rollback is not an override command. It is owned by `config_epochs` and
is admitted only when the retained target epoch was active in the same repository
before and has equal or greater validation coverage:

```text
RollbackAllowed(active, target) iff
  TargetEpochRetainedAndReadmitted(target)
  and PreviouslyActive(scope, target)
  and CoverageRelation(target, active) in {equal, greater}
  and ActorAuthorized
  and ExpectedRevisionMatches
```

`less`, `incomparable`, stale revision, wrong scope, a target that was registered
but never active in this repository, and unavailable proof all reject without
pointer mutation. [Config epoch lifecycle](config-epoch-lifecycle.md) owns the
definition of `PreviouslyActive` and the coverage relation.

## 6. Failure Algebra

```text
UnauthorizedCommand -> audited forbidden
ExpiredForceFullCI   -> audited invalid override
InvalidLatchRelease -> conflict
ExactReplay         -> duplicate
DivergentReplay     -> conflict
PersistenceFailure  -> unavailable; no partial state/audit pair
```

## 7. Implementation Mapping

| Path                                          | Responsibility                                                                 |
|-----------------------------------------------|--------------------------------------------------------------------------------|
| `operator_controls/override.py`               | immutable command, override, and audit identities                              |
| `operator_controls/permissions.py`            | authorization port                                                             |
| `operator_controls/resolution.py`             | current-control projection                                                     |
| `operator_controls/use_cases.py`              | authorization and outcome orchestration                                        |
| `config_epochs/rollback.py`                   | rollback command, comparison port, and fail-closed lifecycle admission         |
| `planning_core/rollback_coverage.py`          | conservative validation-coverage relation provider                             |
| `persistence/operator_override_repository.py` | repository and operation locks, transition CAS, atomic state/audit persistence |
| `api/http/routers/operator_controls.py`       | authenticated discriminated HTTP contract                                      |
| `app/config_management.py`                    | separately governed config rollback orchestration                              |

## 8. Required Falsifiers

- a caller supplies its own actor or acts outside its admitted scope;
- a force-FullCI command without an aware future expiry is applied;
- a repository disable has an expiry or silently expires;
- enable omission does not name the exact active disable id;
- a cutover refuses, adopts or releases the disable of an operator;
- receipt renewal or restart releases a disable latch;
- equal operation ids alias across repositories;
- exact replay changes `applied_at` or appends another audit event;
- divergent replay mutates state;
- cancellation or conflict commits only one member of the state/audit pair;
- selected insertion races and bypasses a newly committed control; or
- rollback activates a coverage-reducing, incomparable or never active epoch.

## 9. Non-Claims

Operator controls do not authenticate production evidence, rotate secrets,
configure GitHub required checks, choose a rollback artifact, or prove that an
incident is resolved. `enable_omission` records an authorized release of one
exact latch; it is not production admission by itself.

# CI Trigger Policy

Status: active event-policy successor

Date: 2026-09-19

Owner: repository CI and `ci-coordinator.release`

## Scope and precedence

This document supersedes only the automatic post-merge scheduling and release
Full Check event requirement in [release artifact publication](../architecture/cross-cutting/release-artifact-publication.md)
and [automatic mutation discovery](automatic-mutation-testing.md).
Existing design and implementation-plan payloads remain historical descriptions
of their original scheduling. Publication, identity, attestation and all other
release predicates remain unchanged. The machine release requirement is
[`REQ-CI-RELEASE-001`](../specs/ci-coordinator-release/requirements.v1.json).

## Decision

| Workflow                     | Automatic events                                | Explicit event      |
|------------------------------|-------------------------------------------------|---------------------|
| Full Check                   | `pull_request`, `merge_group: checks_requested` | `workflow_dispatch` |
| Automatic mutation discovery | `pull_request`                                  | `workflow_dispatch` |
| Runtime Image Qualification  | `pull_request`, `push: master`                  | `workflow_dispatch` |
| Scheduled Advisory Check     | `schedule: 23 3 * * *`                          | `workflow_dispatch` |
| Coordinated Checks           | `push: ci-qualification/**`                     | `workflow_dispatch` |
| Release Artifact             | None                                            | `workflow_dispatch` |
| Runtime Base Comparison      | None                                            | `workflow_dispatch` |
| API Contract Campaign        | None                                            | `workflow_dispatch` |

The remaining workflow files are reusable and start only when another workflow
calls them.

Runtime Image Qualification has no path filter. The image contains the backend,
the browser bundle, the migrations and their locked dependencies, so almost
every change can alter it. Full Check only builds the image for a smoke test.
The run after a merge tests the commit that `master` names, and it also requires
[renewal lead time](runtime-base-qualification.md#security-repairs-and-admission)
in the repair policy, which a pull request does not. The
[periodic check](../how-to/periodic-advisory-checks.md) and the
[qualification branches](../how-to/coordinate-this-repository.md#execute-qualification)
have their own guides.

A merge to `master` does not repeat Full Check or mutation discovery.
Full Check retains the complete required job graph, including curated mutation
witnesses and diagram rendering. Discovery retains both engine profiles on PRs.
The strict required `Pull Request Gate` remains the merge prerequisite; branch
protection is not relaxed. Direct pushes must not bypass that prerequisite.

## Release admission

The release query and its independent response validator both require
`G.event = workflow_dispatch`, replacing the old `push` predicate. They retain
exact workflow identity, immutable repository identity, `master`, source SHA,
completed success, distinct run ids, and the run attempt. A PR result,
merge-group result or historical push result cannot substitute for this gate.

Use the existing workflow controls when a release candidate needs qualification:

```sh
gh workflow run python-persistence.yml --ref master -f proof_scope=full
```

Wait for that exact run to succeed, then dispatch `Release Artifact` from
`master`. If `master` moved between the two dispatches, the release rejects the
old result: qualify the new source before retrying. Several successful
dispatches for one source are admitted: the
[release](../architecture/cross-cutting/release-artifact-publication.md) uses
the run with the greatest id.

To retry a failed Full Check, dispatch it again or choose **Re-run all jobs**.
**Re-run failed jobs** cannot repair the native test shards or their aggregate
coverage: the frozen test plan belongs to the attempt that created it, and a job
of a later attempt rejects it.

Dispatching Full Check grants no publication authority. A separate release
dispatch remains necessary, and this change performs no deployment. The
`proof_scope` input controls Proofkit routing evidence; it does not omit native
jobs. An input-dependent reduction of that job graph must first revise release
admission so a partial run cannot authorize publication.

## Rationale and revision conditions

Previously every merge eagerly paid the complete verification cost, even when
no release was requested. The release workflow consumed the resulting exact
commit proof. Scheduling that proof explicitly preserves the release predicate
while avoiding the unconditional duplicate. This deliberately retains a full
qualification when a release is requested; it does not claim PR evidence reuse.

Deleting only the `push` triggers would strand release admission because no
future run could satisfy its old event filter. Reusing a PR result by tree
identity would require additional provider, merge-subject and workflow trust
rules. That is a separate optimization with a larger proof obligation, not a
prerequisite for removing automatic post-merge runs. Revisit if releases also
need to avoid exact-source requalification or if branch protection changes.

## Acceptance

Existing workflow tests require the exact event sets. Release falsifiers admit
a successful dispatch and reject wrong events, wrong source or repository,
non-success, missing results and repeated run ids. The shell witness executes the
tracked preflight and verifies the actual provider query arguments. A
documentation test compares the event table with every workflow file. Workflow
inventory digests are recomputed from all tracked workflow files.

Local validation is static. Behavioral falsifiers and complete regression run
through the repository GitHub workflows; a green PR run does not prove an
actual release or that the new scheduling is active before merge.

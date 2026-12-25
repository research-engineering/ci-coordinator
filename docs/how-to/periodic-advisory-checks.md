# Periodic Advisory Checks

Owner: repository CI and `ci-coordinator.release`.
Responsible person: the repository maintainer, who
[responds to every failed or missing observation](#respond-to-a-failed-or-missing-observation).

`Scheduled Advisory Check` queries current advisory services every day at
03:23 UTC and supports manual dispatch from `master`. It runs independently of
Full Check and creates no dependency pull requests, issues, releases or deployments.
The existing release requirement `REQ-CI-RELEASE-001` and dependency/tooling
requirement `REQ-CI-PROOFKIT-012` retain their authority. This workflow adds an
observation schedule and bounded receipts; it does not change their thresholds.

## Subjects and existing owners

| Subject        | Native owner                                                         | Coverage                                                                                               |
|----------------|----------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------|
| Python         | `scripts/dependency_audit.py`, `uv audit --frozen`                   | Both backend and quality locks, every profile-supported Python runtime on Linux, all dependency groups |
| npm            | `scripts/dependency_audit.py`, `pnpm audit --audit-level high`       | Complete workspace lock, including development dependencies                                            |
| Go             | `scripts/ci_utility_checks.py`, `govulncheck`                        | Every declared module and its admitted effective Go sources, tests included, Linux amd64               |
| Released image | `scripts/release_vulnerability_admission.py` and its existing policy | Latest successful Release Artifact publication, exact OCI index and its unique Linux amd64 child       |

Package commands come from their existing owners. Native nonzero exits,
transport failures, process lifecycle failures and missing inputs fail the
observation. Python lock observations continue independently after a finding;
the Python, npm, Go and image jobs do not cancel one another. Go retains the
native text result because its JSON and SARIF formats return success even when
vulnerabilities are found. No ignore, fix-only, automatic repair or severity
waiver is introduced.

Package receipt admission independently reconstructs the ordered native argv
and repository-relative working-directory plan from these owners and compares
every input hash with the checkout. A version command or an incomplete audit
cannot stand in for the complete plan. The pnpm reader validates both documents
of the pinned native lock stream: optional bootstrap metadata followed by the
nonempty project graph. Invalid intake still retains a failed receipt.

## Immutable release discovery

The first bounded page of `Release Artifact` runs on `master` is required to be
nonempty, complete for its 100-run page and newest first. The newest created
successful run is selected; ambiguous timestamps fail. A newer first attempt
that did not succeed has published no release and is passed over. A newer run that
was rerun without success fails discovery with
`release-discovery-newer-rerun-unsuccessful`: GitHub shows only its last
attempt, so an earlier attempt may have published the latest image. A new
successful release resolves this. The `run-<id>-<attempt>` tag of the selected
run is only a discovery address. All later operations use
the resolved immutable digest. Missing tags, attestations, history or platform
evidence fail the image job; they never remove it from required coverage.

GitHub and OCI attestation verification both require the exact repository,
source SHA, `master`, release workflow and hosted runner. The verified
certificate's invocation URI and immutable repository identifier bind the
digest to the selected release run and attempt, separately for the provenance,
the SBOM and the repair evidence. This uses certificate fields
derived from GitHub's OIDC identity, rather than trusting a mutable tag or the
workflow-controlled predicate alone. The canonical packaged build identity is
copied from an unstarted container and must be production eligible with the
same source SHA. The image is never executed by the scan.

The same job fails when fewer than four days remain in the window of the
[runtime repair policy](../features/runtime-base-qualification.md#renew-the-policy),
because every released image depends on a current one.

The existing Grype gate then binds the exact index, platform child, scanner
release checksum and fresh database. This observes one latest published image;
it does not enumerate deployment targets or prove that every historical image
still running somewhere was checked. Additional deployed subjects require an
explicit owned inventory. Release discovery does not depend on expiring build
artifacts and does not reapply today's Full Check event policy to old releases.
The coverage reader separately reads the bounded native Grype admission receipt,
checks its checksum, accepted owner policy and exact image/platform/index
correlation. This is readback consistency for a trusted successful producer,
not a second cryptographic verification or a replacement scanner policy.

## Freshness and notification boundary

Receipts contain source and lock hashes, native command/result hashes, bounded
advisory identifiers and UTC observation time. Raw provider responses, process
logs, environment and tokens are not uploaded. Receipts are retained for seven
days. The coverage job requires all four same-source successful receipts and
rejects future observations or observations older than 36 hours. Reusing a
receipt later requires this same freshness predicate; a past green status is
not a permanent clean bill of health.
It also requires both prerequisite jobs to finish successfully, including
artifact upload and action cleanup; retained files alone cannot override a
failed prerequisite job. Rerunning only the failed jobs keeps the receipts of the
other jobs in their earlier attempt, so the reader downloads every attempt of the
run separately and admits the newest receipt of each scope. An older success never
replaces a newer receipt of the same scope.

Python disables its advisory cache and queries OSV; npm queries its registry;
Go queries `vuln.go.dev` in a fresh job. These online services do not expose one
common authoritative feed-build timestamp in the consumed native output.
Their receipt records observation time and response hashes, and explicitly
leaves the global timestamp unavailable. Go additionally retains the database
timestamp emitted by its version command when available; that preliminary
metadata does not prove the exact snapshot consumed by a later scan.
Grype separately enforces its
existing maximum database age of 24 hours and retains its database timestamp
and checksum. The database is rebuilt every day even when one source could not
be refreshed, so the gate also requires Ubuntu data at most three days old and
retains its age. A new advisory can invalidate an earlier observation even when
the source and locks have not changed.

Use GitHub Actions email/web notifications with failed-workflow notifications
enabled. GitHub associates scheduled-run notifications with the user who last
changed the cron expression or, after a disabled workflow was enabled again,
with the user who enabled it. This repository does not claim to configure a
person's subscription or to have delivered a notification. It creates no issue
and sends no custom message.

GitHub may delay or drop scheduled jobs, disable inactive public-repository
schedules or be unavailable. A run can start many hours after 03:23 UTC, and a
public repository without activity for 60 days loses its schedule. With no run
there is no new receipt or native failure notification; coverage becomes unknown
after 36 hours. This workflow is not an independent availability monitor. Before
relying on old evidence, check the latest receipt and dispatch a fresh
observation if necessary.

## Respond To A Failed Or Missing Observation

A red scope is unfinished maintenance work, not a known state to wait out. While
it stays red, a further finding in the same scope does not change the result, so
nobody notices it.

The maintainer keeps these limits:

- Look at the state of the workflow at least once a week and before each
  release. A disabled schedule sends no notification, so this look is the only
  signal that it stopped.
- Start on a red scope within one working day.
- Within seven days either merge the update or record a decision in
  `docs/decisions/` that names the advisory, the reason and the next review
  date. A recorded decision explains the red result; it does not make it green.

### Check that observation continues

```sh
gh api repos/research-engineering/ci-coordinator/actions/workflows/scheduled-advisories.yml --jq .state
gh run list --repo research-engineering/ci-coordinator --all --branch master \
  --workflow scheduled-advisories.yml --status success --limit 1 \
  --json createdAt,headSha,url
```

The state must be `active`, and the newest successful run must be at most 36
hours old. Otherwise observation has stopped or a scope is red. With
administrator access, also confirm that dependency alerts are still enabled:
`gh api --include repos/research-engineering/ci-coordinator/vulnerability-alerts`
returns status 204 when they are and 404 when they are not.

### Repair a red scope

The job log names only the scope and its state. The advisory identifiers are in
the `advisoryIds` of the receipt, in the artifact `advisory-<scope>-<run>-<attempt>`
that is kept for seven days. The image artifact also lists the rejected matches.
When the release discovery or the vulnerability gate refuses the image, the
`reason` of the receipt is its fixed code, for example `high-or-critical` for a
match or `repair-expired` for a repair window that has ended.

| Failed job                                   | Repair                                                                                                                                                                                                                                           |
|----------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `Advisory feeds (python)`, `(npm)` or `(go)` | Move the affected locks to a fixed version with the [atomic update procedure](toolchain-updates.md#prepare-one-coherent-update) and merge through the normal gate.                                                                               |
| `Latest released image advisory feed`        | A rerun of a release that did not succeed needs a new release. A new match, or a repair window that ends soon, needs new image inputs or [a renewed policy](../features/runtime-base-qualification.md#renew-the-policy), and then a new release. |
| `Advisory coverage and freshness`            | It reports the other jobs. Repair those first.                                                                                                                                                                                                   |

For a provider or runner failure without a finding, dispatch a new run.

The image job scans the latest successful release and requires its signed repair
evidence to name the policy that is now on `master`. A merge alone therefore
cannot repair it, and every policy change turns it red until the next release.
Repair in this order, so that one release is enough:

1. Merge the package updates and the renewed policy.
2. Run `Full Check` on that `master` commit, then dispatch
   [`Release Artifact`](../architecture/cross-cutting/release-artifact-publication.md).
3. Dispatch a new observation, as shown below, and require all jobs to pass.

The repair window is at most 14 days and the image job fails in its last four.
While the policy is required, plan a renewal and a release at most ten days
after its `validFrom`, even when nothing else has changed.

### Resume a disabled schedule

```sh
gh workflow enable scheduled-advisories.yml --repo research-engineering/ci-coordinator
gh workflow run scheduled-advisories.yml --repo research-engineering/ci-coordinator --ref master
```

The maintainer runs the first command personally, because GitHub then sends the
notifications of scheduled runs to that account. Dispatch a new run instead of
rerunning an old one: a rerun repeats the old commit with its old locks.
Observation has resumed only when a run on current `master` is successful.

## Maintenance and qualification

Keep scanner/runtime/action pins aligned with their existing owners. The
new certificate JSON consumer pins GitHub CLI 2.101.0 and its Linux release
checksum instead of inheriting the runner's CLI version. The
workflow's fixture checks cover wrong runs, attempts, repositories, source
digests, retagged images, missing evidence, lifecycle failures and freshness.
GitHub native checks qualify the actual package commands. A fixture pass does
not prove an actual image scan or active scheduling before this workflow is
merged onto the default branch. No full daily behavioral test suite is needed
to ask the advisory services whether the existing subjects acquired findings.

Revise the design if GitHub exposes a simpler authenticated immutable release
subject, if a feed timestamp becomes available, or if the user requires an
independent missed-run alert or an inventory of deployed historical images.

Primary contracts: [uv audit](https://docs.astral.sh/uv/reference/cli/#uv-audit),
[pnpm audit](https://pnpm.io/cli/audit),
[govulncheck](https://pkg.go.dev/golang.org/x/vuln/cmd/govulncheck),
[GitHub attestation verification](https://cli.github.com/manual/gh_attestation_verify),
[Sigstore certificate extensions](https://github.com/sigstore/sigstore-go/blob/v1.3.0/pkg/fulcio/certificate/extensions.go),
[flat certificate serialization](https://github.com/sigstore/sigstore-go/blob/v1.3.0/pkg/fulcio/certificate/summarize.go),
[pnpm lock document stream](https://github.com/pnpm/pnpm/blob/v12.10.1/pnpm/crates/lockfile/src/yaml_documents.rs),
[scheduled workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule),
[disabled workflows](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows),
[dependency alert state](https://docs.github.com/en/rest/repos/repos#check-if-vulnerability-alerts-are-enabled-for-a-repository),
and [Actions notifications](https://docs.github.com/en/actions/concepts/workflows-and-actions/notifications-for-workflow-runs).

# ARM CI Runner Migration

Status: current runner migration contract

Date: 2026-09-30

Task ownership: [CI-001 and CI-006](../../ROADMAP.md#b1-own-ci-pilot-and-measured-efficiency).

## Outcome And Scope

Run Linux jobs, including reusable and generated workflows, on the standard
`ubuntu-26.04-arm` GitHub-hosted image. The public repository receives four
vCPUs and 16 GB of memory under the
[standard runner profile](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
The requested migration does not provision a paid larger runner.

The `developer-host-lifecycle` job remains on `macos-15`: its observation is
Apple Silicon developer behavior, including operating-system process and lock
semantics. Linux ARM cannot provide that evidence. This explicit exception
preserves the accepted macOS support contract and is not a skipped Linux job.

## Protected Observations

- Preserve native test identities, independent oracles, aggregate operands,
  coverage and mutation floors, permissions and secret boundaries. Time bounds
  of native commands stay; [emulated commands](#emulated-command-bounds) have
  bounds derived from their emulated duration.
- Download the already pinned utility versions for ARM and verify their exact
  release checksums. Source/history scanning still consumes all admitted inputs.
- Admit the observed hosted runner through actionlint's exact additional-label
  configuration, without a wildcard or a runner-rule suppression. The upstream
  configuration key is named `self-hosted-runner`; it does not provision or
  reclassify this GitHub-hosted runner. Unknown labels remain errors.
- Keep the admitted secret policy unchanged. Public identifiers recognized by
  upstream policy require no local exception; real-secret controls retain both
  the runtime route and foreign paths in the scanner's complete input scope.
- Admit only complete control-plane tuples for the original Ubuntu x64 and new
  Ubuntu ARM profiles. Mixing runner coordinates between invocation, plan and
  gate remains inadmissible. Existing consumer workflows retain their profile.
- Go utility hosts may be Linux amd64 or arm64 at the pinned version; the
  existing `GOARCH=amd64` analyzed target remains explicit and unchanged.
- Regenerate coordinated workflows and proof projections from their owners.
  Changing a runner changes its execution profile, not just its visual label.
- The independent native watchdog requires the observed GNU provider, not an
  ambient `timeout` name. Admit its version before starting the native shard;
  preserve interruption, escalation and the existing absolute budgets.
- Keep the published runtime output `linux/amd64`. ARM host migration does not
  authorize a release platform, repair policy or verifier compatibility change.

## Cross-Architecture Image Jobs

Use the pinned Docker QEMU setup action with a digest-bound binfmt image and
only the required amd64 emulator before building or executing the existing
amd64 candidate. Use native ARM utility builds, including the independently
admitted Grype archive URL and checksum, throughout the host toolchain.
The scanned image and repair policy remain amd64; scanner architecture does
not select or redefine the image's platform. Provenance admits the two exact
Linux builder platforms separately from the protected amd64 output.
The attestation job selects the amd64 child explicitly without executing it
or installing privileged emulation in its signing environment.

Docker's immutable selector may identify a manifest, while scanner `imageID`
identifies original configuration bytes. Observe the canonical config digest
through the same selected amd64 image's bounded Docker-save archive, without
extracting it or reserializing its config. Bind the referenced config hash,
platform and filesystem to inspect; a manifest selector also requires its
original OCI blob hash and exact config reference. Preserve the physical Docker
selector separately. Registry operations retain the exact index-addressed
subject with explicit amd64 selection: a downloaded child blob need not have a
resolvable Docker image record. Repair evidence keeps its existing config-digest meaning;
local scan admission also binds the exact caller input and platform. This
works across the two store representations without accepting arbitrary digest
aliases or assuming a synthetic local scan manifest equals the registry one.

The image remains subject to the same repair, scanner, TLS, migration, runtime,
shutdown, layer-reuse and release identity checks. Cross-build and execution
may be slower. A successful ARM-hosted test cannot establish native amd64
production performance; record the actual environment with every comparison.

## Emulated Command Bounds

An amd64 process under QEMU needs about five times its native time on the ARM
runner. Bounds chosen for native amd64 therefore expired without a defect in
the image. A bound must stay at least three times the slowest known emulated
duration of its command:

| Command | Slowest known | Bound |
| --- | --- | --- |
| `runtime-verify` | 18 s | 60 s |
| `migration-upgrade` | 23 s | 120 s |
| `migration-current` | 20 s | 90 s |
| `shutdown-wait` | 3 s | 15 s |
| `stdlib-witness` | 10 s | 40 s |
| `benchmark-sample` | 31 s | 120 s |

These first values are not per-command CI records, because earlier runs kept
only step totals. The `migration-current` value is the former bound that
expired. The benchmark value is the slowest comparison step divided by its ten
samples. The `stdlib-witness` value is an upper limit: a step that ran it twice,
besides other work, took less than 20 s. The others were timed with the same
pinned emulator on a developer host and scaled to the 98-113 s step total.

The first run that recorded every command, 51691706256 of 25 December 2026, took
9 s, 11 s, 8 s, 1 s and 1 s for the first five rows, and at most 20 s for a
benchmark sample. One run does not show the slowest case, so the rows keep their
higher values.

Each qualification run now records the commands of this table, passed or failed,
in `command-durations.jsonl`, except the benchmark samples. The durations of the
samples and of the baseline, warm and layer-reuse builds are kept only when
their step passes, in `performance.json`, `build-timing.json` and
`layer-reuse.json`. The image build and the repair evidence collector also run
the standard-library witness; they keep the margin but record no duration. When a
run records a longer duration, update its row and then the bound.

Uncached emulated image builds took 487-1192 s. The container smoke and the
baseline comparison allow 1500 s for one build; the smoke report states the
elapsed time and the limit. The enclosing `container.smoke` command allows
1800 s, its job 45 minutes, and the qualification job 75 minutes, because two
runs were cancelled at the former 30 minutes before their scan finished. The
smoke ends its work after 1680 s, so that it can still remove its container
and image; it also removes them when it receives SIGINT or SIGTERM, and when
Docker created the container but could not start it.

## Acceptance And Revision Conditions

Scanner execution and severity admission are separate predicates. The pinned
Grype CLI collects all unsuppressed matches with an explicit empty scanner
threshold and must exit zero. The release-owned validator still rejects every
High/Critical occurrence without current exact repair evidence, and every
unknown severity. Qualification, publication and scheduled scanning share this
version 3 contract. This avoids treating an ambiguous nonzero scanner outcome
as usable evidence; it does not change the security threshold, matching engine,
database freshness or repair policy. Older version 2 receipts remain historical
and do not qualify a new version 3 execution.

1. Compare a fresh exact-master x64 Full Check with the ARM candidate, retaining
   source, event, attempt, job/step durations, outcomes and declared skips.
2. Independently compare native inventories: every prior node remains present,
   and additions require real assertions. Existing gate failures remain failures.
3. Qualify all Linux jobs on ARM, the retained macOS job, and exact amd64 image
   execution in GitHub within native budgets and the emulated bounds above.
   Local checks remain static.
4. Review changes using the current repository reviewer policy; repair material
   counterexamples and rerun evidence invalidated by a source change.
5. Publish the exact chosen source only after its required source/image checks;
   installation and production admission remain separate task outcomes.

Compare total elapsed time, queue/setup overhead and individual job/step costs
under identified cache conditions. These observations describe the measured
runs; a single comparison does not prove a universal causal speedup.
If an action, wheel, tool, image or time bound is incompatible, resolve the
specific prerequisite or explicitly revise the runner decision with its
measured consequence. Never omit a required observation to report success.

A native ARM runtime artifact is a separate revision requiring deployment
architecture, component-repair and scanner evidence. It is not necessary merely
to use an ARM CI host. Revisit this choice when a real ARM deployment is chosen
or cross-build costs materially outweigh the measured benefit.

The connected SSH log witness admits only the legacy Docker CLI command and
the current CLI's quoted `--host=unix://` form for its exact selected socket.
Both select the same fixed executable and argv; incoming command text is never
executed. Wrong sockets, omitted paths and additional commands remain rejected.
This does not claim complete compatibility with every future CLI serializer.

# Runtime Base Qualification

> Public-export boundary: historical source, PR, run, provider and rollout
> observations retained below are design context only, not acceptance evidence
> for `research-engineering/ci-coordinator`. Former private receipts are revoked.
> Synthetic pilot archetypes are proposed examples, not renamed executions.
> Requalify applicable requirements and open tasks against the new exact source.

Status: current design and bounded implementation plan.
Owner: runtime packaging and release admission.
Date: 2026-09-21.

## Outcome And Protected Behavior

Build the smallest justified runtime closure without sacrificing supported
behavior, security evidence or measured performance. Size is a result, not a
60 MB acceptance threshold. This change does not alter planning, authorization,
persistence, CI omission or the supported Python 3.13.18 application contract.

The selected construction is a scratch filesystem with Ubuntu 26.04 system
libraries and the optimized official CPython 3.13.18 interpreter. It is not a
full Ubuntu installation and not an unchanged vendor image. The Dockerfile
owns immutable base digests; the signed Ubuntu snapshot owns package resolution.

## Why This Construction

| Alternative | Evidence and disposition |
| --- | --- |
| Existing Debian runtime | Simple and maintained, but the checked updates retained independent glibc, ncurses and zlib High matches. Retain as the same-source performance comparator, not as an admitted release. |
| Alpine 3.24.2 / musl | Complete application: 131,911,160 bytes unpacked, 41,044,666-byte gzip Docker archive. Native measurements found substantial inherited CPU regressions, not just repair overhead. |
| Alpine with mimalloc | Improved CPU cost, but remained slower on measured paths and raised peak RSS about 50%. Adds an allocator lifecycle without satisfying the measured tradeoff. |
| Docker Hardened Images | Requires registry credentials; does not meet the requested anonymous acquisition path. |
| Google Distroless | Public acquisition works, but the screened candidate retained independent High findings and did not preserve the exact supported interpreter without additional construction. |
| Private optimized CPython build | More compiler, performance and security maintenance than reusing the official PGO/LTO interpreter. Not justified by current evidence. |
| Minimal Ubuntu/glibc | Slightly larger than Alpine, but preserves optimized interpreter performance and removes the observed independent High system-package blockers. Selected subject to exact-image qualification. |

Do not infer universal superiority, zero CVEs, production capacity or smaller
size from the distribution name. Revisit if a maintained vendor image satisfies
the same support, runtime, performance and admission predicates at lower cost.

## Construction And Layers

1. Bootstrap HTTPS using the certificate bundle from the pinned Python image.
   Resolve runtime and builder packages from snapshot
   `20261224T000000Z`; require signed APT metadata, explicit CAInfo, finite
   retries/timeouts and fatal index-update errors. Never disable TLS or signatures.
   Upgrade the base image's own packages to the same snapshot first: its libc,
   libstdc++ and libzstd also enter the runtime closure.
2. Copy the official optimized interpreter, not Debian system libraries. System
   libraries, including zlib, are unchanged Ubuntu packages.
3. Use the snapshot's existing `lddtree` to copy ELF dependencies, including
   libgcc, then verify every ELF through the actual glibc loader in a chroot.
   Retain CA certificates, timezone data, C.UTF-8 locale and fixed NSS policy.
4. Verify copied system-library bytes against their package-owned originals.
   Retain package/version and license inventory. The UI build lists the packages
   in its bundle with their license texts; the image keeps that list and the font
   license next to `NOTICE`. Remove package managers, shells, compiler, Node,
   pip, development dependencies and build caches.
5. Keep three content layers: runtime, frozen third-party Python dependencies,
   application/UI/build identity. Application-only changes must preserve both
   lower-layer digests; measure the rebuild rather than assuming cache benefit.
6. Compile the standard library and the application to checked-hash bytecode in
   the build. The official interpreter image has no standard-library bytecode and
   a read-only container cannot cache it, so every start and every health check
   compiled its imports again. The files add about 18 MB unpacked and 7 MB
   compressed. Qualification rejects an imported module without bytecode.
7. Keep UID/GID 10001, read-only root compatibility, runtime assets and Alembic
   migrations. Existing smoke remains required; a successful image build is
   not runtime qualification.

## Trust Store

The root certificates in the image are those of the Ubuntu `ca-certificates`
package in the snapshot; the outbound clients use no other store. An old
snapshot therefore keeps trusting an authority after Ubuntu has removed it.
`emSign ECC Root CA - G3` was removed on 2026-10-20 (USN-8944-1), because the
private keys of intermediates below it are public.

- The snapshot must not predate the removal; a contract test holds the floor.
- Assembly fails when the package still contains that root.
- Qualification compares the public keys of all installed roots, in the bundle
  and in both certificate directories, with the four roots that anchor these
  intermediates.
- CPython 3.13.18 independently rejects the eight intermediate keys in `ssl`.

This protects new images only. Replace a deployed image that still contains the
removed root. Until then mount a current bundle at
`/etc/ssl/certs/ca-certificates.crt`.

## Security Repairs And Admission

One Python repair (CVE-2025-15367 in `poplib`) is disclosed in
[the upstream input manifest](../../docker/runtime/security/stdlib-backports.json)
and [the installed repair manifest builder](../../docker/runtime/security/manifest.py).
The 3.13 line has no release with this repair. Original component versions
remain visible to scanners. The repair requires original-module and patch
hashes, zero-fuzz application, exact resulting module hashes and checked-hash
bytecode.

The other seven repairs were removed, because maintained releases contain them.
CPython 3.13.18 has the former `tarfile`, `stringprep`, `urllib.request` and
`zipfile` repairs. Ubuntu `zlib1g` 1:1.3.dfsg+really1.3.1-1ubuntu3.2 has the
zlib repair: built from source, it passes a stale-input witness equivalent to
the former one, and the same source without the Ubuntu patch fails it.

Causal witnesses must establish the expected defect before the repair, the
intended behavior after it, and the same behavior through the final image.
The former Python witnesses stay as vendor checks that must hold in every phase.
Positive controls protect valid tar paths, Unicode preparation, file URI
handling, POP3 bounds and whole ZIP content. ZIP legacy decompressor witnesses
also distinguish input-drain and terminal behavior.

The user explicitly authorized exact, expiring repaired-match admission.
The [repair policy](../../docker/runtime/security/repaired-matches.v1.json)
pins construction inputs, installed interpreter/module/bytecode/manifest
bytes and exact scanner occurrences. The existing
[release policy](../specs/ci-coordinator-release/vulnerability-gate-policy.v1.json)
binds that file by its digest and owns the scanner contract.

```text
AdmitRelease(subject, source, time) =>
  ExactRegistryIndexAndPlatformChild
  AND FreshPinnedScannerDatabase
  AND NoCallerSuppressions
  AND NoUnknownSeverity
  AND ExactCurrentRepairEvidence
  AND ForEveryDisallowedMatch(ExactProvedRepair)
```

A repaired occurrence is the conjunction of advisory, severity, package,
version, package type, PURL, locations, evidence roles and runtime layer.
A known CVE at another location is not admitted. A changed severity is not
silently normalized. Raw Grype matches and exit status remain observable.
Every unknown or unproved High/Critical occurrence still rejects admission.

The fixed policy window is at most 14 days. Expiry is exclusive and does not
renew when scanned. Source or installed-byte drift requires a reviewed policy
change and fresh qualification. Remove backports when maintained vendor
releases pass equivalent witnesses; never renew solely to unblock CI.

A current policy stays mandatory even when no finding relies on it, but its
expiry must not surprise a release or hide unrelated evidence:

- `python -m scripts.release_repair_admission --policy <file>` reports the
  remaining window. With `--require-renewal-lead-time` it fails when fewer than
  four days remain. Runtime qualification on `master` and the scheduled advisory
  check run it that way; a pull request does not fail on the calendar.
- The release workflow requires a current policy before it builds or publishes
  an image, and warns inside the last four days.
- The TLS, migration, shutdown and comparison steps of the qualification run
  for every built image, whether or not the repair evidence was admitted.

### Renew The Policy

1. Move the interpreter digest, base digest and snapshot to the current vendor
   releases. Remove a repair whose vendor release passes the witness.
2. Set `sourceInputs` to the SHA-256 of each listed file.
3. Run the qualification for the change. A rejected run still keeps
   `repair-observation.json` (installed hashes and witnesses) and
   `vulnerabilities.json` (all scanner matches) in its artifact.
4. Compare the observed `installedFiles` with the values expected from the
   vendor release, then record them. List an occurrence only when the scanner
   reported it and a repair with a passing witness covers it.
5. Set `validFrom` to the time of this review and `validUntil` to at most 14
   days later. Set `repairPolicySha256` in the release policy to the SHA-256 of
   the new file. The next run must pass with these exact bytes.

The policy of 24 December 2026 was prepared before a native build. Its
interpreter and module hashes come from the official amd64
`python:3.13.18-slim-trixie` layers; the bytecode hash was reproduced with
CPython 3.13.18 by the same command that reproduces the previously qualified
3.13.15 value. The first native qualification, run 51691706256 of 25 December
2026, observed exactly these hashes and accepted the policy unchanged. Its scan
with Grype 0.119.0 reported 87 matches: 84 Medium, 2 Low, 1 Negligible and none
of High or Critical severity.

## Trust And Effect Boundaries

```mermaid
flowchart LR
    S[Exact source and pinned inputs] --> B[Build job without OIDC]
    B --> I[Immutable registry subject]
    I --> W[Read-only isolated repair witnesses]
    S --> W
    W --> G[Pure admission gate and bounded receipt]
    I --> G
    G --> A[Separate no-checkout OIDC signer]
    A --> H[GitHub and OCI attestations]
    H --> Q[Scheduled read-only requalification]
    D[Fresh vulnerability database] --> Q
```

The host collector pulls the exact registry index, binds config/platform/source,
copies only named regular files through a bounded tar reader, and executes
network-none, read-only, UID10001, resource-limited witnesses. It cleans only its
UUID-labelled containers, including unknown create-result paths. Source hash
expectations alone are not observations of installed bytes.

The signer never checks out or executes the image. It checks the admitted
repair artifact hash, then signs a dedicated runtime-repairs/v1 predicate with
the same subject as provenance and SBOM using the already pinned actions/attest.

Scheduled requalification never executes the released image. It verifies the
exact repository, source, signer workflow, hosted certificate, release run and
attempt in both stores, requires one identical canonical repair payload, and
reapplies the current unexpired policy with a fresh Grype database.
Local qualification evidence is explicitly `sourceKind: local` and cannot
pass registry release admission. A signature does not repair missing witnesses.

The scheduled aggregate retains raw process outcomes. Every command must exit 0,
and exactly one scan command must bind its subject, options and stdout hash to
the accepted vulnerability receipt. The scan sets no severity threshold, so
findings do not change its exit code: admission reads all matches and rejects
an unrepaired High or Critical one. A repaired match never excuses a nonzero exit.

## Writer Readiness And Implementation Order

| Owner | Intended delta | Protected observations | Independent falsifier |
| --- | --- | --- | --- |
| Runtime assembly | Minimal glibc closure and stable layers | Interpreter, dependency lock, ABI, UI, migrations, UID | Native read-only/TLS/rollback/shutdown and loader checks |
| Repair inputs | One disclosed upstream repair | Valid behavior and truthful original versions | Before/after/final causal witnesses and byte hashes |
| Release admission | Exact expiring repaired occurrences | Raw matches, severity, database, registry identity | Independently mutated subject, source, bytes, CVE, location, layer, time and witness |
| Signing and schedule | Signed immutable proof reuse | No image execution in signer or schedule | Wrong run/attempt/source/predicate and disagreeing store payloads |
| Tooling projections | Current source discovery and proof routes | Existing mandatory checks | Static generation/readback plus native focused and full checks |

Implementation sequence:

1. Freeze exact construction and component repair inputs.
2. Qualify complete runtime, repair witnesses, size, same-source performance and
   application-only layer reuse on repository-native GitHub runners.
3. Freeze expected installed bytes from that evidence; independently observe
   them again through the release collector.
4. Integrate strict admission, isolated signing and scheduled proof reuse.
5. Execute negative tests and focused native qualification; review the frozen
   complete change with the current repository reviewer policy.
6. Refresh generated ownership/proof bindings; obtain required exact-head CI,
   open the PR, and preserve unresolved release/deployment obligations.
7. Only after merge, Full Check and successful release may a separate authorized
   deployment and own-CI pilot proceed.

## Observed Evidence And Limits

Former private runtime qualification receipts are removed. Requalify runtime
smoke, TLS/hostname rejection, rollback, migrations, SIGTERM, before/after/final
repair witnesses, layer reuse and unchanged scanner admission at the exact
public source. No prior successful subtest qualifies this exported release.

The previous candidate, on CPython 3.13.15, measured 141,565,560 unpacked bytes
and 44,422,268 bytes as a gzip Docker archive. The CPython 3.13.18 candidate of
run 51691706256 measured 51,188,533 bytes as a gzip Docker archive; the growth
includes precompiled modules. That runner's image store reported 51,399,513
bytes as the image size, which is close to the compressed archive and therefore
not comparable with the earlier unpacked value. This is not registry transfer
size. Performance
evidence consists of five alternating same-source samples, not service load,
tail latency, production capacity or a universal no-regression claim.

Full release publication, custom attestation retrieval, deployed behavior,
all possible embedded library occurrences, complete exploit coverage and global
absence of vulnerabilities remain separate obligations. Passing a bounded
counterexample does not imply global perfection.

## Primary References

- [Canonical APT snapshot support](https://snapshot.ubuntu.com/)
- [Official Python image construction](https://github.com/docker-library/python)
- [Ubuntu trust store update USN-8944-1](https://ubuntu.com/security/notices/USN-8944-1)
- [CPython 3.13 changelog](https://docs.python.org/release/3.13.18/whatsnew/changelog.html)
- [zlib upstream repair](https://github.com/madler/zlib/commit/df84af25dc1942490e1d1c899a07619152a46148)
- [GitHub custom attestations](https://github.com/actions/attest)
- [Grype scanner](https://github.com/anchore/grype)

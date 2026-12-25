# PostgreSQL Platform Baseline

Status: accepted decision

Date: 2026-09-02; pin renewed 2026-12-25

Owner: `ci-coordinator.developer-environment`

## 1. Decision

Development, integration tests and image qualification use the official
`postgres:18.7-trixie` multi-architecture image pinned to OCI index digest:

```text
sha256:5bf055c7e002b432aea71501b03b09c53097f68e4456a87529efb48637fae579
```

A deployed server is not selected by this pin. It runs the current PostgreSQL 18
maintenance release, at least 18.7; [Section 6](#6-move-an-existing-deployment)
states how an existing one gets there.

This decision owns only the patch level of the database in
[the local development environment decision](local-development-environment.md).
Its topology, principal split, lifecycle, and security decisions remain
unchanged.

## 2. Rationale

PostgreSQL 18.7, released on 2026-11-12, is the current stable PostgreSQL 18
maintenance release. It fixes published vulnerabilities of 18.6, so remaining on
18.6 accepts known security defects in every database that the repository starts.
The upstream release notes require no dump/restore for an 18.x upgrade. The
service needs no change: its attestations compare the live catalog, whose core
objects a maintenance release keeps.

```text
SameMajor(18.6, 18.7)
and UpstreamDeclaresNoDumpRestore(18.6 -> 18.7)
and PublishedVulnerabilitiesFixed(18.7)
and ExactImageDigestAvailable(18.7)
=> Prefer(18.7)
```

Evidence:

- [PostgreSQL 18.7 release notes](https://www.postgresql.org/docs/release/18.7/)
- [PostgreSQL 18.6 release notes](https://www.postgresql.org/docs/release/18.6/)
- [Official PostgreSQL container image](https://hub.docker.com/_/postgres/)

## 3. Scope

The digest is shared by Compose, Testcontainers, the runtime image
qualification and the target-repository fixture, so these witnesses select the
same immutable multi-architecture image. A new pin changes all of them, the
exact server version that `docker/runtime/verify.py` asserts, REQ-CI-DEV-006 and
this document in one change.

The database compatibility protocol remains major-version based. No Alembic
revision or application schema change is created for a PostgreSQL patch update.

## 4. Alternatives

| Alternative                         | Decision | Reason                                                     |
|-------------------------------------|----------|------------------------------------------------------------|
| Keep 18.6                           | reject   | retains published vulnerabilities that 18.7 fixes          |
| Use mutable `postgres:18`           | reject   | tag movement breaks exact evidence replay                  |
| Pin an architecture-specific digest | reject   | breaks the admitted AMD64/ARM64 host set                   |
| Adopt PostgreSQL 19                 | reject   | a new major version needs its own decision and a migration |

## 5. Verification And Reversal

Admission requires image-index inspection, Compose contract tests, PostgreSQL
integration tests, migration upgrade/downgrade witnesses, and schema/principal
attestation. A regression in 18.7 may be answered by repinning 18.6 for loopback
development and ephemeral test databases only. A deployed server does not go back
to 18.6: that would restore the vulnerabilities.

## 6. Move An Existing Deployment

The data directory of any 18.x server is valid for 18.7. Do not dump and restore:

1. Take a backup, then stop the server cleanly.
2. Replace the server image or package by 18.7 and start it on the same data
   directory. Keep the distribution variant of the image, for example `-trixie`:
   another C library can sort text differently and then requires a reindex.
3. Take a new full backup before you rely on incremental backups. The release
   notes withdraw trust in the existing incremental ones.
4. Reindex the indexes that the release notes name. CI Coordinator creates only
   B-tree indexes, no `bpchar` column and no extension, so of these entries only
   one can concern its schema: if somebody ran `REINDEX CONCURRENTLY` on a table
   or its TOAST index before the update, run a plain `REINDEX TABLE` on that table
   afterwards. A cluster that also holds other databases needs its own check.
5. Check that `/readyz` answers `200`. The service reconnects by itself; it needs
   no migration and no new grants for this step.

A local development database moves in the same way: the next `mise run dev:up`
starts the new image on the retained volume.

## 7. Non-Claims And Revision Trigger

This decision does not prove managed-provider availability, production backup,
restore, extension reindexing, or security-setting cleanup. A production
upgrade requires provider-specific release-note review and retained migration
evidence. A newer stable PostgreSQL 18 maintenance release triggers the same
bounded review; a major-version change requires a new decision.

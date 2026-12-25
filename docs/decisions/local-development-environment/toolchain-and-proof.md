# Local Toolchain And Proof Contract

Status: current decision companion

The [local-development decision](../local-development-environment.md) owns
the environment choice, identity, isolation and secret boundaries. This
companion owns the detailed container/tool-cache and proof-execution
projection; changes follow those lifecycle owners. For an interactive
starting procedure use [Evaluate Locally](../../how-to/evaluate-locally.md).

## 9. Toolchain And Containers

The [decision entrypoint](../local-development-environment.md#9-toolchain-and-containers)
retains the historical runtime-version literals and routes to the current
runtime owner. Package locks own the installed dependency graph.


Container image tags are paired with immutable digests. The Dev Container
installs the exact tool versions and does not maintain a second application
topology. It has no host Docker socket by default because possession of that
socket grants authority over unrelated host containers and files. Connected
stack lifecycle commands therefore run on the trusted host; a future explicit
privileged profile may expose the socket only with separate admission evidence.
The project-built backend and frontend images perform dependency installation
as a build concern. Root authority exists only for the secret-copy transition;
application code executes as an exact unprivileged UID with no capabilities or
privilege escalation. Mutable source-watch targets are owned by those runtime
users. A provider witness performs add, update, and delete transitions for both
targets and verifies the backend restart rather than treating declared YAML as
runtime evidence.

The source tree remains bind-mounted, but mise tool data, `backend/.venv`, the
actual pnpm store, root `node_modules`, and frontend `node_modules` are mounted
from named volumes keyed by the Dev Container identity. The pnpm volume is
mounted at the store path observed for this multi-volume workspace, so cache
bytes never enter the host bind mount. Linux binaries and symlinks
therefore cannot replace the host's platform-specific locked installation,
repository inventory cannot absorb a package cache, and concurrent worktrees
do not share dependency state. These volumes are tool caches, not application
data; orphan discovery and pruning remain part of the separately specified
future cleanup surface.

After provisioning, the Dev Container witness admits exactly one workspace
bind from the admitted host path and the five expected writable named-volume
destinations with one shared identity derived from the exact ownership label by
the pinned CLI algorithm and lexically canonical Docker volume sources. Exact
volume inspection must additionally report the local driver and scope, no
driver options, and the same mountpoint observed on the container. It rejects
any additional mount or host Docker socket source, resolves the pnpm store
canonically inside its verified volume, disconnects every container network,
and only then executes the portable quality projection against the same full
container ID. Cleanup must rediscover exactly that ID before removal.
The interactive Dev Container retains normal network access; physical network
isolation is a property of the CI witness, not a false claim about every local
invocation.

The pinned Dev Container CLI may leave an attached host-side Docker client alive
when the `up` parent exits. Only this exact internal `up` route requests bounded
termination of its complete residual process group; all other commands retain
the generic reject policy. No mutable process metadata is used as authority.
After group quiescence and capture-pipe closure, the witness independently
requires exactly one owned container, verifies its mount and package-store
boundaries, disconnects every network, and executes the portable proof through
a new command. Cleanup therefore cannot create a false success when it damages
a required observable: the subsequent provider postcondition fails.

`SIGTERM` and a closed terminal end the witness through the same
ownership-checked cleanup as an ordinary failure. Every provider command inherits
the witness lock, so a command that outlives an abruptly killed witness still
rejects a second run. The finite-command owner allows a stopped child one second
before `SIGKILL`; when that ends the witness early, its container stays until the
next run replaces it.

The supported host contract is x86-64 or ARM64 Linux, Apple Silicon macOS, plus
those Linux architectures under WSL2 with Docker integration. Native Windows
is outside the contract because the bounded process and private-state locks
require POSIX process groups and file locking. Intel macOS is outside the
locked contract because [`mise.lock`](../../../mise.lock) holds a checksum-bearing
macOS artifact of the pinned pnpm only for ARM64; silently changing the installer
backend on one platform would weaken reproducibility. Docker Compose 2.39.4 is the
minimum admitted plugin version. The declared `sync+restart` action alone needs
2.23, but that release starts watch batches in a goroutine that nothing joins, while
2.39.4 runs them inside the joined watch loop. Only then does the exit of a cancelled
watch client mean that its last batch has ended. The
[developer experience design](../../features/developer-experience-convergence.md#8-complete-edit-and-debug-feedback)
owns the sources and the qualification of this floor. The lifecycle owner checks
the version before it starts a project.

## 10. Developer Commands

The task surface is intentionally small:

| Task                       | Postcondition                                                         |
|----------------------------|-----------------------------------------------------------------------|
| `mise run install`         | exact locked backend and frontend dependencies exist                  |
| `mise run browser:install` | admitted Chromium provider exists for browser witnesses               |
| `mise run dev:up`          | isolated connected stack is healthy or fails explicitly               |
| `mise run dev:status`      | owned services and actual endpoints are reported                      |
| `mise run dev:logs`        | bounded project logs are followed                                     |
| `mise run dev:watch`       | healthy endpoints are printed and admitted source changes are applied |
| `mise run dev:down`        | owned ephemeral resources stop; data survives                         |
| `mise run dev:reset`       | owned stack and persistent data are removed                           |
| `mise run check:portable`  | provisioned witnesses pass without Docker or network access           |
| `mise run check`           | deterministic repository quality gates pass                           |

Direct Python and Compose commands remain documented as a fallback when mise
is unavailable; they call the same lifecycle owner rather than duplicate its
logic.

Installation and proof are separate transitions:

```text
Bootstrap := mise run install
PortableProof := DependenciesAlreadyLockedAndInstalled and mise run check:portable

PortableProof does not perform Bootstrap
```

This makes an offline proof claim falsifiable instead of allowing an implicit
network operation to satisfy its own prerequisite.

Portable proof is a semantic projection, not a literal command-id subset of
the connected plan. It replaces provider-backed full coverage with the exact
`not persistence` Python test command while preserving static, contract,
type, package, import-boundary, frontend, and Proofkit witnesses:

```text
PortableProof = SharedStaticProof and NonPersistenceTests
ConnectedProof = SharedStaticProof and FullCoverage and PersistenceProof

PortableProof requires no Docker or PostgreSQL provider
ConnectedProof retains the repository-wide coverage threshold
```

Classifying full coverage as provider-free is invalid because its collected
test set includes PostgreSQL tests backed by Testcontainers even when a host
happens to have a reachable Docker daemon.


## Instance-Specific Proof

The branch-head connected-stack witness materializes the exact committed source
in an owned detached worktree and derives a separate instance from that root.
It therefore neither reuses nor deletes an interactive stack, even when proof
and development run concurrently from the same primary worktree. Cleanup of this
instance removes both its Compose resources and detached source root.

The three controller-death probes are the exception. Each one kills the controller
of one provider command (watch, debugger or startup) in its own sibling instance.
A dead controller cannot report how its provider finished, so a passed probe does
not authorize a reset. After a successful run the witness therefore keeps all three
stacks with their database volume, detached worktree and generated credentials, and
names each one as `retainedFixture` in its report.

The witness is made for disposable Linux machines, where deleting the machine
removes these stacks. It refuses to run without `CI=true`. It cannot pass on another
platform, because the probes need the Docker bridge address and the process
descriptors of a Linux host. On a machine that you keep,
[remove the three stacks](../../how-to/evaluate-locally.md#remove-the-retained-stacks)
yourself.

The finite-command owner allows one second between `SIGTERM` and `SIGKILL`, and
removal of a running stack can take longer. Before it creates any provider
resource, the witness therefore writes one `instance_recovery` record to standard
error. The record names the Compose project, source root, state root and the exact
removal commands. It stays in the captured output of a killed witness and is
needed only then.

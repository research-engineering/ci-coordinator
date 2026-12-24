"""Barrier/retention falsifiers; mocked paths do not qualify Docker or Compose."""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal

import pytest
from scripts.bounded_git import BoundedGitResult
from scripts.bounded_process import InteractiveResult
from scripts.dev_environment import compose, secrets, watch_batch_witness, watch_session
from scripts.dev_environment.compose import LocalEndpoints, ProviderInvocation
from scripts.dev_environment.identity import InstanceIdentity, derive_instance_identity
from scripts.dev_environment.lifecycle import (
    OperationBlocked,
    instance_operation_lock,
    operation_paths,
)
from scripts.dev_environment.private_files import ensure_private_directory
from scripts.dev_environment.watch_batch_witness import (
    BuildStepBarrier,
    _assert_fenced,
    _binary_digest,
    _controller,
    _held_output,
    _inject_step,
    _live_provider_child,
    _LiveProvider,
    _owned_gateway,
    _provider_epoch,
    _provider_exit,
    _require_clean_stop,
    _require_provider_lease,
    verify_isolated_abandonment,
)
from scripts.dev_environment.watch_client_witness import WatchClientWitnessError
from scripts.dev_environment.watch_session import CancelResult, inspect_watch, owned_watch_session
from scripts.mutation import detached_worktree_lifecycle
from scripts.mutation.detached_worktree_lifecycle import CleanupResult
from scripts.tests.test_dev_environment_lifecycle import StandInDocker

_DOCKERFILE = (
    b"FROM python AS application\nFROM application AS debug\nFROM application AS development\n"
)
_NONCE = "1" * 64


@pytest.fixture
def identity(tmp_path: Path) -> InstanceIdentity:
    root = tmp_path / "normal-ci" / "worktree"
    source = root / "docker/development/backend.Dockerfile"
    source.parent.mkdir(parents=True)
    source.write_bytes(_DOCKERFILE)
    return derive_instance_identity(root, state_home=root.parent / "state")


def test_build_step_is_inserted_only_in_the_selected_target() -> None:
    instruction = b'RUN ["python", "-c", "pass"]\n'
    source = _inject_step(_DOCKERFILE, "debug", instruction)
    assert source == (
        b"FROM python AS application\nFROM application AS debug\n\n"
        + instruction
        + b"FROM application AS development\n"
    )
    assert (
        _inject_step(_DOCKERFILE, "development", instruction) == _DOCKERFILE + b"\n" + instruction
    )


@pytest.mark.parametrize(
    "source",
    [b"FROM python AS application\n", b"# AS development\n", _DOCKERFILE + _DOCKERFILE],
)
def test_unadmitted_build_target_cannot_become_a_barrier(source: bytes) -> None:
    with pytest.raises(WatchClientWitnessError, match="target_unavailable"):
        _inject_step(source, "development", b"RUN false\n")


def test_actual_http_request_is_held_until_explicit_release(identity: InstanceIdentity) -> None:
    barrier = BuildStepBarrier(identity, "127.0.0.1")

    def request(path: str) -> tuple[int, bytes]:
        client = http.client.HTTPConnection("127.0.0.1", barrier.server.server_port, timeout=3)
        try:
            client.request("GET", path)
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        assert request("/foreign-nonce")[0] == 404
        assert not barrier.entered.is_set()
        barrier.arm()
        pending = executor.submit(request, f"/{barrier.token}")
        assert barrier.entered.wait(timeout=3)
        assert not pending.done()
        # Close releases HTTP, but cannot restore source without mutation admission.
        barrier.close()
        assert pending.result(timeout=3) == (200, b"x")
        assert barrier.path.read_bytes() == barrier.modified
        with instance_operation_lock(identity) as lease:
            barrier.restore(lease)
        assert barrier.path.read_bytes() == _DOCKERFILE
    finally:
        barrier.close()
        executor.shutdown(wait=False, cancel_futures=True)


def test_barrier_timeout_is_not_an_inflight_observation(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watch_batch_witness, "_BUILD_SECONDS", 0.01)
    barrier = BuildStepBarrier(identity, "127.0.0.1")
    try:
        with pytest.raises(WatchClientWitnessError, match="barrier_unobserved"):
            barrier.wait()
        assert not barrier.entered.is_set()
    finally:
        barrier.close()


def test_source_restore_requires_the_same_live_lease(identity: InstanceIdentity) -> None:
    barrier = BuildStepBarrier(identity, "127.0.0.1")
    other_root = identity.repo_root.parent / "other"
    other_root.mkdir()
    other = derive_instance_identity(other_root, state_home=identity.state_home)
    try:
        barrier.arm()
        with (
            instance_operation_lock(other) as foreign,
            pytest.raises(WatchClientWitnessError, match="restore_lease_unavailable"),
        ):
            barrier.restore(foreign)
        with instance_operation_lock(identity) as expired:
            pass
        with pytest.raises(OperationBlocked):
            barrier.restore(expired)
        assert barrier.path.read_bytes() == barrier.modified
    finally:
        barrier.close()


def _clean_receipt(process: InteractiveResult) -> tuple[dict[str, object], CancelResult]:
    cancellation = CancelResult("quiescent", "watch_client_stopped", _NONCE)
    return {"process": asdict(process), "outcome": asdict(cancellation)}, cancellation


@pytest.mark.parametrize("status", [0, 130])
def test_clean_receipt_preserves_the_actual_controlled_status(status: int) -> None:
    process = InteractiveResult(status, True, "cancelled", cancellation_signal_sent=True)
    receipt, cancellation = _clean_receipt(process)
    _require_clean_stop(receipt, cancellation, 0)
    assert receipt["process"] == asdict(process)


@pytest.mark.parametrize(
    "changed",
    [
        {"returncode": True},
        {"returncode": 1},
        {"returncode": -15},
        {"started": False},
        {"process_group_quiescent": False},
        {"cancellation_signal_sent": False},
        {"escalated": True},
        {"failure_kind": None},
        {"failure_kind": "timeout"},
    ],
)
def test_each_missing_physical_fact_falsifies_clean_stop(changed: dict[str, object]) -> None:
    process = InteractiveResult(130, True, "cancelled", cancellation_signal_sent=True)
    receipt, cancellation = _clean_receipt(process)
    receipt["process"] = {**asdict(process), **changed}
    with pytest.raises(WatchClientWitnessError, match="process_unproved"):
        _require_clean_stop(receipt, cancellation, 0)


@pytest.mark.parametrize("failure", ["nonce", "blocked", "controller"])
def test_stale_or_unacknowledged_cancellation_cannot_permit_next_mutation(failure: str) -> None:
    process = InteractiveResult(130, True, "cancelled", cancellation_signal_sent=True)
    receipt, cancellation = _clean_receipt(process)
    if failure == "nonce":
        receipt["outcome"] = asdict(replace(cancellation, nonce="2" * 64))
    if failure == "blocked":
        cancellation = CancelResult("blocked", "watch_abandoned", _NONCE)
    with pytest.raises(WatchClientWitnessError, match="cancel_unproved"):
        _require_clean_stop(receipt, cancellation, -9 if failure == "controller" else 0)


def test_fence_probe_fails_when_mutation_admission_is_available(identity: InstanceIdentity) -> None:
    with pytest.raises(WatchClientWitnessError, match="admitted_mutation"):
        _assert_fenced(identity)


def test_debug_oracle_requires_the_physical_mutation_lock(identity: InstanceIdentity) -> None:
    with instance_operation_lock(identity):
        _require_provider_lease(identity)
    with pytest.raises(WatchClientWitnessError, match="released_mutation_lease"):
        _require_provider_lease(identity)


def test_watch_marker_cannot_mask_a_lost_debug_descriptor(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch
) -> None:
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        watch_session, "run_interactive", lambda *_args, **_kwargs: InteractiveResult(1, True)
    )
    with owned_watch_session(identity) as session:
        session.run(("fixture-provider",), cwd=identity.repo_root, env={})
    _assert_fenced(identity)
    with pytest.raises(WatchClientWitnessError, match="released_mutation_lease"):
        _require_provider_lease(identity)


@pytest.mark.parametrize("violation", ["foreign_project", "foreign_root", "driver", "gateway"])
def test_only_the_exact_owned_bridge_can_host_a_native_barrier(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch, violation: str
) -> None:
    network: dict[str, object] = {
        "Labels": {
            "com.docker.compose.project": identity.project_name,
            "io.ci-coordinator.root-digest": identity.root_digest,
        },
        "Driver": "bridge",
        "IPAM": {"Config": [{"Gateway": "172.20.0.1"}]},
    }
    if violation == "foreign_project":
        network["Labels"] = {"com.docker.compose.project": "foreign"}
    elif violation == "foreign_root":
        network["Labels"] = {"com.docker.compose.project": identity.project_name}
    elif violation == "driver":
        network["Driver"] = "overlay"
    else:
        network["IPAM"] = {"Config": [{"Gateway": "8.8.8.8"}]}
    monkeypatch.setattr(watch_batch_witness, "_checked", lambda *_args: json.dumps([network]))
    invocation = ProviderInvocation(("docker",), identity.repo_root, {})
    with pytest.raises(WatchClientWitnessError, match="network_"):
        _owned_gateway(identity, invocation)


@pytest.mark.parametrize("mismatch", [False, True])
def test_epoch_binds_binaries_version_and_source_root(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch, mismatch: bool
) -> None:
    docker = identity.repo_root / "docker-binary"
    plugin = identity.repo_root / "compose-binary"
    docker.write_bytes(b"docker-test-fixture")
    plugin.write_bytes(b"compose-test-fixture")
    invocation = ProviderInvocation(("docker",), identity.repo_root, {"GIT_DIR": "/foreign"})

    def checked(_invocation: ProviderInvocation, args: Sequence[str]) -> str:
        if args[0] == "compose":
            return "2.39.4"
        return json.dumps(
            [
                {
                    "Name": "compose",
                    "Path": str(plugin),
                    "Version": "v2.38.0" if mismatch else "v2.39.4",
                }
            ]
        )

    def git(root: Path, args: Sequence[str], **kwargs: object) -> BoundedGitResult:
        assert root == identity.repo_root
        assert args == ("rev-parse", "HEAD")
        assert kwargs["source_environment"] is invocation.environment
        return BoundedGitResult(0, "a" * 40, "")

    monkeypatch.setattr(watch_batch_witness, "_checked", checked)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(watch_batch_witness, "run_git", git)
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: str(docker))
    if mismatch:
        with pytest.raises(WatchClientWitnessError, match="identity_unavailable"):
            _provider_epoch(invocation)
    else:
        assert _provider_epoch(invocation) == {
            "composeVersion": "2.39.4",
            "composeBinarySha256": hashlib.sha256(plugin.read_bytes()).hexdigest(),
            "dockerBinarySha256": hashlib.sha256(docker.read_bytes()).hexdigest(),
            "sourceSha": "a" * 40,
        }


def test_startup_controller_leaves_its_lock_with_the_live_provider(
    identity: InstanceIdentity, tmp_path: Path
) -> None:
    docker = StandInDocker(tmp_path / "tools", identity)
    docker.plan(hold=["compose up"])
    ensure_private_directory(identity.state_home)
    project = compose.ComposeProject(
        identity,
        {"CI_COORDINATOR_DEV_ROOT_DIGEST": identity.root_digest},
        provider_environment={"PATH": str(docker.directory)},
    )
    try:
        with _controller(identity, project.watch_invocation(), mode="up") as (process, messages):
            assert messages.read() == {"mutationRootDigest": identity.root_digest}
            deadline = time.monotonic() + 20
            while "began compose up" not in docker.events():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            process.kill()
            process.wait(timeout=5)
            _require_provider_lease(identity)
            _assert_fenced(identity)
    finally:
        docker.release()
    with instance_operation_lock(identity, timeout_seconds=10):
        assert docker.events()[-1] == "ended compose up"


_REPORTING_PROVIDER = """
import signal, sys
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
sys.stdin.readline()
print("progress of another image", flush=True)
print("ended", file=sys.stderr, flush=True)
"""


@pytest.mark.parametrize("held", [False, True])
def test_held_output_lets_a_reporting_provider_outlive_its_controller(
    tmp_path: Path, held: bool
) -> None:
    # Named pipes stand in for the streams that Linux exposes below /proc/<pid>/fd.
    for stream in ("1", "2"):
        os.mkfifo(tmp_path / stream)
    with ExitStack() as resources:
        controller = [os.open(tmp_path / name, os.O_RDONLY | os.O_NONBLOCK) for name in ("1", "2")]
        writers = [os.open(tmp_path / name, os.O_WRONLY) for name in ("1", "2")]
        provider = subprocess.Popen(
            [sys.executable, "-c", _REPORTING_PROVIDER],
            stdin=subprocess.PIPE,
            stdout=writers[0],
            stderr=writers[1],
        )
        resources.callback(provider.wait, timeout=5)
        resources.callback(provider.kill)
        for descriptor in writers:
            os.close(descriptor)
        output = resources.enter_context(_held_output(tmp_path)) if held else ()
        for descriptor in controller:
            os.close(descriptor)

        provider.communicate(b"\n", timeout=10)

        assert provider.returncode == (0 if held else -signal.SIGPIPE)
        if held:
            assert [os.read(descriptor, 64) for descriptor in output] == [
                b"progress of another image\n",
                b"ended\n",
            ]


def test_held_output_rejects_a_stream_that_is_not_a_captured_pipe(tmp_path: Path) -> None:
    for stream in ("1", "2"):
        (tmp_path / stream).write_bytes(b"")
    with (
        pytest.raises(WatchClientWitnessError, match="output_unproved"),
        _held_output(tmp_path),
    ):
        pytest.fail("an uncaptured stream was admitted as provider output")


@pytest.mark.parametrize("lease", ["held", "released"])
def test_an_ended_provider_is_reported_with_bounded_facts(
    identity: InstanceIdentity, lease: str
) -> None:
    handle, alive = os.pipe()
    output, reports = os.pipe()
    with ExitStack() as resources:
        resources.callback(os.close, handle)
        resources.callback(os.close, output)
        os.set_blocking(output, False)
        provider = _LiveProvider(identity, handle, (output,), time.monotonic())
        provider.require_alive("before-controller-death")
        os.write(reports, b"private-provider-output")
        os.close(reports)
        os.close(alive)
        if lease == "held":
            resources.enter_context(instance_operation_lock(identity))

        with pytest.raises(WatchClientWitnessError, match="lifetime_unobserved") as caught:
            provider.require_alive("after-controller-death")

    observation = caught.value.observation
    assert int(observation.pop("providerElapsedMs")) >= 0
    assert observation == {
        "providerObservation": "after-controller-death",
        "providerExit": "unavailable",
        "providerOutputBytes": "23",
        "mutationLease": lease,
    }


@pytest.mark.parametrize("wait_status,expected", [(signal.SIGPIPE, "-13"), (17 << 8, "17")])
def test_provider_exit_is_read_from_its_process_descriptor(
    monkeypatch: pytest.MonkeyPatch, wait_status: int, expected: str
) -> None:
    def ioctl(handle: int, request: int, info: bytearray) -> int:
        # _IOWR(0xFF, 11, 64 bytes); the wait status is the last 32-bit field.
        assert (handle, request, len(info)) == (7, 0xC040FF0B, 64)
        assert int.from_bytes(info[:8], sys.byteorder) == 8
        info[60:] = int(wait_status).to_bytes(4, sys.byteorder)
        return 0

    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    assert _provider_exit(7) == expected


def _await(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "the expected provider state was not reached"
        time.sleep(0.02)


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux process descriptors")
def test_a_reporting_provider_is_observed_after_its_controller_dies(
    identity: InstanceIdentity, tmp_path: Path
) -> None:
    docker = StandInDocker(tmp_path / "tools", identity)
    docker.plan(hold=["compose build"], report=True)
    ensure_private_directory(identity.state_home)
    project = compose.ComposeProject(
        identity,
        {"CI_COORDINATOR_DEV_ROOT_DIGEST": identity.root_digest},
        provider_environment={"PATH": str(docker.directory)},
    )
    # The stand-in is a script, so its process runs the interpreter.
    interpreter = _binary_digest(Path(sys.executable))
    epoch = {"dockerBinarySha256": interpreter, "composeBinarySha256": interpreter}
    try:
        with _controller(identity, project.watch_invocation(), mode="up") as (process, messages):
            assert messages.read() == {"mutationRootDigest": identity.root_digest}
            _await(lambda: "began compose build" in docker.events())
            with _live_provider_child(identity, process, epoch) as provider:
                process.kill()
                process.wait(timeout=5)
                provider.unread_output()
                _await(lambda: provider.unread_output() > 0)
                provider.require_alive("after-controller-death")
                _require_provider_lease(identity)

                docker.release()
                with selectors.DefaultSelector() as selector:
                    selector.register(provider.handle, selectors.EVENT_READ)
                    assert selector.select(timeout=10)
                with pytest.raises(WatchClientWitnessError, match="lifetime_unobserved") as caught:
                    provider.require_alive("after-release")
    finally:
        docker.release()
    assert docker.events()[-1] == "ended compose build"
    assert caught.value.observation["mutationLease"] == "released"
    # Older kernels keep no exit status, and a container init may not reap at once.
    assert caught.value.observation["providerExit"] in {"0", "unavailable", "unreaped"}


def _install_isolated_fixture(
    identity: InstanceIdentity,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail: str | None = None,
    nested: bool = False,
    provider: Literal["watch", "debug", "up"] = "watch",
    aliased: bool = False,
) -> tuple[Path, list[str]]:
    root = identity.repo_root.parent if nested else identity.repo_root.parent.parent
    allocated = root / "abandoned-owner"
    allocated.mkdir()
    exposed_root = allocated
    if aliased:
        alias = identity.repo_root.parent.parent / "retention-alias"
        alias.symlink_to(root, target_is_directory=True)
        exposed_root = alias / allocated.name
    events: list[str] = []

    class Lifecycle:
        def __init__(self, *, repo_root: Path, temp_prefix: str) -> None:
            assert repo_root == identity.repo_root
            assert temp_prefix == f"ci-coordinator-{provider}-abandoned-"
            self.temp_root = exposed_root
            self.worktree = exposed_root / "worktree"

        def add_detached_worktree(self, revision: str) -> None:
            assert revision == "HEAD"
            events.append("add")
            self.worktree.mkdir()
            (self.worktree / "retained-source").write_bytes(b"source")

        def cleanup(self) -> CleanupResult:
            events.append("cleanup")
            return CleanupResult("passed", "removed")

    class Project:
        def __init__(
            self,
            child: InstanceIdentity,
            environment: Mapping[str, str],
            *,
            provider_environment: Mapping[str, str],
        ) -> None:
            self.identity = child

        def assert_unallocated(self) -> None:
            events.append("unallocated")

        def up(self) -> LocalEndpoints:
            events.append("up")
            if fail == "startup":
                raise WatchClientWitnessError("startup_failed")
            return LocalEndpoints("api", "ui", "postgres")

        def reset(self) -> None:
            events.append("reset")

    def state(child: InstanceIdentity) -> dict[str, str]:
        (child.state_home / "credential-sentinel").write_bytes(b"credential")
        return {}

    def batch(
        child: InstanceIdentity, _project: object, *, hard_parent_death: bool
    ) -> dict[str, object]:
        assert hard_parent_death is True
        with owned_watch_session(child) as session:
            session.run(("fixture-provider",), cwd=child.repo_root, env={})
        _assert_fenced(child)
        if fail == "native":
            raise WatchClientWitnessError("native_failed")
        return {"nonce": session.nonce, "retained": True}

    def finite_batch(child: InstanceIdentity, _project: object, kind: str) -> dict[str, object]:
        assert kind == provider
        assert inspect_watch(child).phase == "absent"
        if fail == "native":
            raise WatchClientWitnessError("native_failed", observation={"providerExit": "-13"})
        return {"retained": True, "mutationDescriptorRetained": True}

    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(detached_worktree_lifecycle, "DetachedWorktreeLifecycle", Lifecycle)
    monkeypatch.setattr(compose, "ComposeProject", Project)
    monkeypatch.setattr(secrets, "ensure_instance_state", state)
    monkeypatch.setattr(watch_batch_witness, "verify_watch_batch", batch)
    monkeypatch.setattr(watch_batch_witness, "verify_finite_provider_batch", finite_batch)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(
        watch_session, "run_interactive", lambda *_args, **_kwargs: InteractiveResult(1, True)
    )
    return allocated, events


def test_expected_abandonment_retains_its_sibling_after_normal_outer_cleanup(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch
) -> None:
    allocated, events = _install_isolated_fixture(identity, monkeypatch)
    invocation = ProviderInvocation(("docker",), identity.repo_root, {})
    receipt = verify_isolated_abandonment(identity, invocation)
    child = derive_instance_identity(allocated / "worktree", state_home=allocated / "state")
    record = operation_paths(child).session.read_bytes()
    assert events == ["add", "unallocated", "up"]
    retained = receipt["retainedFixture"]
    assert isinstance(retained, dict) and retained["tempRoot"] == str(allocated)
    assert receipt["nonce"] == inspect_watch(child).nonce
    shutil.rmtree(identity.repo_root.parent)
    assert (child.repo_root / "retained-source").read_bytes() == b"source"
    assert (child.state_home / "credential-sentinel").read_bytes() == b"credential"
    assert operation_paths(child).session.read_bytes() == record
    _assert_fenced(child)


def test_failed_abnormal_assertion_preserves_fence_and_actionable_fixture_location(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch
) -> None:
    allocated, events = _install_isolated_fixture(identity, monkeypatch, fail="native")
    invocation = ProviderInvocation(("docker",), identity.repo_root, {})
    with pytest.raises(WatchClientWitnessError, match="fixture_retained") as caught:
        verify_isolated_abandonment(identity, invocation)
    assert events == ["add", "unallocated", "up"]
    retained = caught.value.retained_fixture
    assert retained is not None and retained["tempRoot"] == str(allocated)
    child = derive_instance_identity(allocated / "worktree", state_home=allocated / "state")
    assert inspect_watch(child).nonce is not None
    assert retained["probeReason"] == "native_failed"
    assert retained["watchNonce"] == inspect_watch(child).nonce
    _assert_fenced(child)


def test_startup_failure_without_a_watch_still_has_normal_cleanup_admission(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allocated, events = _install_isolated_fixture(identity, monkeypatch, fail="startup")
    invocation = ProviderInvocation(("docker",), identity.repo_root, {})
    with pytest.raises(WatchClientWitnessError, match="startup_failed"):
        verify_isolated_abandonment(identity, invocation)
    assert events == ["add", "unallocated", "up", "reset", "cleanup"]


@pytest.mark.parametrize("aliased", [False, True])
def test_nested_retention_root_is_rejected_before_worktree_or_provider_allocation(
    identity: InstanceIdentity, monkeypatch: pytest.MonkeyPatch, aliased: bool
) -> None:
    allocated, events = _install_isolated_fixture(
        identity, monkeypatch, nested=True, aliased=aliased
    )
    invocation = ProviderInvocation(("docker",), identity.repo_root, {})
    with pytest.raises(WatchClientWitnessError, match="root_is_nested"):
        verify_isolated_abandonment(identity, invocation)
    assert events == []
    assert not allocated.exists()


@pytest.mark.parametrize("provider", ["debug", "up"])
@pytest.mark.parametrize("failed_probe", [False, True])
def test_finite_provider_abandonment_never_resets_unobserved_provider_effects(
    identity: InstanceIdentity,
    monkeypatch: pytest.MonkeyPatch,
    failed_probe: bool,
    provider: Literal["debug", "up"],
) -> None:
    allocated, events = _install_isolated_fixture(
        identity, monkeypatch, provider=provider, fail="native" if failed_probe else None
    )
    invocation = ProviderInvocation(("docker",), identity.repo_root, {})
    retained: object
    if failed_probe:
        with pytest.raises(
            WatchClientWitnessError, match=f"{provider}_abnormal_fixture_retained"
        ) as caught:
            verify_isolated_abandonment(identity, invocation, provider=provider)
        retained = caught.value.retained_fixture
        assert retained is not None
        assert (retained["probeReason"], retained["providerExit"]) == ("native_failed", "-13")
    else:
        receipt = verify_isolated_abandonment(identity, invocation, provider=provider)
        retained = receipt["retainedFixture"]
    assert isinstance(retained, dict) and retained["tempRoot"] == str(allocated)
    assert events == ["add", "unallocated", "up"]
    child = derive_instance_identity(allocated / "worktree", state_home=allocated / "state")
    # Fixture retention does not fabricate a product watch fence or terminal outcome.
    assert inspect_watch(child).phase == "absent"
    assert (child.repo_root / "retained-source").read_bytes() == b"source"
    assert (child.state_home / "credential-sentinel").read_bytes() == b"credential"

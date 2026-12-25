from __future__ import annotations

import asyncio
import base64
import json
from hashlib import sha256

import httpx2 as httpx
import pytest

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.execution_orchestration import TARGET_CONTROL_FILE_PATHS
from ci_coordinator.integrations.github import GitHubAppTransportFactory
from ci_coordinator.integrations.github.app_transport_profile import GITHUB_API_VERSION
from ci_coordinator.integrations.github.workflow_discovery import GitHubWorkflowSnapshotReader
from ci_coordinator.kernel import canonical_json, utf16_sort_key
from ci_coordinator.workflow_discovery.outcomes import (
    SnapshotReadOutcome,
    WorkflowDiscoveryUnavailable,
)
from ci_coordinator.workflow_discovery.source import (
    RepositoryWorkflowSnapshot,
    git_blob_sha1,
)

from ._github_app_transport_support import _factory, _private_key, _token_response

COMMIT_SHA = "a" * 40
ROOT_TREE_SHA = "b" * 40
GITHUB_TREE_SHA = "c" * 40
WORKFLOWS_TREE_SHA = "d" * 40
TARGET_TREE_SHA = "e" * 40
CONTENT = (
    b"name: CI\non: push\njobs:\n  test:\n"
    b"    name: Full CI\n    runs-on: ubuntu-latest\n    steps: []\n"
)
BLOB_SHA = git_blob_sha1(CONTENT)
REGISTRY_CONTENT = (
    canonical_json(
        {
            "schemaVersion": "dynamic-ci-target-execution-registry/v1",
            "generator": {"id": "target-workflow", "version": "1"},
            "adapterFiles": [
                {"path": path, "sha256": "0" * 64}
                for path in sorted(
                    (*TARGET_CONTROL_FILE_PATHS, ".github/workflows/ci.yml"),
                    key=utf16_sort_key,
                )
            ],
            "workflows": [
                {
                    "workflowPath": ".github/workflows/ci.yml",
                    "executionKind": "native-job-set",
                    "executionJobs": [{"jobId": "test", "needs": ["plan"]}],
                    "planRequestJobId": "plan-request",
                    "planRequestWorkflowRef": (
                        "example-org/ci-coordinator/"
                        ".github/workflows/trusted-plan-request.yml@" + "1" * 40
                    ),
                    "planJobId": "plan",
                    "fallbackJobId": None,
                    "gateJobId": "gate",
                    "gateSignalName": "Pull Request Gate",
                    "requiredJobIds": [],
                }
            ],
            "profiles": [
                {
                    "profileId": "python",
                    "workflowPath": ".github/workflows/ci.yml",
                    "jobId": "test",
                    "executionKind": "native-job-set",
                    "runnerProfileId": "ubuntu",
                    "permissionProfileId": "contents-read",
                    "credentialProfileId": "none",
                    "fixtureProfileId": "unit",
                    "serviceProfileIds": [],
                    "capacityClassId": "hosted",
                }
            ],
        }
    )
    + b"\n"
)


def test_reader_binds_numeric_repository_to_one_commit_tree_blob_chain() -> None:
    requests: list[str] = []
    grants: list[object] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path.endswith("/access_tokens"):
            grants.append(json.loads(request.content))
        return _discovery_response(request)

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory))

    assert isinstance(result, RepositoryWorkflowSnapshot)
    assert result.revision == COMMIT_SHA
    assert result.repository.scope == RepositoryScope(77, 501)
    assert result.sources[0].content == CONTENT
    assert result.failures == ()
    assert grants == [
        {"repository_ids": [501], "permissions": {"metadata": "read"}},
        {"repository_ids": [501], "permissions": {"contents": "read"}},
    ]
    assert requests == [
        "/app/installations/77/access_tokens",
        "/repositories/501",
        "/app/installations/77/access_tokens",
        "/repos/example/repo/git/ref/heads/master",
        f"/repos/example/repo/git/commits/{COMMIT_SHA}",
        f"/repos/example/repo/git/trees/{ROOT_TREE_SHA}",
        f"/repos/example/repo/git/trees/{GITHUB_TREE_SHA}",
        f"/repos/example/repo/git/trees/{WORKFLOWS_TREE_SHA}",
        f"/repos/example/repo/git/blobs/{BLOB_SHA}",
        "/repositories/501",
    ]


@pytest.mark.parametrize(
    ("path", "responses", "expected_reason"),
    (
        ("/repositories/501", ({"id": 999},), "provider_binding_mismatch"),
        (
            "/repositories/501",
            ({}, {"name": "renamed", "full_name": "example/renamed"}),
            "provider_binding_mismatch",
        ),
        (
            "/repos/example/repo/git/ref/heads/master",
            ({"ref": "refs/heads/release"},),
            "malformed_provider_response",
        ),
        (
            f"/repos/example/repo/git/trees/{WORKFLOWS_TREE_SHA}",
            ({"sha": "9" * 40},),
            "malformed_provider_response",
        ),
    ),
    ids=("foreign-repository-id", "renamed-during-read", "foreign-ref", "foreign-tree"),
)
def test_provider_response_for_another_identity_is_never_admitted(
    path: str,
    responses: tuple[dict[str, object], ...],
    expected_reason: str,
) -> None:
    overrides = iter(responses)

    async def handler(request: httpx.Request) -> httpx.Response:
        response = _discovery_response(request)
        if request.url.path != path:
            return response
        return _response(_json({**json.loads(response.content), **next(overrides)}))

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory))

    assert result == WorkflowDiscoveryUnavailable(expected_reason)
    assert next(overrides, None) is None


@pytest.mark.parametrize(
    ("status", "headers", "expected_reason"),
    [
        (429, {"retry-after": "60"}, "rate_limited"),
        (404, {}, "not_found"),
        (503, {}, "unavailable"),
    ],
)
def test_failed_repository_rebinding_keeps_the_provider_reason(
    status: int,
    headers: dict[str, str],
    expected_reason: str,
) -> None:
    repository_reads = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal repository_reads
        if request.url.path == "/repositories/501":
            repository_reads += 1
            if repository_reads == 2:
                response = _response(b"{}", status=status)
                response.headers.update(headers)
                return response
        return _discovery_response(request)

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert result == WorkflowDiscoveryUnavailable(expected_reason)
    assert repository_reads == 2


def test_invalid_revision_performs_no_provider_io() -> None:
    calls = 0

    async def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError("invalid revision must not reach provider transport")

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision="a" * 41))

    assert result == WorkflowDiscoveryUnavailable("invalid_revision")
    assert calls == 0


def test_shared_snapshot_admission_rejects_overlap_before_provider_io() -> None:
    async def scenario() -> tuple[SnapshotReadOutcome, SnapshotReadOutcome, int]:
        entered = asyncio.Event()
        release = asyncio.Event()
        provider_calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal provider_calls
            provider_calls += 1
            if request.url.path.endswith("/access_tokens") and not entered.is_set():
                entered.set()
                await release.wait()
            return _discovery_response(request)

        factory = _factory(_private_key(), httpx.MockTransport(handler))
        reader = GitHubWorkflowSnapshotReader(factory)
        first_task = asyncio.create_task(_read_with(reader, revision=COMMIT_SHA))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            second = await _read_with(reader, revision=COMMIT_SHA)
            calls_before_release = provider_calls
            release.set()
            first = await first_task
            return first, second, calls_before_release
        finally:
            release.set()
            if not first_task.done():
                first_task.cancel()
            await asyncio.gather(first_task, return_exceptions=True)
            await factory.aclose()

    first, second, provider_calls = asyncio.run(scenario())

    assert isinstance(first, RepositoryWorkflowSnapshot)
    assert second == WorkflowDiscoveryUnavailable("overloaded")
    assert provider_calls == 1


def test_snapshot_admission_is_held_until_the_read_context_closes() -> None:
    async def scenario() -> tuple[SnapshotReadOutcome, SnapshotReadOutcome, SnapshotReadOutcome]:
        provider_calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal provider_calls
            provider_calls += 1
            return _discovery_response(request)

        factory = _factory(_private_key(), httpx.MockTransport(handler))
        reader = GitHubWorkflowSnapshotReader(factory)
        try:
            async with reader.read(scope=RepositoryScope(77, 501), revision=COMMIT_SHA) as held:
                calls_while_held = provider_calls
                overlapping = await _read_with(reader, revision=COMMIT_SHA)
                assert provider_calls == calls_while_held
            return held, overlapping, await _read_with(reader, revision=COMMIT_SHA)
        finally:
            await factory.aclose()

    held, overlapping, following = asyncio.run(scenario())

    assert isinstance(held, RepositoryWorkflowSnapshot)
    assert overlapping == WorkflowDiscoveryUnavailable("overloaded")
    assert following == held


@pytest.mark.parametrize("failing", ["tree", "blob"])
def test_an_aborted_read_leaves_no_provider_request_after_its_admission(failing: str) -> None:
    contents = tuple(CONTENT + b"\n" * index for index in range(1, 4))
    entries = tuple(
        _blob_entry(f"{index}.yml", git_blob_sha1(content), len(content))
        for index, content in enumerate(contents)
    )
    paths = {
        "tree": (f"/git/trees/{WORKFLOWS_TREE_SHA}", f"/git/trees/{TARGET_TREE_SHA}"),
        "blob": tuple(f"/git/blobs/{git_blob_sha1(content)}" for content in contents),
    }[failing]

    async def scenario() -> tuple[int, SnapshotReadOutcome]:
        pending = 0
        armed = True
        all_pending = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal pending
            if armed and request.url.path.endswith(paths):
                pending += 1
                if pending == len(paths):
                    all_pending.set()
                try:
                    await all_pending.wait()
                    if request.url.path.endswith(paths[0]):
                        raise RuntimeError("transport defect")
                    await asyncio.sleep(60)
                finally:
                    pending -= 1
            return _discovery_response(
                request,
                workflow_entries=entries if armed else None,
                registry_content=REGISTRY_CONTENT,
            )

        factory = _factory(_private_key(), httpx.MockTransport(handler))
        reader = GitHubWorkflowSnapshotReader(factory)
        try:
            with pytest.raises((RuntimeError, ExceptionGroup)):
                await _read_with(reader, revision=COMMIT_SHA)
            pending_after_release = pending
            armed = False
            return pending_after_release, await _read_with(reader, revision=COMMIT_SHA)
        finally:
            await factory.aclose()

    pending_after_release, following = asyncio.run(scenario())

    assert pending_after_release == 0
    assert isinstance(following, RepositoryWorkflowSnapshot)


def test_one_blob_failure_remains_an_explicit_partial_source() -> None:
    second_content = CONTENT.replace(b"Full CI", b"Other CI")
    second_sha = git_blob_sha1(second_content)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/git/blobs/{second_sha}"):
            return _response(b'{"message":"not found"}', status=404)
        return _discovery_response(
            request,
            workflow_entries=(
                _blob_entry("ci.yml", BLOB_SHA, len(CONTENT)),
                _blob_entry("other.yaml", second_sha, len(second_content)),
            ),
        )

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert isinstance(result, RepositoryWorkflowSnapshot)
    assert [source.path for source in result.sources] == [".github/workflows/ci.yml"]
    assert [(failure.path, failure.reason) for failure in result.failures] == [
        (".github/workflows/other.yaml", "not_found")
    ]


def test_non_files_are_ignored_and_unsupported_blobs_are_explicit() -> None:
    symlink_content = b"../shared/ci.yml"
    symlink_sha = git_blob_sha1(symlink_content)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _discovery_response(
            request,
            workflow_entries=(
                _blob_entry("ci.yml", BLOB_SHA, len(CONTENT)),
                _tree_entry("directory.yml", "e" * 40),
                _blob_entry("linked.yaml", symlink_sha, len(symlink_content), mode="120000"),
                _blob_entry("windows\\ci.yml", BLOB_SHA, len(CONTENT)),
            ),
        )

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert isinstance(result, RepositoryWorkflowSnapshot)
    assert [source.path for source in result.sources] == [".github/workflows/ci.yml"]
    assert [(failure.path, failure.reason) for failure in result.failures] == [
        (".github/workflows/linked.yaml", "unsupported_object"),
        (".github/workflows/windows\\ci.yml", "unsupported_object"),
    ]


@pytest.mark.parametrize("tree_sha", [ROOT_TREE_SHA, GITHUB_TREE_SHA, WORKFLOWS_TREE_SHA])
def test_unrelated_file_names_do_not_block_the_workflow_inventory(tree_sha: str) -> None:
    unrelated = [_blob_entry(name, BLOB_SHA, 0) for name in ("Icon\r", " notes", "ci.yml ")]

    async def handler(request: httpx.Request) -> httpx.Response:
        response = _discovery_response(request)
        if not request.url.path.endswith(f"/git/trees/{tree_sha}"):
            return response
        return _tree(tree_sha, [*json.loads(response.content)["tree"], *unrelated])

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert isinstance(result, RepositoryWorkflowSnapshot)
    assert [source.path for source in result.sources] == [".github/workflows/ci.yml"]
    assert result.failures == ()


def test_reader_preserves_a_workflow_name_beyond_the_former_full_path_bound() -> None:
    long_name = f"{'a' * 240}.yml"

    async def handler(request: httpx.Request) -> httpx.Response:
        return _discovery_response(
            request,
            workflow_entries=(_blob_entry(long_name, BLOB_SHA, len(CONTENT)),),
        )

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert isinstance(result, RepositoryWorkflowSnapshot)
    assert result.sources[0].path == f".github/workflows/{long_name}"


@pytest.mark.parametrize(
    ("registry_content", "expected_status"),
    (
        (REGISTRY_CONTENT, "available"),
        (json.dumps(json.loads(REGISTRY_CONTENT), indent=2).encode() + b"\n", "invalid"),
        (
            REGISTRY_CONTENT.replace(b'"Pull Request Gate"', b'"Pull Request Gate "'),
            "available",
        ),
        (b"{}", "invalid"),
    ),
    ids=("canonical", "reformatted", "padded-signal", "empty"),
)
def test_reader_projects_target_registry_from_the_same_commit_tree(
    registry_content: bytes,
    expected_status: str,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return _discovery_response(request, registry_content=registry_content)

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert isinstance(result, RepositoryWorkflowSnapshot)
    assert result.target_projection.status == expected_status
    if expected_status == "available":
        assert result.target_projection.registry_hash is not None
        workflow = result.target_projection.workflows[0]
        assert workflow.workflow_path == ".github/workflows/ci.yml"
        assert workflow.execution_jobs[0].needs == ("plan",)
    else:
        assert result.target_projection.registry_hash is None
        assert result.target_projection.workflows == ()


@pytest.mark.parametrize(
    ("content", "served", "changed_paths"),
    (
        (CONTENT, True, ()),
        (CONTENT + b"\n", True, (".github/workflows/ci.yml",)),
        (CONTENT, False, ()),
        (None, True, (".github/workflows/ci.yml",)),
    ),
    ids=("registered-content", "edited", "unread", "absent"),
)
def test_reader_compares_registered_workflow_digests_with_the_same_commit(
    content: bytes | None,
    served: bool,
    changed_paths: tuple[str, ...],
) -> None:
    registry_content = REGISTRY_CONTENT.replace(
        b'"path":".github/workflows/ci.yml","sha256":"' + b"0" * 64,
        b'"path":".github/workflows/ci.yml","sha256":"' + sha256(CONTENT).hexdigest().encode(),
    )
    assert registry_content != REGISTRY_CONTENT
    body = CONTENT if content is None else content
    blob_sha = git_blob_sha1(body)
    name = "other.yml" if content is None else "ci.yml"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/git/blobs/{blob_sha}"):
            if not served:
                return _response(b"{}", status=404)
            return _blob_response(blob_sha, body)
        return _discovery_response(
            request,
            workflow_entries=(_blob_entry(name, blob_sha, len(body)),),
            registry_content=registry_content,
        )

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert isinstance(result, RepositoryWorkflowSnapshot)
    assert result.target_projection.status == "available"
    assert result.target_projection.changed_workflow_paths == changed_paths


def test_truncated_tree_never_becomes_empty_or_complete() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/git/trees/{ROOT_TREE_SHA}"):
            return _response(_json({"sha": ROOT_TREE_SHA, "truncated": True, "tree": []}))
        return _discovery_response(request)

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert result == WorkflowDiscoveryUnavailable("source_tree_limit_exceeded")


@pytest.mark.parametrize(
    ("file_count", "declared_size"),
    ((65, len(CONTENT)), (1, 262_145), (17, 262_144)),
    ids=("file-count", "single-file-bytes", "aggregate-bytes"),
)
def test_source_limits_fail_closed_before_blob_fetch(
    file_count: int,
    declared_size: int,
) -> None:
    workflow_entries = tuple(
        _blob_entry(f"workflow-{index}.yml", BLOB_SHA, declared_size) for index in range(file_count)
    )
    requests: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return _discovery_response(request, workflow_entries=workflow_entries)

    factory = _factory(_private_key(), httpx.MockTransport(handler))
    result = asyncio.run(_read(factory, revision=COMMIT_SHA))

    assert result == WorkflowDiscoveryUnavailable("source_limit_exceeded")
    assert not any("/git/blobs/" in path for path in requests)


async def _read(
    factory: GitHubAppTransportFactory,
    *,
    revision: str | None = None,
) -> SnapshotReadOutcome:
    try:
        return await _read_with(GitHubWorkflowSnapshotReader(factory), revision=revision)
    finally:
        await factory.aclose()


async def _read_with(
    reader: GitHubWorkflowSnapshotReader,
    *,
    revision: str | None,
) -> SnapshotReadOutcome:
    async with reader.read(scope=RepositoryScope(77, 501), revision=revision) as snapshot:
        return snapshot


def _discovery_response(
    request: httpx.Request,
    *,
    workflow_entries: tuple[dict[str, object], ...] | None = None,
    registry_content: bytes | None = None,
) -> httpx.Response:
    path = request.url.path
    if path.endswith("/access_tokens"):
        return _token_response()
    if path == "/repositories/501":
        return _response(
            _json(
                {
                    "id": 501,
                    "owner": {"login": "example"},
                    "name": "repo",
                    "full_name": "example/repo",
                    "default_branch": "master",
                }
            )
        )
    if path.endswith("/git/ref/heads/master"):
        return _response(
            _json({"ref": "refs/heads/master", "object": {"type": "commit", "sha": COMMIT_SHA}})
        )
    if path.endswith(f"/git/commits/{COMMIT_SHA}"):
        return _response(_json({"sha": COMMIT_SHA, "tree": {"sha": ROOT_TREE_SHA}}))
    if path.endswith(f"/git/trees/{ROOT_TREE_SHA}"):
        root_entries = [_tree_entry(".github", GITHUB_TREE_SHA)]
        if registry_content is not None:
            root_entries.append(_tree_entry(".ci-coordinator", TARGET_TREE_SHA))
        return _tree(ROOT_TREE_SHA, root_entries)
    if path.endswith(f"/git/trees/{GITHUB_TREE_SHA}"):
        return _tree(GITHUB_TREE_SHA, [_tree_entry("workflows", WORKFLOWS_TREE_SHA)])
    if path.endswith(f"/git/trees/{WORKFLOWS_TREE_SHA}"):
        resolved_entries = workflow_entries or (_blob_entry("ci.yml", BLOB_SHA, len(CONTENT)),)
        return _tree(WORKFLOWS_TREE_SHA, resolved_entries)
    if path.endswith(f"/git/trees/{TARGET_TREE_SHA}") and registry_content is not None:
        registry_sha = git_blob_sha1(registry_content)
        return _tree(
            TARGET_TREE_SHA,
            [_blob_entry("execution-registry.v1.json", registry_sha, len(registry_content))],
        )
    if path.endswith(f"/git/blobs/{BLOB_SHA}"):
        return _blob_response(BLOB_SHA, CONTENT)
    if registry_content is not None:
        registry_sha = git_blob_sha1(registry_content)
        if path.endswith(f"/git/blobs/{registry_sha}"):
            return _blob_response(registry_sha, registry_content)
    raise AssertionError(f"unexpected GitHub request: {path}")


def _blob_response(sha: str, content: bytes) -> httpx.Response:
    return _response(
        _json(
            {
                "sha": sha,
                "size": len(content),
                "encoding": "base64",
                "content": base64.b64encode(content).decode(),
            }
        )
    )


def _tree(sha: str, entries: object) -> httpx.Response:
    return _response(_json({"sha": sha, "truncated": False, "tree": entries}))


def _tree_entry(name: str, sha: str) -> dict[str, object]:
    return {"path": name, "mode": "040000", "type": "tree", "sha": sha}


def _blob_entry(
    name: str,
    sha: str,
    size: int,
    *,
    mode: str = "100644",
) -> dict[str, object]:
    return {"path": name, "mode": mode, "type": "blob", "sha": sha, "size": size}


def _response(body: bytes, *, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        headers={
            "content-type": "application/json",
            "x-github-api-version-selected": GITHUB_API_VERSION,
        },
        content=body,
    )


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()

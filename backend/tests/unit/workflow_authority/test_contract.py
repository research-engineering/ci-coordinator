from __future__ import annotations

from dataclasses import replace

import pytest

from ci_coordinator.kernel import bounded_canonical_json
from ci_coordinator.workflow_authority import (
    GitTreeChild,
    RetainedBlobObject,
    RetainedTreeObject,
    WorkflowAuthorityError,
    WorkflowAuthorityEvidence,
    WorkflowAuthorityRepository,
    WorkflowManifestEntry,
    decode_manifest,
    decode_source_binding,
    encode_manifest,
    encode_source_binding,
    git_blob_oid,
    git_tree_oid,
)

from .factories import DEFAULT_SCOPE, WORKFLOW_CONTENT, WORKFLOW_PATH, evidence, retained_tree


def test_git_object_construction_matches_independent_git_golden_vectors() -> None:
    assert git_blob_oid(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"
    assert git_tree_oid(()) == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    child = GitTreeChild(
        "ci.yml",
        "100644",
        "blob",
        "ce013625030ba8dba906f756967f9e9ca394464a",
        6,
    )
    assert git_tree_oid((child,)) == "c4430fe9bc2da13d3deedd4f20ad99ce407f93bc"


def test_manifest_and_source_binding_codecs_are_exact_round_trips() -> None:
    value = evidence()

    assert decode_manifest(encode_manifest(value.manifest)) == value.manifest
    assert decode_source_binding(encode_source_binding(value.source_binding)) == (
        value.source_binding
    )


@pytest.mark.parametrize("suffix", [b" ", b"\n", b"\t"], ids=["space", "newline", "tab"])
def test_codecs_reject_noncanonical_json(suffix: bytes) -> None:
    value = evidence()

    with pytest.raises(WorkflowAuthorityError, match="canonical"):
        decode_manifest(value.manifest.canonical_bytes + suffix)


def test_non_ci_commit_changes_only_the_source_binding() -> None:
    first = evidence(revision="a" * 40, unrelated_root_content=b"first\n")
    second = evidence(revision="b" * 40, unrelated_root_content=b"second\n")

    assert first.manifest.manifest_digest == second.manifest.manifest_digest
    assert first.source_binding.binding_digest != second.source_binding.binding_digest
    assert first.source_binding.root_tree_id != second.source_binding.root_tree_id


@pytest.mark.parametrize(
    ("declared_size", "content", "object_id", "expected_code"),
    (
        (
            len(WORKFLOW_CONTENT) + 1,
            WORKFLOW_CONTENT,
            git_blob_oid(WORKFLOW_CONTENT),
            "blob_size_mismatch",
        ),
        (
            len(WORKFLOW_CONTENT),
            WORKFLOW_CONTENT + b"x",
            git_blob_oid(WORKFLOW_CONTENT),
            "blob_size_mismatch",
        ),
        (len(WORKFLOW_CONTENT), WORKFLOW_CONTENT, "f" * 40, "blob_object_mismatch"),
    ),
    ids=("provider-size", "observed-size", "object-id"),
)
def test_blob_mutations_fail_closed(
    declared_size: int,
    content: bytes,
    object_id: str,
    expected_code: str,
) -> None:
    with pytest.raises(WorkflowAuthorityError) as raised:
        RetainedBlobObject(WORKFLOW_PATH, "100644", object_id, declared_size, content)

    assert raised.value.code == expected_code


def test_tree_object_mutation_fails_closed() -> None:
    valid = evidence().trees[-1]
    altered_child = replace(valid.entries[0], object_id="f" * 40)

    with pytest.raises(WorkflowAuthorityError, match="tree object id"):
        replace(valid, entries=(altered_child,))


def test_nested_workflow_tree_requires_and_retains_every_descendant() -> None:
    base = evidence()
    content = b"support evidence\n"
    blob = RetainedBlobObject(
        ".github/workflows/support/notes.txt",
        "100644",
        git_blob_oid(content),
        len(content),
        content,
    )
    nested = retained_tree(
        ".github/workflows/support",
        GitTreeChild("notes.txt", "100644", "blob", blob.object_id, len(content)),
    )
    workflows = retained_tree(
        ".github/workflows",
        GitTreeChild("support", "040000", "tree", nested.object_id, None),
    )
    github = retained_tree(
        ".github",
        GitTreeChild("workflows", "040000", "tree", workflows.object_id, None),
    )
    root = retained_tree(
        "",
        GitTreeChild(".github", "040000", "tree", github.object_id, None),
    )
    commit = bounded_canonical_json(
        {"sha": "a" * 40, "tree": {"sha": root.object_id}},
        max_bytes=1_048_576,
    )

    result = WorkflowAuthorityEvidence.create(
        repository=base.manifest.repository,
        provider_request=base.source_binding.provider_request,
        source_commit_id="a" * 40,
        root_tree_id=root.object_id,
        commit_response=commit,
        trees=tuple(sorted((root, github, workflows, nested), key=lambda item: item.path)),
        blobs=(blob,),
    )

    assert tuple(entry.path for entry in result.manifest.entries) == (
        ".github/workflows/support",
        ".github/workflows/support/notes.txt",
    )

    with pytest.raises(WorkflowAuthorityError, match="close the path"):
        replace(result, trees=tuple(tree for tree in result.trees if tree != nested))


def test_commit_response_for_another_root_tree_is_rejected() -> None:
    value = evidence(unrelated_root_content=b"first\n")
    other = evidence(unrelated_root_content=b"second\n")

    with pytest.raises(WorkflowAuthorityError) as raised:
        WorkflowAuthorityEvidence.create(
            repository=value.manifest.repository,
            provider_request=value.source_binding.provider_request,
            source_commit_id=value.source_binding.source_commit_id,
            root_tree_id=value.source_binding.root_tree_id,
            commit_response=other.commit_response,
            trees=value.trees,
            blobs=value.blobs,
        )

    assert raised.value.code == "commit_binding_mismatch"


def test_retained_tree_unreachable_from_the_workflow_root_is_rejected() -> None:
    value = evidence()
    content = b"unreachable\n"
    unreachable = retained_tree(
        ".github/workflows/unreachable",
        GitTreeChild("notes.txt", "100644", "blob", git_blob_oid(content), len(content)),
    )

    with pytest.raises(WorkflowAuthorityError) as raised:
        replace(value, trees=(*value.trees, unreachable))

    assert raised.value.code == "incomplete_workflow_traversal"


@pytest.mark.parametrize(
    ("mode", "object_type"),
    (("120000", "blob"), ("160000", "commit")),
    ids=("symlink", "gitlink"),
)
def test_special_workflow_objects_are_rejected(
    mode: str,
    object_type: str,
) -> None:
    base = evidence()
    special = GitTreeChild(
        "unsupported.yml",
        mode,
        object_type,  # type: ignore[arg-type]
        "f" * 40,
        1 if object_type == "blob" else None,
    )
    workflows = retained_tree(".github/workflows", *base.trees[-1].entries, special)
    github = retained_tree(
        ".github",
        GitTreeChild("workflows", "040000", "tree", workflows.object_id, None),
    )
    root = retained_tree(
        "",
        GitTreeChild(".github", "040000", "tree", github.object_id, None),
    )
    commit = bounded_canonical_json(
        {"sha": "a" * 40, "tree": {"sha": root.object_id}},
        max_bytes=1_048_576,
    )

    with pytest.raises(WorkflowAuthorityError, match="symlink, gitlink"):
        WorkflowAuthorityEvidence.create(
            repository=base.manifest.repository,
            provider_request=base.source_binding.provider_request,
            source_commit_id="a" * 40,
            root_tree_id=root.object_id,
            commit_response=commit,
            trees=(root, github, workflows),
            blobs=base.blobs,
        )


def test_workflow_tree_must_be_the_tree_its_root_names() -> None:
    expected = _blob("ci.yml", b"name: expected\n")
    other = _blob("ci.yml", b"name: other\n")
    trees = _chain(_directory(expected))
    assert _assemble(trees, (expected,)).blobs == (expected,)

    with pytest.raises(WorkflowAuthorityError) as raised:
        _assemble((*trees[:2], _directory(other)), (other,))

    assert raised.value.code == "tree_chain_mismatch"


@pytest.mark.parametrize("path", ["docs", ".github/actions"])
def test_trees_outside_the_traversed_path_are_rejected(path: str) -> None:
    blob = _blob("ci.yml", b"name: CI\n")
    trees = _chain(_directory(blob))
    assert _assemble(trees, (blob,)).trees == trees

    with pytest.raises(WorkflowAuthorityError) as raised:
        _assemble((*trees, retained_tree(path)), (blob,))

    assert raised.value.code == "incomplete_workflow_traversal"


@pytest.mark.parametrize("extra", ["blob", "tree"])
def test_objects_that_no_retained_tree_names_are_rejected(extra: str) -> None:
    listed = _blob("ci.yml", b"name: listed\n")
    trees = _chain(_directory(listed))
    assert _assemble(trees, (listed,)).blobs == (listed,)
    unlisted_blob = _blob("unlisted.yml", b"name: unlisted\n")
    unlisted_tree = _directory(_blob("unlisted/ci.yml", b"name: unlisted\n"), name="unlisted")

    with pytest.raises(WorkflowAuthorityError) as raised:
        if extra == "blob":
            _assemble(trees, (listed, unlisted_blob))
        else:
            _assemble((*trees, unlisted_tree), (listed,))

    assert raised.value.code == "incomplete_workflow_traversal"


@pytest.mark.parametrize("field", ["commit", "root-tree"])
def test_commit_response_must_name_the_requested_commit_and_root_tree(field: str) -> None:
    blob = _blob("ci.yml", b"name: CI\n")
    trees = _chain(_directory(blob))
    root_id = trees[0].object_id
    assert _assemble(trees, (blob,), response=("a" * 40, root_id)).blobs == (blob,)

    with pytest.raises(WorkflowAuthorityError) as raised:
        _assemble(
            trees,
            (blob,),
            response=("b" * 40, root_id) if field == "commit" else ("a" * 40, "c" * 40),
        )

    assert raised.value.code == "commit_binding_mismatch"


@pytest.mark.parametrize("parent", ["root", "github"])
def test_ancestor_of_the_workflow_tree_must_itself_be_a_tree(parent: str) -> None:
    blob = _blob("ci.yml", b"name: CI\n")
    workflows = _directory(blob)
    assert _assemble(_chain(workflows), (blob,)).blobs == (blob,)

    with pytest.raises(WorkflowAuthorityError) as raised:
        _assemble(_chain(workflows, gitlink_in=parent), (blob,))

    assert raised.value.code == "tree_chain_mismatch"


@pytest.mark.parametrize(("depth", "admitted"), [(32, True), (33, False)])
def test_workflow_tree_depth_is_bounded(depth: int, admitted: bool) -> None:
    directories = [
        "/".join((".github/workflows", *("nested",) * level)) for level in range(depth + 1)
    ]
    content = b"leaf\n"
    leaf = RetainedBlobObject(
        directories[-1] + "/leaf.txt", "100644", git_blob_oid(content), len(content), content
    )
    trees = [
        retained_tree(
            directories[-1],
            GitTreeChild("leaf.txt", "100644", "blob", leaf.object_id, len(content)),
        )
    ]
    for path in reversed(directories[:-1]):
        trees.append(
            retained_tree(path, GitTreeChild("nested", "040000", "tree", trees[-1].object_id, None))
        )
    root, github, _ = _chain(trees[-1])

    if admitted:
        assert len(_assemble((root, github, *trees), (leaf,)).manifest.entries) == depth + 1
        return
    with pytest.raises(WorkflowAuthorityError) as raised:
        _assemble((root, github, *trees), (leaf,))
    assert raised.value.code == "tree_depth_exceeded"


@pytest.mark.parametrize(("count", "admitted"), [(63, True), (64, False)])
def test_retained_evidence_has_one_aggregate_byte_bound(count: int, admitted: bool) -> None:
    # Every blob alone is within its own bound; 64 of them leave no room for the trees.
    blobs = tuple(_blob(f"{index:02d}.bin", b"x" * 262_144) for index in range(count))
    trees = _chain(_directory(*blobs))

    if admitted:
        assert len(_assemble(trees, blobs).blobs) == count
        return
    with pytest.raises(ValueError, match="aggregate bound"):
        _assemble(trees, blobs)


def _blob(name: str, content: bytes) -> RetainedBlobObject:
    return RetainedBlobObject(
        ".github/workflows/" + name, "100644", git_blob_oid(content), len(content), content
    )


def _directory(*blobs: RetainedBlobObject, name: str = "") -> RetainedTreeObject:
    return retained_tree(
        ".github/workflows" + ("/" + name if name else ""),
        *(
            GitTreeChild(
                blob.path.rpartition("/")[2], blob.mode, "blob", blob.object_id, len(blob.content)
            )
            for blob in blobs
        ),
    )


def _chain(
    workflows: RetainedTreeObject, *, gitlink_in: str | None = None
) -> tuple[RetainedTreeObject, RetainedTreeObject, RetainedTreeObject]:
    github = retained_tree(".github", _ancestor("workflows", workflows, gitlink_in == "github"))
    root = retained_tree("", _ancestor(".github", github, gitlink_in == "root"))
    return root, github, workflows


def _ancestor(name: str, tree: RetainedTreeObject, gitlink: bool) -> GitTreeChild:
    if gitlink:
        return GitTreeChild(name, "160000", "commit", tree.object_id, None)
    return GitTreeChild(name, "040000", "tree", tree.object_id, None)


def _assemble(
    trees: tuple[RetainedTreeObject, ...],
    blobs: tuple[RetainedBlobObject, ...],
    *,
    response: tuple[str, str] | None = None,
) -> WorkflowAuthorityEvidence:
    """Build evidence for commit `a` through the pure constructor, without the adapter."""

    base = evidence()
    root = next(tree for tree in trees if not tree.path)
    commit_sha, tree_sha = response or ("a" * 40, root.object_id)
    return WorkflowAuthorityEvidence.create(
        repository=base.manifest.repository,
        provider_request=base.source_binding.provider_request,
        source_commit_id="a" * 40,
        root_tree_id=root.object_id,
        commit_response=bounded_canonical_json(
            {"sha": commit_sha, "tree": {"sha": tree_sha}}, max_bytes=1_048_576
        ),
        trees=tuple(sorted(trees, key=lambda item: item.path)),
        blobs=tuple(sorted(blobs, key=lambda item: item.path)),
    )


@pytest.mark.parametrize(
    "dropped",
    ["ci.yml", "support/notes.txt", "support"],
    ids=["direct-blob", "nested-blob", "nested-tree"],
)
def test_manifest_rejects_a_row_set_that_misses_a_tree_child(dropped: str) -> None:
    direct, nested = _blob("ci.yml", b"name: CI\n"), _blob("support/notes.txt", b"notes\n")
    support = _directory(nested, name="support")
    workflows = retained_tree(
        ".github/workflows",
        *_directory(direct).entries,
        GitTreeChild("support", "040000", "tree", support.object_id, None),
    )
    manifest = _assemble((*_chain(workflows), support), (direct, nested)).manifest
    assert decode_manifest(encode_manifest(manifest)) == manifest
    path = f".github/workflows/{dropped}"
    document = manifest.to_mapping()
    document["entries"] = [
        entry.to_mapping()
        for entry in manifest.entries
        if entry.path != path and not entry.path.startswith(f"{path}/")
    ]

    with pytest.raises(WorkflowAuthorityError) as raised:
        decode_manifest(bounded_canonical_json(document, max_bytes=1_048_576))

    assert raised.value.code == "codec_rejected"
    assert isinstance(raised.value.__cause__, WorkflowAuthorityError)
    assert raised.value.__cause__.code == "tree_object_mismatch"


@pytest.mark.parametrize("change", ["workflows-tree-id", "blob-id", "mode"])
def test_manifest_rows_must_reproduce_the_stored_tree_id(change: str) -> None:
    manifest = evidence().manifest
    entry = manifest.entries[0]

    with pytest.raises(WorkflowAuthorityError) as raised:
        if change == "workflows-tree-id":
            replace(manifest, workflows_tree_id="f" * 40)
        elif change == "blob-id":
            replace(manifest, entries=(replace(entry, object_id="f" * 40),))
        else:
            replace(manifest, entries=(replace(entry, mode="100755"),))

    assert raised.value.code == "tree_object_mismatch"


def test_manifest_tree_nullable_fields_are_closed() -> None:
    with pytest.raises(ValueError, match="nullable"):
        WorkflowManifestEntry(
            ".github/workflows/nested",
            "040000",
            "tree",
            "f" * 40,
            1,
            None,
            None,
        )


def test_manifest_blob_size_requires_an_exact_integer() -> None:
    valid = evidence().manifest.entries[0]

    with pytest.raises(ValueError, match="evidence fields"):
        replace(valid, declared_size=1, observed_size=True)


def test_source_binding_rejects_reconstructed_cross_repository_request() -> None:
    value = evidence()
    request = replace(
        value.source_binding.provider_request,
        path=f"/repos/other/consumer/git/commits/{value.source_binding.source_commit_id}",
    )

    with pytest.raises(ValueError, match="crosses repository or commit"):
        replace(value.source_binding, provider_request=request)


@pytest.mark.parametrize(
    ("owner", "name"),
    ((".", "consumer"), ("example", ".."), ("example/name", "consumer"), ("example", "bad/name")),
    ids=("dot-owner", "dotdot-name", "owner-slash", "name-slash"),
)
def test_repository_identity_rejects_unsafe_components(owner: str, name: str) -> None:
    with pytest.raises(ValueError, match="safe path components"):
        WorkflowAuthorityRepository(DEFAULT_SCOPE, owner, name, "master")


@pytest.mark.parametrize(
    "default_branch",
    (".", "..", "bad..branch", "-leading", "trailing.lock"),
)
def test_repository_identity_rejects_invalid_default_branch(default_branch: str) -> None:
    with pytest.raises(ValueError, match="canonical Git branch"):
        WorkflowAuthorityRepository(DEFAULT_SCOPE, "example", "consumer", default_branch)

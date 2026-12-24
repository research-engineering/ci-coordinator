from __future__ import annotations

import ast
import importlib.util
import json
import py_compile
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import CodeType, SimpleNamespace
from typing import cast

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from ruamel.yaml import YAML
from scripts.bounded_git import run_git
from scripts.bounded_process import spawn
from scripts.ci_utility_inventory import is_dockerfile
from scripts.dev_environment.toolchain import _instructions
from scripts.workflow_lint import commands as workflow_lint_commands

_DEPENDENCY_REVIEW_ACTION = (
    "actions/dependency-review-action@a1d282b36b6f3519aa1f3fc636f609c47dddb294"
)
_ACTIONLINT_IMAGE = (
    "docker.io/rhysd/actionlint:1.7.12@"
    "sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667"
)
_DATED_ARCHIVE = re.compile(r"https?://snapshot\.debian\.org/archive/[a-z-]+/[0-9]{8}T[0-9]{6}Z")
_APT_INSTALL = re.compile(r"(?:^|\s)(?:/\S*/)?apt(?:-get)?\s(?:.*?\s)??install\s(.*)")
# Public root removed from the Ubuntu trust store on 2026-10-20 (USN-8944-1).
_DISTRUSTED_ROOT = b"""\
-----BEGIN CERTIFICATE-----
MIICTjCCAdOgAwIBAgIKPPYHqWhwDtqLhDAKBggqhkjOPQQDAzBrMQswCQYDVQQG
EwJJTjETMBEGA1UECxMKZW1TaWduIFBLSTElMCMGA1UEChMcZU11ZGhyYSBUZWNo
bm9sb2dpZXMgTGltaXRlZDEgMB4GA1UEAxMXZW1TaWduIEVDQyBSb290IENBIC0g
RzMwHhcNMTgwMjE4MTgzMDAwWhcNNDMwMjE4MTgzMDAwWjBrMQswCQYDVQQGEwJJ
TjETMBEGA1UECxMKZW1TaWduIFBLSTElMCMGA1UEChMcZU11ZGhyYSBUZWNobm9s
b2dpZXMgTGltaXRlZDEgMB4GA1UEAxMXZW1TaWduIEVDQyBSb290IENBIC0gRzMw
djAQBgcqhkjOPQIBBgUrgQQAIgNiAAQjpQy4LRL1KPOxst3iAhKAnjlfSU2fySU0
WXTsuwYc58Byr+iuL+FBVIcUqEqy6HyC5ltqtdyzdc6LBtCGI79G1Y4PPwT01xyS
fvalY8L1X44uT6EYGQIrMgqCZH0Wk9GjQjBAMB0GA1UdDgQWBBR8XQKEE9TMipuB
zhccLikenEhjQjAOBgNVHQ8BAf8EBAMCAQYwDwYDVR0TAQH/BAUwAwEB/zAKBggq
hkjOPQQDAwNpADBmAjEAvvNhzwIQHWSVB7gYboiFBS+DCBeQyh+KTOgNG3qxrdWB
CUfvO6wIBHxcmbHtRwfSAjEAnbpV/KlK6O3t5nYBQnvI+GDZjVGLVTv7jHvrZQnD
+JbNR6iC8hZVdyR+EhCVBCyj
-----END CERTIFICATE-----
"""
_EXPECTED_UPDATE_ROOTS = {
    ("docker", "/"),
    ("github-actions", "/"),
    ("npm", "/"),
    ("uv", "/backend"),
    ("uv", "/tooling/quality"),
    ("gomod", "/tooling/actionlint"),
}


def test_dependency_proposals_are_paused_without_repository_merge_authority() -> None:
    document = _yaml_mapping(_repo_path(".github/dependabot.yml"))
    updates = cast(list[object], document["updates"])
    admitted = [cast(dict[str, object], update) for update in updates]

    assert len(admitted) == len(_EXPECTED_UPDATE_ROOTS)
    assert {
        (cast(str, update["package-ecosystem"]), cast(str, update["directory"]))
        for update in admitted
    } == _EXPECTED_UPDATE_ROOTS
    python_updates = [update for update in admitted if update["package-ecosystem"] == "uv"]
    assert {key: value for key, value in python_updates[0].items() if key != "directory"} == {
        key: value for key, value in python_updates[1].items() if key != "directory"
    }
    assert all(update["open-pull-requests-limit"] == 0 for update in admitted)
    assert all(
        cast(dict[str, object], update["cooldown"])["default-days"] == 7 for update in admitted
    )
    assert all(
        cast(dict[str, object], update["schedule"])["interval"] == "weekly" for update in admitted
    )
    assert all(
        cast(dict[str, object], update["schedule"])["timezone"] == "Europe/Berlin"
        for update in admitted
    )
    assert all(
        all(
            cast(dict[str, object], group)["update-types"] == ["minor", "patch"]
            for group in cast(dict[str, object], update["groups"]).values()
        )
        for update in admitted
    )
    assert all("target-branch" not in update for update in admitted)
    expected_ignores = {
        "docker": [
            {"dependency-name": "node", "versions": [">=25"]},
            {"dependency-name": "python", "versions": [">=3.14"]},
        ],
        "npm": [{"dependency-name": "@types/node", "versions": [">=25"]}],
    }
    for ecosystem, ignores in expected_ignores.items():
        update = next(item for item in admitted if item["package-ecosystem"] == ecosystem)
        assert update["ignore"] == ignores

    workflow_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(_repo_path(".github/workflows").glob("*.yml"))
    )
    assert all(
        forbidden not in workflow_text
        for forbidden in (
            "contents: write",
            "enablePullRequestAutoMerge",
            "gh pr merge",
            "mergePullRequest",
            "pull-requests: write",
        )
    )


def test_provider_workflow_reviews_dependency_diffs_with_an_immutable_action() -> None:
    document = _yaml_mapping(_repo_path(".github/workflows/python-persistence.yml"))
    jobs = cast(dict[str, object], document["jobs"])
    provider = cast(dict[str, object], jobs["provider-dependency-review"])
    steps = cast(list[object], provider["steps"])
    review = next(
        cast(dict[str, object], step)
        for step in steps
        if cast(dict[str, object], step).get("name") == "Review dependency changes"
    )

    assert review["uses"] == _DEPENDENCY_REVIEW_ACTION
    assert review["if"] == "github.event_name == 'pull_request'"
    assert cast(dict[str, object], review["with"])["fail-on-severity"] == "high"


def test_workflow_linters_are_exact_and_part_of_the_provider_quality_gate() -> None:
    dockerfile = _repo_path("Dockerfile.workflow-lint").read_text(encoding="utf-8")
    workflow = _yaml_mapping(_repo_path(".github/workflows/python-persistence.yml"))
    jobs = cast(dict[str, object], workflow["jobs"])
    quality = cast(dict[str, object], jobs["repository-quality"])
    steps = [cast(dict[str, object], step) for step in cast(list[object], quality["steps"])]
    commands = workflow_lint_commands(_repo_path("."))

    assert [line for line in dockerfile.splitlines() if line.startswith("FROM ")] == [
        "FROM docker.io/library/golang:1.27.5-alpine@"
        "sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS build",
        f"FROM {_ACTIONLINT_IMAGE}",
    ]
    assert "go test -mod=readonly ./..." in dockerfile
    assert "COPY --from=build /actionlint /usr/local/bin/actionlint" in dockerfile
    assert commands[-1].argv == (
        str(_repo_path("backend/.venv/bin/zizmor")),
        "--offline",
        "--persona",
        "pedantic",
        ".github",
        "fixtures/native-target-repository/.github",
        "fixtures/target-repository/.github",
    )
    assert (
        next(step for step in steps if step.get("name") == "Lint GitHub workflow contracts")["run"]
        == "backend/.venv/bin/python -m scripts.workflow_lint"
    )


def test_standalone_shell_lint_inventory_has_no_unowned_source() -> None:
    from scripts.workflow_lint import SHELL_SOURCES, shell_source_paths

    root = _repo_path(".")
    tracked = run_git(root, ("ls-files", "-z")).stdout
    assert set(shell_source_paths(root, tracked.rstrip("\0").split("\0"))) == {
        ".github/actions/secret-scan/install.sh",
        ".github/actions/secret-scan/run.sh",
        ".devcontainer/post-create.sh",
        ".githooks/pre-push",
        ".qodana/preflight.sh",
        "docker/development/secret-entrypoint.sh",
        "docker/runtime/assemble.sh",
        "docker/runtime/install.sh",
        "docker/runtime/security/build.sh",
    }
    assert SHELL_SOURCES == (
        (".github/actions/secret-scan/install.sh", "bash"),
        (".github/actions/secret-scan/run.sh", "bash"),
        (".devcontainer/post-create.sh", "bash"),
        (".githooks/pre-push", "sh"),
        (".qodana/preflight.sh", "sh"),
        ("docker/development/secret-entrypoint.sh", "sh"),
        ("docker/runtime/assemble.sh", "bash"),
        ("docker/runtime/install.sh", "sh"),
        ("docker/runtime/security/build.sh", "bash"),
    )


@pytest.mark.parametrize(
    ("dockerfile_path", "patch_copy"),
    [
        ("Dockerfile", "COPY patches ./patches"),
        ("frontend/Dockerfile.dev", "COPY --chown=node:node patches ./patches"),
        ("docker/ci/connected-browser.Dockerfile", "COPY patches ./patches"),
    ],
)
def test_ui_build_copies_dependency_patches_before_frozen_install(
    dockerfile_path: str,
    patch_copy: str,
) -> None:
    dockerfile = _repo_path(dockerfile_path).read_text(encoding="utf-8")
    workspace = _yaml_mapping(_repo_path("pnpm-workspace.yaml"))
    patches = cast(dict[str, object], workspace["patchedDependencies"])
    frozen_install = "pnpm install --frozen-lockfile"

    assert patches == {"minimatch@5.1.9": "patches/minimatch@5.1.9.patch"}
    assert all(_repo_path(cast(str, path)).is_file() for path in patches.values())
    assert dockerfile.index(patch_copy) < dockerfile.index(frozen_install)


def test_operator_ui_build_can_use_only_provider_supplied_node_proxy_settings() -> None:
    dockerfile = _repo_path("Dockerfile").read_text(encoding="utf-8")
    operator_stage, runtime_stages = dockerfile.split(
        "FROM python:3.13.18-slim-trixie@",
        maxsplit=1,
    )

    assert "NODE_USE_ENV_PROXY=1" in operator_stage
    assert "NODE_USE_ENV_PROXY" not in runtime_stages
    assert "HTTP_PROXY" not in dockerfile
    assert "HTTPS_PROXY" not in dockerfile


def test_image_keeps_the_license_texts_of_the_bundled_ui_next_to_the_notice() -> None:
    build = _repo_path("frontend/dev/production.vite.config.ts").read_text(encoding="utf-8")
    dockerfile = _repo_path("Dockerfile").read_text(encoding="utf-8").replace(" \\\n   ", "")
    destination = "/application-layer/usr/share/licenses/ci-coordinator/"

    assert 'license: { fileName: "assets/third-party-licenses.json" }' in build
    assert f"COPY LICENSE NOTICE frontend/src/assets/fonts/OFL.txt {destination}\n" in dockerfile
    assert (
        "COPY --from=operator-ui /workspace/frontend/dist/assets/third-party-licenses.json "
        f"{destination}\n"
    ) in dockerfile


def test_image_build_executes_the_build_identity_renderer_once() -> None:
    dockerfile = _repo_path("Dockerfile").read_text(encoding="utf-8")

    assert "python -m ci_coordinator.runtime_settings.build_identity" not in dockerfile
    assert "from ci_coordinator.runtime_settings.build_identity import main; main()" in dockerfile


@pytest.mark.parametrize(
    "path", ["Dockerfile", "frontend/Dockerfile.dev", "docker/ci/connected-browser.Dockerfile"]
)
def test_node_recipes_require_bundled_carrier_and_fresh_corepack_home(path: str) -> None:
    source = _repo_path(path).read_text(encoding="utf-8")
    spec = json.loads(_repo_path("package.json").read_text(encoding="utf-8"))["packageManager"]
    assert spec == (
        "pnpm@12.10.1+sha512."
        "ba40a37eb1a370d60fea8c4cf1d364c13bcccef518e98ad2bcee954f539d38da37458"
        "e58261a3fa55e06523450ea0ffff9f497b135be41f2c15c1642bacace6c"
    )
    guards = (
        'test "$(node --version)" = v24.21.0',
        'test "$(corepack --version)" = 0.36.0',
        'mkdir "$COREPACK_HOME"',
        "corepack enable",
        f"corepack prepare {spec} --activate",
        "pnpm install --frozen-lockfile",
    )
    positions = [source.index(guard) for guard in guards]
    assert positions == sorted(positions)
    assert "npm install --global" not in source
    assert 'rm -rf "$COREPACK_HOME"' not in source
    assert 'mkdir -p "$COREPACK_HOME"' not in source
    assert not any("target=/opt/corepack" in line for line in source.splitlines())


def _image_verifier(*names: str) -> dict[str, object]:
    """Load the named functions and constants without running the image checks."""
    source = ast.parse(_repo_path("docker/runtime/verify.py").read_text(encoding="utf-8"))
    selected: list[ast.stmt] = [
        node
        for node in source.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        or (isinstance(node, ast.FunctionDef) and node.name in names)
        or (isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) in names)
    ]
    namespace: dict[str, object] = {}
    exec(compile(ast.Module(selected, []), "verify.py", "exec"), namespace)  # noqa: S102 - owned image witness
    return namespace


def _image_check(marker: str) -> CodeType:
    """Compile the only top-level statement of the image checks that contains the marker."""
    source = ast.parse(_repo_path("docker/runtime/verify.py").read_text(encoding="utf-8"))
    selected: list[ast.stmt] = [
        node
        for node in source.body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and marker in ast.unparse(node)
    ]
    assert len(selected) == 1, marker
    return compile(ast.Module(selected, []), "verify.py", "exec")


def test_image_build_compiles_the_interpreter_library_and_the_application() -> None:
    dockerfile = _repo_path("Dockerfile").read_text(encoding="utf-8")
    assembly = _repo_path("docker/runtime/assemble.sh").read_text(encoding="utf-8")
    application = (
        "RUN .venv/bin/python -I -B -m compileall -f --invalidation-mode checked-hash -q \\\n"
        "    /app/backend/src/ci_coordinator\n"
    )
    library = (
        "chroot /runtime /usr/local/bin/python3.13 -I -B -m compileall -f \\\n"
        "    --invalidation-mode checked-hash -q /usr/local/lib/python3.13\n"
    )

    # Both run after the last change of the sources that they compile.
    assert (
        dockerfile.index("runtime_settings/resources/build-identity.v1.json")
        < dockerfile.index(application)
        < dockerfile.index("RUN .venv/bin/python -I -B /tmp/application_layer.py")
    )
    assert assembly.index("cp -a /repairs/stdlib/.") < assembly.index(library)


@pytest.mark.parametrize("path", ["Dockerfile", "docker/runtime/assemble.sh"])
def test_image_build_replaces_timestamp_bytecode_with_checked_hash_bytecode(
    tmp_path: Path, path: str
) -> None:
    recipe = _repo_path(path).read_text(encoding="utf-8").replace("\\\n", "")
    compile_command = re.search(r"-m compileall (.+) /\S+$", recipe, re.MULTILINE)
    assert compile_command is not None
    source = tmp_path / "probe.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    bytecode = Path(importlib.util.cache_from_source(str(source)))
    py_compile.compile(
        str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP
    )
    assert bytecode.read_bytes()[4:8] == (0).to_bytes(4, "little")

    result = spawn(
        sys.executable,
        ("-I", "-B", "-m", "compileall", *compile_command[1].split(), str(tmp_path)),
        cwd=tmp_path,
        timeout_seconds=30,
        max_buffer=4096,
    )

    assert (result.status, result.stdout) == (0, ""), result
    assert bytecode.read_bytes()[4:8] == (3).to_bytes(4, "little")


def test_image_verifier_names_owned_modules_without_bytecode(tmp_path: Path) -> None:
    verifier = _image_verifier("uncompiled_modules")
    find = cast(Callable[[list[object]], list[str]], verifier["uncompiled_modules"])
    source = tmp_path / "probe.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    modules: list[object] = [None, sys]
    for name in ("ci_coordinator.probe", "json.probe", "foreign.probe"):
        spec = importlib.util.spec_from_file_location(name, source)
        assert spec is not None
        modules.append(importlib.util.module_from_spec(spec))

    assert find(modules) == ["ci_coordinator.probe", "json.probe"]
    py_compile.compile(str(source), doraise=True)
    assert find(modules) == []


def test_image_check_rejects_an_imported_module_without_bytecode() -> None:
    check = _image_check("uncompiled_modules(")
    observed: list[object] = []

    def complete(modules: tuple[object, ...]) -> list[str]:
        observed.extend(modules)
        return []

    exec(check, {"sys": sys, "uncompiled_modules": complete})  # noqa: S102 - owned image witness
    assert sys in observed
    with pytest.raises(AssertionError):
        exec(check, {"sys": sys, "uncompiled_modules": lambda _: ["json"]})  # noqa: S102 - owned image witness


def _distrusted_roots() -> Callable[[bytes], list[str]]:
    verifier = _image_verifier("DISTRUSTED_ROOT_KEYS", "distrusted_roots")
    return cast(Callable[[bytes], list[str]], verifier["distrusted_roots"])


def test_image_verifier_finds_every_named_zlib_copy_once(tmp_path: Path) -> None:
    verifier = _image_verifier("ZLIB_ROOTS", "zlib_libraries")
    find = cast(Callable[[list[Path]], list[Path]], verifier["zlib_libraries"])
    root = tmp_path.resolve()
    libraries = root / "usr/lib"
    libraries64 = root / "usr/lib64"
    for name in ("libz.so.1.3.1", "nested/libz.so", "nested/libz-0a1b2c3d.so.1.3", "libzstd.so.1"):
        (libraries / name).parent.mkdir(parents=True, exist_ok=True)
        (libraries / name).write_bytes(b"")
    (libraries / "libz.so.1").symlink_to("libz.so.1.3.1")
    (root / "lib").symlink_to("usr/lib")
    libraries64.mkdir()
    (libraries64 / "libz.so").write_bytes(b"")

    assert find([root / "lib", libraries, libraries64]) == [
        libraries / "libz.so.1.3.1",
        libraries / "nested/libz-0a1b2c3d.so.1.3",
        libraries / "nested/libz.so",
        libraries64 / "libz.so",
    ]
    assert {"/usr/lib", "/usr/lib64", "/usr/local"} <= set(
        cast(tuple[str, ...], verifier["ZLIB_ROOTS"])
    )


def _unrelated_root() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unrelated root")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def test_runtime_image_rejects_a_trust_store_with_a_distrusted_root() -> None:
    distrusted_roots = _distrusted_roots()
    unrelated = _unrelated_root()

    assert distrusted_roots(unrelated) == []
    assert distrusted_roots(unrelated + _DISTRUSTED_ROOT) == distrusted_roots(_DISTRUSTED_ROOT)
    assert len(distrusted_roots(_DISTRUSTED_ROOT)) == 1


def test_image_verifier_pins_the_key_of_every_distrusted_root() -> None:
    names = ("DISTRUSTED_ROOT_KEYS",)

    assert _image_verifier(*names)[names[0]] == {
        # emSign Root CS CA - G3, emSign ECC Root CA - G3, AAA Certificate Services
        # and emSign Root TLS CA - G3.
        "0a6c2b2ca5b364207954171987ac9d2178561569d8205457e77ca90c32ede282",
        "8d417db2dd8bf5e3084d1e3f196d583849d81bdd4c00c70b9d39369e96b8c782",
        "bd153ed7b0434f6886b17bce8bbe84ed340c7132d702a8f4fa318f756ecbd6f3",
        "c619e4780ed8e0abeda24ad732567de4383a7ea941338f6d1a7d1b49ac792fe9",
    }


@pytest.mark.parametrize(
    "location",
    [
        None,
        "etc/ssl/certs/ca-certificates.crt",
        "etc/ssl/certs/root.pem",
        "usr/share/ca-certificates/mozilla/root.crt",
    ],
)
def test_image_check_rejects_a_distrusted_root_in_every_trust_location(
    tmp_path: Path, location: str | None
) -> None:
    check = _image_check("distrusted_roots(")
    unrelated = _unrelated_root()
    for store in (
        "etc/ssl/certs/ca-certificates.crt",
        "etc/ssl/certs/root.pem",
        "usr/share/ca-certificates/mozilla/root.crt",
    ):
        path = tmp_path / store
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(unrelated + (_DISTRUSTED_ROOT if store == location else b""))
    namespace = _image_verifier("DISTRUSTED_ROOT_KEYS", "distrusted_roots") | {
        "Path": lambda name: tmp_path / name.removeprefix("/"),
        "os": SimpleNamespace(environ={"SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt"}),
    }

    if location is None:
        exec(check, namespace)  # noqa: S102 - owned image witness
    else:
        with pytest.raises(AssertionError) as rejection:
            exec(check, namespace)  # noqa: S102 - owned image witness
        assert rejection.value.args == (tmp_path / location,)


def test_runtime_packages_come_from_a_snapshot_without_the_distrusted_root() -> None:
    configuration = _repo_path("docker/runtime/ubuntu-snapshot.conf").read_text(encoding="utf-8")
    snapshot = re.search(r'^APT::Snapshot "(\d{8}T\d{6}Z)";$', configuration, re.MULTILINE)
    install = _repo_path("docker/runtime/install.sh").read_text(encoding="utf-8")

    assert snapshot is not None
    # This snapshot already contains ca-certificates 20261130ubuntu0.26.04.1.
    assert snapshot.group(1) >= "20261201T000000Z"
    assert (
        install.index("apt-get update\n")
        < install.index("apt-get dist-upgrade --yes")
        < install.index("apt-get install --yes")
    )


def test_exact_distribution_packages_resolve_from_a_dated_archive() -> None:
    tracked = run_git(_repo_path("."), ("ls-files", "-z")).stdout.rstrip("\0").split("\0")
    sources = {
        name: _repo_path(name).read_text(encoding="utf-8")
        for name in tracked
        if is_dockerfile(name)
    }

    assert "libnss3-tools=2:3.110-1+deb13u4" in sources["docker/ci/connected-browser.Dockerfile"]
    assert {name: pins for name, text in sources.items() if (pins := _undated_pins(text))} == {}


@pytest.mark.parametrize(
    ("stages", "expected"),
    [
        (("DATED", "PIN"), []),
        (("PIN",), ["tool=1.2-3"]),
        (("PIN", "DATED"), ["tool=1.2-3"]),
        (("LIVE", "PIN"), ["tool=1.2-3"]),
        (("DATED", "FROM other", "PIN"), ["tool=1.2-3"]),
        (("FROM other", "UNPINNED"), []),
        (("MOUNTED",), []),
    ],
)
def test_undated_package_pin_detection_distinguishes_stage_and_order(
    stages: tuple[str, ...], expected: list[str]
) -> None:
    lines = {
        "DATED": "RUN echo 'http://snapshot.debian.org/archive/debian/20261012T000000Z' > list",
        "LIVE": "RUN echo 'http://deb.debian.org/debian' > list",
        "PIN": "RUN apt-get update \\\n    && apt-get install --yes tool=1.2-3 other",
        "UNPINNED": "RUN apt-get install --yes tool && KEY=value pip install tool==1.2",
        "MOUNTED": "RUN --mount=type=cache,target=/var/cache/apt pip install tool==1.2",
    }

    assert _undated_pins("\n".join(("FROM base", *(lines.get(x, x) for x in stages)))) == expected


@pytest.mark.parametrize(
    "command",
    [
        "set -eux; apt-get update; apt-get install --yes tool=1.2-3",
        "DEBIAN_FRONTEND=noninteractive apt-get install --yes tool=1.2-3",
        "--mount=type=cache,target=/var/cache/apt apt-get install --yes tool=1.2-3",
        "if test -d /opt; then /usr/bin/apt-get -qq install tool=1.2-3; fi",
        "(apt-get install --yes 'tool=1.2-3')",
        "apt install --yes tool=1.2-3",
        "apt-get install --yes tool=1.2-3 install",
        "sh -c 'apt-get update && apt-get install --yes tool=1.2-3'",
        '["apt-get","install","--yes","tool=1.2-3"]',
        "apt-get install --yes tool=1.2-3 && echo http://snapshot.debian.org/archive/debian/20261012T000000Z",
    ],
)
def test_undated_package_pin_detection_covers_command_forms(command: str) -> None:
    dated = "RUN echo http://snapshot.debian.org/archive/debian/20261012T000000Z > list"

    assert _undated_pins(f"FROM base\nRUN {command}") == ["tool=1.2-3"]
    assert _undated_pins(f"FROM base\n{dated}\nRUN {command}") == []


def _undated_pins(dockerfile: str) -> list[str]:
    """Return exact apt pins whose stage has not itself selected a dated archive before them.

    Live mirrors keep only the newest version, so an exact pin on them expires.
    """
    dated = False
    pins = []
    for _line, instruction, argument in _instructions(dockerfile):
        if instruction == "FROM":
            dated = False
        elif instruction == "RUN":
            # Quotes and brackets must not hide a nested `sh -c`, subshell or exec-form command.
            plain = re.sub(r"[\[\](),]", " ", re.sub(r"[\"']", "", argument))
            for command in re.split(r"[;&|]", plain):
                install = _APT_INSTALL.search(command)
                if install and not dated:
                    words = install[1].split()
                    pins += [word for word in words if "=" in word and not word.startswith("-")]
                dated = dated or _DATED_ARCHIVE.search(command) is not None
    return pins


def _yaml_mapping(path: Path) -> dict[str, object]:
    value = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    assert type(value) is dict
    return cast(dict[str, object], value)


def _repo_path(relative: str) -> Path:
    return Path(__file__).resolve().parents[4] / relative

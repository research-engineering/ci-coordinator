from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from copy import deepcopy
from pathlib import Path

import pytest
from scripts.ci_utility_inventory import go_modules
from scripts.self_ci_generate import SelfCiArtifacts, render_self_ci

MUTATION_DIR = Path(__file__).resolve().parents[1] / "mutation"
sys.path.insert(0, str(MUTATION_DIR))


@pytest.fixture(scope="module", autouse=True)
def unmeasured_child_processes() -> Iterator[None]:
    """Keep the children of tooling tests out of subprocess coverage.

    Many of these tests stop a Python child on purpose. A measured child writes its data
    file while it exits, so a signal at that moment leaves a damaged file behind. The few
    children that load package code only repeat what the measured backend tests cover.
    """
    with pytest.MonkeyPatch.context() as environment:
        environment.delenv("COVERAGE_PROCESS_CONFIG", raising=False)
        yield


@pytest.fixture(scope="session")
def self_ci_artifacts_factory() -> Callable[[], SelfCiArtifacts]:
    root = Path(__file__).resolve().parents[2]
    baseline = render_self_ci(root)

    def fresh() -> SelfCiArtifacts:
        baseline.assert_inputs_current(root)
        go_modules(root, tuple(path for path, _mode in baseline.responsibility.path_inventory))
        return deepcopy(baseline)

    return fresh


@pytest.fixture
def self_ci_artifacts(
    self_ci_artifacts_factory: Callable[[], SelfCiArtifacts],
) -> SelfCiArtifacts:
    return self_ci_artifacts_factory()

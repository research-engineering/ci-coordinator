from __future__ import annotations

import json
from importlib.metadata import PackagePath
from pathlib import Path

import pytest
from scripts import python_package_witness as witness
from scripts.bounded_process import CommandResult
from scripts.package_resource_inspection import _admit_typing_marker
from scripts.python_package_witness import PackageWitnessError, _inspection_payload

_VALID_INSPECTION = {
    "capacityQualificationResourceCount": 1,
    "ciEconomicsResourceCount": 1,
    "consumerContractLabResourceCount": 2,
    "githubIngestionResourceCount": 1,
    "operatorUiNestedAssetCount": 1,
    "persistenceResourceCount": 3,
    "productionAdmissionResourceCount": 1,
    "resourceCount": 8,
    "runtimeSettingsResourceCount": 4,
    "sitePackages": "/isolated/site-packages",
    "targetArtifactsResourceCount": 7,
}


def test_package_inspection_accepts_complete_exact_resource_inventory() -> None:
    counts = {key: value for key, value in _VALID_INSPECTION.items() if key != "sitePackages"}
    assert _inspection_payload(json.dumps(_VALID_INSPECTION)) == (
        "/isolated/site-packages",
        counts,
    )


def test_package_inspection_requires_the_typing_marker() -> None:
    module, marker = (PackagePath(f"ci_coordinator/{name}") for name in ("__init__.py", "py.typed"))
    _admit_typing_marker((module, marker))
    with pytest.raises(RuntimeError, match="omitted the Python typing marker"):
        _admit_typing_marker((module, PackagePath("ci_coordinator/api/py.typed")))


def test_package_report_repeats_the_inspected_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "backend").mkdir()
    responses = {
        "package_resource_inspection.py": _VALID_INSPECTION,
        "package_public_api_inspection.py": {"publicSymbolCount": 17},
    }

    def run(arguments: tuple[str, ...], **_options: object) -> CommandResult:
        if arguments[0] == "uv":
            for name in ("package.whl", "package.tar.gz"):
                (Path(arguments[-1]) / name).touch()
        for name, response in responses.items():
            if any(argument.endswith(name) for argument in arguments):
                return CommandResult(0, json.dumps(response), "")
        return CommandResult(0, str(tmp_path), "")

    monkeypatch.setattr(witness, "_run", run)
    arguments = ["witness", str(tmp_path), str(tmp_path / "backend"), str(tmp_path / "python")]
    monkeypatch.setattr("sys.argv", arguments)

    assert witness.main() == 0

    counts = {key: value for key, value in _VALID_INSPECTION.items() if key != "sitePackages"}
    assert json.loads(capsys.readouterr().out) == {
        "artifact": "package.whl",
        "publicSymbolCount": 17,
        **counts,
    }


@pytest.mark.parametrize(
    ("field", "replacement"),
    (
        ("capacityQualificationResourceCount", None),
        ("capacityQualificationResourceCount", 0),
        ("ciEconomicsResourceCount", None),
        ("ciEconomicsResourceCount", 0),
        ("unexpectedField", 1),
    ),
)
def test_package_inspection_rejects_missing_or_inexact_owned_resource_count(
    field: str,
    replacement: int | None,
) -> None:
    payload = dict(_VALID_INSPECTION)
    if replacement is None:
        del payload[field]
    else:
        payload[field] = replacement

    with pytest.raises(PackageWitnessError, match="invalid result"):
        _inspection_payload(json.dumps(payload))

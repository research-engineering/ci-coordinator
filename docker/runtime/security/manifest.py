from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TypedDict


class _UpstreamRepair(TypedDict):
    cve: str
    upstreamCommit: str


class _ModuleRepair(TypedDict):
    module: str
    installedSha256: str
    patchSha256: str
    sourceSha256: str
    repairs: list[_UpstreamRepair]


class _StdlibRepairs(TypedDict):
    pythonVersion: str
    modules: list[_ModuleRepair]


class _RepairRecord(TypedDict):
    component: str
    version: str
    cve: str
    path: str
    patchSha256: str
    installedSha256: str
    upstreamCommits: list[str]
    sourceModuleSha256: str


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


root = Path("/runtime")
stdlib: _StdlibRepairs = json.loads(Path("/security/stdlib-backports.json").read_bytes())
records: list[_RepairRecord] = []
for module in stdlib["modules"]:
    for cve in sorted({repair["cve"] for repair in module["repairs"]}):
        path = "/usr/local/lib/python3.13/" + module["module"]
        if sha256(root / path.lstrip("/")) != module["installedSha256"]:
            raise ValueError(f"Unexpected installed repair: {path}")
        records.append(
            {
                "component": "python",
                "version": stdlib["pythonVersion"],
                "cve": cve,
                "upstreamCommits": [
                    repair["upstreamCommit"] for repair in module["repairs"] if repair["cve"] == cve
                ],
                "path": path,
                "patchSha256": module["patchSha256"],
                "sourceModuleSha256": module["sourceSha256"],
                "installedSha256": module["installedSha256"],
            }
        )
manifest = {
    "schemaVersion": 1,
    "origin": "ci-coordinator-upstream-backports",
    "repairs": records,
    "nonClaims": [
        "Not an unchanged vendor package, vendor signature, VEX or release admission.",
        "Original upstream versions are retained so advisory matches remain visible.",
    ],
}
destination = root / "usr/share/ci-coordinator/security-repairs.json"
destination.write_text(json.dumps(manifest, indent=2) + "\n")

"""Evaluate static GitHub Actions job conditions against one modelled run state."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable, Mapping
from typing import Any

_STATUS_FUNCTION = re.compile(r"\b(?:always|cancelled|failure|success)\(\)")

# The conditions use only operators, property access and calls that JavaScript shares with
# GitHub expressions. A condition without a status function has an implicit success().
_EVALUATE = r"""
const { conditions, cancelled, needs } = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const functions = {
  always: () => true,
  cancelled: () => cancelled,
  contains: (values, item) => values.includes(item),
  fromJSON: JSON.parse,
  success: () => !cancelled && Object.values(needs).every(({ result }) => result === "success"),
};
const results = Object.entries(conditions).map(([jobId, expression]) => [
  jobId,
  Boolean(new Function(...Object.keys(functions), "needs", `return (${expression});`)(
    ...Object.values(functions),
    needs,
  )),
]);
process.stdout.write(JSON.stringify(Object.fromEntries(results)));
"""


def evaluate_job_conditions(
    jobs: Mapping[str, Any],
    job_ids: Iterable[str],
    *,
    cancelled: bool,
    plan_result: str,
    plan_outputs: Mapping[str, str] | None = None,
) -> dict[str, bool]:
    """Return which jobs start, or keep running, when every other dependency succeeded."""

    conditions: dict[str, str] = {}
    for job_id in job_ids:
        condition = str(jobs[job_id]["if"]).strip()
        assert condition.startswith("${{") and condition.endswith("}}")
        expression = condition.removeprefix("${{").removesuffix("}}")
        if _STATUS_FUNCTION.search(expression) is None:
            expression = f"success() && ({expression})"
        conditions[job_id] = expression
    needs: dict[str, object] = {job_id: {"result": "success", "outputs": {}} for job_id in jobs}
    needs["plan"] = {"result": plan_result, "outputs": dict(plan_outputs or {})}
    completed = subprocess.run(
        ["node", "-e", _EVALUATE],
        input=json.dumps({"conditions": conditions, "cancelled": cancelled, "needs": needs}),
        check=True,
        text=True,
        capture_output=True,
        timeout=10,
    )
    results = json.loads(completed.stdout)
    assert type(results) is dict and results.keys() == conditions.keys()
    return results

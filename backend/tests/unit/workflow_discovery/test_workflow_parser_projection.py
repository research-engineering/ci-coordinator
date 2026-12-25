from __future__ import annotations

import json
from textwrap import indent

import pytest

from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.workflow_discovery.evidence import Unknown, YamlLocation
from ci_coordinator.workflow_discovery.parser import parse_workflow
from ci_coordinator.workflow_discovery.source import WorkflowSource, git_blob_sha1
from ci_coordinator.workflow_discovery.summary import ParsedWorkflow

SCOPE = RepositoryScope(7, 11)
REVISION = "a" * 40


def _document(
    *,
    trigger: str = "push",
    root_extra: str = "",
    job_body: str = "name: Full CI\nruns-on: ubuntu-latest\nsteps: []\n",
) -> str:
    return f"name: CI\non: {trigger}\n{root_extra}jobs:\n  test:\n{indent(job_body, '    ')}"


def test_rich_static_workflow_projects_declared_syntax_without_runtime_claims() -> None:
    parsed = _parse(
        """\
name: Rich CI
on: [push, pull_request, push]
permissions: read-all
concurrency:
  group: repository-ci
  cancel-in-progress: true
jobs:
  test:
    name: Matrix tests
    needs: [lint, build, lint]
    runs-on: [self-hosted, linux]
    permissions:
      contents: read
      id-token: write
    environment:
      name: staging
    services:
      postgres:
        image: postgres:18.6
    timeout-minutes: 20
    concurrency: matrix-tests
    strategy:
      matrix:
        python: ["3.13", "3.14"]
        debug: [true, false]
    if: success()
    env:
      TOKEN: ${{ secrets.API_TOKEN }}
    steps:
      - name: Checkout
        uses: actions/checkout@v4
        if: always()
      - run: echo omitted-script-body
"""
    )

    summary = parsed.summary
    job = summary.jobs[0]
    assert summary.triggers == ("pull_request", "push")
    assert summary.permissions is not None
    assert (summary.permissions.kind, summary.permissions.all_level) == ("all", "read-all")
    assert summary.concurrency is not None
    assert (summary.concurrency.group, summary.concurrency.cancel_in_progress) == (
        "repository-ci",
        True,
    )
    assert summary.static_secret_names == ("API_TOKEN",)
    assert job.needs == ("build", "lint")
    assert job.runs_on == ("linux", "self-hosted")
    assert job.environment == "staging"
    assert job.service_ids == ("postgres",)
    assert job.timeout_minutes == 20
    assert job.matrix is not None
    assert tuple(item.name for item in job.matrix) == ("debug", "python")
    assert job.provider_signal_name is None
    assert job.steps is not None
    assert job.steps[0].uses == "actions/checkout@v4"
    assert "omitted-script-body" not in repr(parsed)
    assert _reason(parsed, "job.provider_signal_name") == (
        "explicit_non_matrix_native_job_name_not_proven"
    )


def test_core_schema_scalars_and_separating_tabs_keep_their_declared_meaning() -> None:
    parsed = _parse(
        _document(
            root_extra="env:\n  API_VERSION: 2022-11-28\n",
            job_body=(
                "name: Full\tCI\t# aggregate\nruns-on:\tubuntu-latest\n"
                "strategy:\n  matrix:\n    api: [2022-11-28, 1_000, 0b11, 0o17, 1e3, ~, true]\n"
            ),
        )
    )

    job = parsed.summary.jobs[0]
    assert (job.name, job.runs_on) == ("Full\tCI", ("ubuntu-latest",))
    assert job.matrix is not None
    assert job.matrix[0].values == ("2022-11-28", "1_000", "0b11", 15, 1000.0, None, True)


@pytest.mark.parametrize(
    ("document", "field", "reason"),
    [
        (_document(trigger="[push, 7]"), "workflow.triggers", "unsupported_trigger_syntax"),
        (_document(trigger="[]"), "workflow.triggers", "dynamic_or_empty_trigger"),
        (
            _document(trigger='"${{ inputs.event }}"'),
            "workflow.triggers",
            "dynamic_or_empty_trigger",
        ),
        (
            _document(root_extra="permissions: admin\n"),
            "workflow.permissions.declared",
            "unsupported_permissions_syntax",
        ),
        (
            _document(root_extra='permissions:\n  contents: "${{ inputs.level }}"\n'),
            "workflow.permissions.declared",
            "dynamic_or_unsupported_permission",
        ),
        (
            _document(root_extra='concurrency: "${{ github.ref }}"\n'),
            "workflow.concurrency",
            "dynamic_concurrency",
        ),
        (
            _document(root_extra='concurrency:\n  group: ci\n  cancel-in-progress: "yes"\n'),
            "workflow.concurrency",
            "dynamic_or_unsupported_concurrency",
        ),
        (
            _document(job_body='name: "${{ matrix.name }}"\nruns-on: ubuntu-latest\n'),
            "job.name",
            "dynamic_or_unsupported_job_name",
        ),
        (
            _document(job_body="name: Full CI\nneeds: {build: true}\nruns-on: ubuntu-latest\n"),
            "job.needs",
            "unsupported_sequence_syntax",
        ),
        (
            _document(job_body='name: Full CI\nruns-on: "${{ inputs.runner }}"\n'),
            "job.runs_on.declared",
            "dynamic_sequence_value",
        ),
        (
            _document(job_body='name: Full CI\nuses: "${{ inputs.workflow }}"\n'),
            "job.uses",
            "dynamic_or_unsupported_job_call",
        ),
        (
            _document(job_body="name: Full CI\nuses: {workflow: invalid}\n"),
            "job.uses",
            "dynamic_or_unsupported_job_call",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\npermissions: execute\n"),
            "job.permissions.declared",
            "unsupported_permissions_syntax",
        ),
        (
            _document(
                job_body=(
                    "name: Full CI\nruns-on: ubuntu-latest\n"
                    'environment: "${{ inputs.environment }}"\n'
                )
            ),
            "job.environment.declared",
            "dynamic_or_unsupported_environment",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\nservices: [postgres]\n"),
            "job.service_ids",
            "unsupported_services_syntax",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\ntimeout-minutes: 0\n"),
            "job.timeout_minutes",
            "dynamic_or_invalid_timeout",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\nstrategy: dynamic\n"),
            "job.matrix",
            "unsupported_strategy_syntax",
        ),
        (
            _document(
                job_body=(
                    "name: Full CI\nruns-on: ubuntu-latest\n"
                    "strategy:\n  matrix:\n    include: [{python: '3.14'}]\n"
                )
            ),
            "job.matrix",
            "matrix_include_exclude_or_expression_not_projected",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\nif: {always: true}\n"),
            "job.condition.syntax",
            "unsupported_condition_syntax",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\nsteps: {run: pytest}\n"),
            "job.step_run_presence",
            "unsupported_steps_syntax",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\nsteps: [pytest]\n"),
            "job.step_uses",
            "unsupported_step_syntax",
        ),
        (
            _document(
                job_body=("name: Full CI\nruns-on: ubuntu-latest\nsteps:\n  - name: {value: bad}\n")
            ),
            "job.step_run_presence",
            "unsupported_step_name",
        ),
        (
            _document(
                job_body=("name: Full CI\nruns-on: ubuntu-latest\nsteps:\n  - uses: {value: bad}\n")
            ),
            "job.step_run_presence",
            "unsupported_step_uses",
        ),
        (
            _document(job_body="name: Full CI\nruns-on: ubuntu-latest\nsteps:\n  - if: [always]\n"),
            "job.step_run_presence",
            "unsupported_step_condition",
        ),
        (
            _document(
                job_body=(
                    "name: Full CI\nruns-on: ubuntu-latest\nsteps:\n"
                    '  - uses: "${{ inputs.action }}"\n'
                )
            ),
            "job.step_uses",
            "dynamic_step_uses",
        ),
        (
            _document(
                job_body=(
                    "name: Full CI\n"
                    "uses: example/repo/.github/workflows/ci.yml@main\n"
                    "secrets: inherit\n"
                )
            ),
            "job.secrets.static_names",
            "dynamic_or_inherited_secret_names",
        ),
        (
            _document(
                job_body=(
                    "name: Full CI\nruns-on: ubuntu-latest\nenv:\n"
                    '  TOKEN: "${{ secrets[inputs.name] }}"\n'
                )
            ),
            "job.secrets.static_names",
            "dynamic_or_inherited_secret_names",
        ),
    ],
)
def test_unsupported_or_dynamic_syntax_closes_as_typed_unknown(
    document: str,
    field: str,
    reason: str,
) -> None:
    parsed = _parse(document)

    assert _reason(parsed, field) == reason


@pytest.mark.parametrize("name", ["", " ", "Full CI ", " Full CI", "Full CI\n"])
def test_declared_names_keep_whitespace_and_empty_text(name: str) -> None:
    quoted = json.dumps(name)
    parsed = _parse(
        _document(
            job_body=f"name: {quoted}\nruns-on: ubuntu-latest\nsteps:\n  - name: {quoted}\n"
        ).replace("name: CI\n", f"name: {quoted}\n", 1)
    )

    job = parsed.summary.jobs[0]
    assert job.steps is not None
    assert (parsed.summary.name, job.name, job.steps[0].name) == (name, name, name)
    assert {fact.value for fact in parsed.facts if fact.field.endswith(".name")} == {name}
    # How the provider displays such a name is not proven, so it identifies no check.
    assert job.provider_signal_name is None
    assert _reason(parsed, "job.provider_signal_name") == (
        "explicit_non_matrix_native_job_name_not_proven"
    )


@pytest.mark.parametrize(
    ("job_body", "field", "reason"),
    [
        ("runs-on: ''\n", "job.runs_on.declared", "dynamic_sequence_value"),
        ("environment: ''\n", "job.environment.declared", "dynamic_or_unsupported_environment"),
        ("concurrency: ''\n", "job.concurrency", "dynamic_or_unsupported_concurrency"),
        ("uses: ''\n", "job.uses", "dynamic_or_unsupported_job_call"),
        ("steps: [{uses: ''}]\n", "job.step_uses", "unsupported_step_uses"),
        ("services: {'': {}}\n", "job.service_ids", "unsupported_services_syntax"),
        (
            "permissions: {' contents': read}\n",
            "job.permissions.declared",
            "dynamic_or_unsupported_permission",
        ),
        ("strategy: {matrix: {os: []}}\n", "job.matrix", "unsupported_matrix_dimension"),
        ("strategy: {matrix: {' os': [a]}}\n", "job.matrix", "unsupported_matrix_dimension"),
        (
            f"strategy: {{matrix: {{os: {list(range(257))}}}}}\n",
            "job.matrix",
            "unsupported_matrix_dimension",
        ),
        ("timeout-minutes: 2147483648\n", "job.timeout_minutes", "dynamic_or_invalid_timeout"),
        ("timeout-minutes: .inf\n", "job.timeout_minutes", "dynamic_or_invalid_timeout"),
        ("runs-on: 1234567890123456789\n", "job.runs_on.declared", "unsupported_sequence_syntax"),
        (
            "strategy: {matrix: {chat: [1, 1234567890123456789]}}\n",
            "job.matrix",
            "dynamic_or_structured_matrix_value",
        ),
    ],
)
def test_an_unsupported_declared_value_stays_one_field_unknown(
    job_body: str, field: str, reason: str
) -> None:
    parsed = _parse(_document(job_body=job_body))

    assert _reason(parsed, field) == reason
    assert [item.provenance.location.line for item in parsed.unknowns if item.field == field] == [5]


@pytest.mark.parametrize(
    ("number", "retained"),
    [
        ("9007199254740991", 9_007_199_254_740_991),
        ("-9007199254740991", -9_007_199_254_740_991),
        ("0x1fffffffffffff", 9_007_199_254_740_991),
        ("9007199254740992", None),
        ("-1234567890123456789", None),
        ("0xffffffffffffffff", None),
        pytest.param("9" * 5_000, None, id="beyond-integer-conversion"),
        ("1e16", None),
        ("1e400", None),
        (".inf", None),
        ("-.INF", None),
        (".nan", None),
    ],
)
def test_a_number_outside_the_retained_range_affects_only_its_own_predicate(
    number: str, retained: int | None
) -> None:
    parsed = _parse(
        _document(
            root_extra=f"env: {{CHAT: {number}}}\n",
            job_body=(
                "name: Full CI\nruns-on: ubuntu-latest\n"
                f"env: {{CHAT: {number}, TOKEN: '${{{{ secrets.API_TOKEN }}}}'}}\n"
                f"steps: [{{uses: example/notify@v1, with: {{chat: {number}}}}}]\n"
                f"strategy: {{matrix: {{chat: [{number}]}}}}\n"
            ),
        )
    )

    job = parsed.summary.jobs[0]
    assert (job.name, job.static_secret_names) == ("Full CI", ("API_TOKEN",))
    assert job.steps is not None
    assert [step.uses for step in job.steps] == ["example/notify@v1"]
    if retained is None:
        assert job.matrix is None
        assert _reason(parsed, "job.matrix") == "dynamic_or_structured_matrix_value"
    else:
        assert job.matrix is not None
        assert job.matrix[0].values == (retained,)


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        ("", None),
        ("container: node:24\n", "node:24"),
        ("container:\n  image: node:24\n  env: {CI: 1}\n", "node:24"),
        ("container: ${{ matrix.image }}\n", Unknown),
        ("container:\n  image: ${{ matrix.image }}\n", Unknown),
        ("container: {options: --privileged}\n", Unknown),
        ("container: ''\n", Unknown),
        ("container: [node:24]\n", Unknown),
    ],
)
def test_job_container_is_proven_or_explicitly_unknown(
    declaration: str,
    expected: str | type[Unknown] | None,
) -> None:
    parsed = _parse(_document(job_body=f"runs-on: ubuntu-latest\n{declaration}"))

    if expected is Unknown:
        assert _reason(parsed, "job.container") == "dynamic_or_unsupported_container"
    else:
        assert [fact.value for fact in parsed.facts if fact.field == "job.container"] == [expected]


@pytest.mark.parametrize(
    ("field", "document", "names", "location"),
    [
        ("workflow.unprojected_keys", _document(root_extra="run-name: x\nenv: {A: 1}\n"), None, ()),
        (
            "workflow.unprojected_keys",
            _document(
                root_extra=(
                    "x-owner: ci\ndefaults: {run: {shell: bash}}\n"
                    "concurrency: {group: ci, queue: max}\n"
                )
            ),
            "concurrency.queue, defaults, x-owner",
            (3, 10),
        ),
        (
            "job.unprojected_keys",
            _document(
                job_body=(
                    "name: Full CI\nneeds: []\nif: always()\nruns-on: ubuntu-latest\n"
                    "permissions: {}\nenvironment: {name: production, url: example}\n"
                    "concurrency: {group: ci, cancel-in-progress: true}\noutputs: {a: b}\n"
                    "env: {A: 1}\nstrategy: {matrix: {os: [linux]}}\ntimeout-minutes: 5\n"
                    "container: {image: node, env: {A: 1}}\nservices: {db: {image: postgres}}\n"
                    "steps:\n  - {id: a, name: b, if: c, uses: d, with: {e: f}, env: {A: 1}}\n"
                    "  - run: pytest\n"
                )
            ),
            None,
            (),
        ),
        (
            "job.unprojected_keys",
            _document(job_body="uses: example/a/.github/workflows/b.yml@main\nsecrets: {A: b}\n"),
            None,
            (),
        ),
        (
            "job.unprojected_keys",
            _document(
                job_body=(
                    "environment: {name: production, deployment: false}\n"
                    "steps:\n  - {run: a, continue-on-error: true}\n"
                    "  - {run: b, continue-on-error: false}\n"
                    "strategy: {fail-fast: false}\n"
                    "container: {image: node, options: --privileged}\n"
                    "defaults: {}\ncontinue-on-error: true\nfuture-key: 1\n"
                )
            ),
            (
                "container.options, continue-on-error, defaults, environment.deployment, "
                "future-key, steps.continue-on-error, strategy.fail-fast"
            ),
            (5, 49),
        ),
        ("job.unprojected_keys", _document(job_body=f"? {'k' * 4096}\n: 1\n"), "k" * 4096, (6, 7)),
    ],
    ids=("root-closed", "root-open", "native-closed", "call-closed", "job-open", "at-bound"),
)
def test_declared_keys_without_a_predicate_are_never_silent(
    field: str,
    document: str,
    names: str | None,
    location: tuple[int, ...],
) -> None:
    parsed = _parse(document)

    facts = [fact.value for fact in parsed.facts if fact.field == field]
    unknowns = [
        (item.reason, item.criticality, item.observed_syntax, item.provenance.location)
        for item in parsed.unknowns
        if item.field == field
    ]
    if names is None:
        assert (facts, unknowns) == ([()], [])
    else:
        assert (facts, unknowns) == (
            [],
            [("declared_keys_not_projected", "safety", names, YamlLocation(field, *location))],
        )


def test_an_overlong_list_of_unprojected_keys_stays_explicit() -> None:
    keys = "".join(f"key-{index:04}: 1\n" for index in range(500))
    parsed = _parse(_document(job_body=keys))

    unknown = next(item for item in parsed.unknowns if item.field == "job.unprojected_keys")
    assert (unknown.reason, unknown.observed_syntax) == ("declared_keys_not_projected", None)


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("${{ secrets.DEPLOY_TOKEN }}", ("DEPLOY_TOKEN",)),
        ("a ${{ secrets.ONE }} b ${{ secrets . TWO || secrets.ONE }}", ("ONE", "TWO")),
        ("${{ SECRETS.DEPLOY_TOKEN }}", ("DEPLOY_TOKEN",)),
        ("${{ secrets ['DEPLOY_TOKEN'] }}", ("DEPLOY_TOKEN",)),
        ("${{ secrets.access-token }}", ("access-token",)),
        ("${{ format('}}{0}', secrets.DEPLOY_TOKEN) }}", ("DEPLOY_TOKEN",)),
        ("${{ steps.secrets.outputs.db }}", ()),
        ("${{ steps['secrets'].outputs.db }}", ()),
        ("${{ 'it''s secrets.NAME' }}", ()),
        ("charts/secrets.yaml", ()),
        ("echo secrets.NAME", ()),
        ("${{ toJSON(secrets) }}", None),
        ("${{ secrets }}", None),
        ("${{ secrets.* }}", None),
        ("${{ secrets[inputs.name] }}", None),
        ("${{ secrets[inputs] }}", None),
        ("${{ secrets['not a name'] }}", None),
        ("${{ secrets['a''b'] }}", None),
        ("${{ secrets.KNOWN }} ${{ toJSON(secrets) }}", None),
        ("${{ secrets.KNOWN", None),
        pytest.param("${{ " + "'" * 200_000, None, id="unclosed-with-many-quotes"),
    ],
)
@pytest.mark.parametrize(
    "location",
    [
        "env:\n  TOKEN: |-\n    {}\n",
        "steps:\n  - run: |-\n      {}\n",
        "steps:\n  - uses: actions/github-script@v8\n    with:\n      script: |-\n        {}\n",
    ],
    ids=["env", "run", "script"],
)
def test_secret_names_are_exact_or_unknown_for_every_context_use(
    location: str, text: str, names: tuple[str, ...] | None
) -> None:
    _assert_secret_names(_parse(_document(job_body=location.format(text))), names)


@pytest.mark.parametrize(
    ("job_body", "names"),
    [
        ("if: secrets.DEPLOY_TOKEN != ''\n", ("DEPLOY_TOKEN",)),
        ("if: ${{ secrets.DEPLOY_TOKEN != '' }}\n", ("DEPLOY_TOKEN",)),
        ("steps:\n  - if: secrets.ONE != ''\n  - if: ${{ secrets.TWO }}\n", ("ONE", "TWO")),
        ("env: {if: secrets.TEXT}\n", ()),
        ("env: {if: '${{ secrets.DEPLOY_TOKEN }}'}\n", ("DEPLOY_TOKEN",)),
        (
            "steps:\n  - with: {if: secrets.TEXT}\n    env: {if: secrets.TEXT}\n"
            "    if: secrets.REAL\n",
            ("REAL",),
        ),
        ("env:\n  ${{ secrets.DEPLOY_TOKEN }}: value\n", ("DEPLOY_TOKEN",)),
        ('steps:\n  - run: ["${{ secrets.DEPLOY_TOKEN }}"]\n', ("DEPLOY_TOKEN",)),
        ("uses: ./.github/workflows/a.yml\nsecrets:\n  token: ${{ secrets.ONE }}\n", ("ONE",)),
    ],
)
def test_secret_names_cover_conditions_keys_and_called_workflows(
    job_body: str, names: tuple[str, ...]
) -> None:
    _assert_secret_names(_parse(_document(job_body=job_body)), names)


def test_a_job_named_run_keeps_its_secret_names_in_the_workflow_inventory() -> None:
    parsed = _parse("on: push\njobs:\n  run:\n    env:\n      TOKEN: ${{ secrets.DEPLOY_TOKEN }}\n")

    _assert_secret_names(parsed, ("DEPLOY_TOKEN",))


def test_an_inheriting_job_makes_the_workflow_secret_names_unknown() -> None:
    parsed = _parse(
        "on: push\njobs:\n"
        "  build:\n    env:\n      TOKEN: ${{ secrets.DEPLOY_TOKEN }}\n"
        "  call:\n    uses: ./.github/workflows/called.yml\n    secrets: inherit\n"
    )

    build, call = parsed.summary.jobs
    assert (build.static_secret_names, call.static_secret_names) == (("DEPLOY_TOKEN",), None)
    assert parsed.summary.static_secret_names is None
    assert _reason(parsed, "workflow.secrets.static_names") == "dynamic_or_inherited_secret_names"


def _assert_secret_names(parsed: ParsedWorkflow, names: tuple[str, ...] | None) -> None:
    summary = parsed.summary
    assert (summary.jobs[0].static_secret_names, summary.static_secret_names) == (names, names)
    for field in ("job.secrets.static_names", "workflow.secrets.static_names"):
        proven = [item.value for item in parsed.facts if item.field == field]
        assert proven == ([] if names is None else [names])
        if names is None:
            assert _reason(parsed, field) == "dynamic_or_inherited_secret_names"


def _parse(document: str) -> ParsedWorkflow:
    content = document.encode()
    source = WorkflowSource(
        ".github/workflows/ci.yml",
        git_blob_sha1(content),
        len(content),
        content,
    )
    parsed = parse_workflow(
        source,
        scope=SCOPE,
        revision=REVISION,
        default_branch="master",
    )
    assert isinstance(parsed, ParsedWorkflow)
    return parsed


def _reason(parsed: ParsedWorkflow, field: str) -> str:
    matches = [item.reason for item in parsed.unknowns if item.field == field]
    assert len(matches) == 1
    return matches[0]

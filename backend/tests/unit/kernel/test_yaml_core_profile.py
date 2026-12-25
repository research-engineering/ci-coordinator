from __future__ import annotations

import pytest
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from ci_coordinator.kernel.yaml_core_profile import use_yaml_core_profile


@pytest.mark.parametrize(
    ("tag", "scalars"),
    [
        ("null", ["", "~", "null", "Null", "NULL"]),
        ("bool", ["true", "True", "TRUE", "false", "False", "FALSE"]),
        ("int", ["0", "-0", "+12", "017", "0o17", "0x1fA"]),
        ("float", ["1.", ".5", "-1.25", "1e3", "+12.5E-2", ".inf", "-.INF", ".nan"]),
        ("merge", ["<<"]),
        (
            "str",
            [
                *("2022-11-28", "2022-11-28 10:00:00", "2001-12-14T21:59:43Z"),
                *("1_000", "0b101", "-0x1F", "-0o7", "0o8", "_1", "1_0.5", "1e", "190:20:30"),
                *("nULL", "yes", "on", "=", "nan", "inf", "1.2.3", "\u0661"),
            ],
        ),
    ],
)
def test_plain_scalars_use_the_core_schema_types(tag: str, scalars: list[str]) -> None:
    for scalar in scalars:
        assert _yaml().compose(f"value: {scalar}\n").value[0][1].tag == f"tag:yaml.org,2002:{tag}"
        assert _yaml().compose(f"value: '{scalar}'\n").value[0][1].tag == "tag:yaml.org,2002:str"


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ("name: one\ttwo \t three\n", {"name": "one\ttwo \t three"}),
        ("name:\tvalue\t# comment\nnext: 1\n", {"name": "value", "next": 1}),
        ("name\t: value \t\nnext:\t'quoted'\t\n", {"name": "value", "next": "quoted"}),
        ("name: one\t\n  \t\n  \ttwo\nnext: 1\n", {"name": "one\ntwo", "next": 1}),
        ("- one\ttwo\n-\n  three\n", ["one\ttwo", "three"]),
        ("name: [one\ttwo,\tthree]\n", {"name": ["one\ttwo", "three"]}),
        ("run: |\t\n  make\n", {"run": "make\n"}),
        ("run: >- \t # note\n  one\n  two\n", {"run": "one two"}),
        ("run: |+1\t# note\n   make\n\n", {"run": "  make\n\n"}),
        ("run: |2-\t\n  make\n", {"run": "make"}),
        ("run: |\n  one\ttwo\n  \tthree\n", {"run": "one\ttwo\n\tthree\n"}),
        ("run: |\tmake\n", None),
        ("run: |0\t\n  make\n", None),
        ("run: |\n\tmake\n", None),
        ("one\ttwo\n---\n", None),
        ("name: one\n\ttwo\n", None),
        ("name:\n\tnested: 1\n", None),
        ("-\tnested: 1\n  second: 2\n", None),
    ],
    ids=(
        "between-words",
        "before-comment",
        "around-indicators",
        "folded-lines",
        "sequence",
        "flow",
        "block-scalar-header",
        "block-scalar-header-comment",
        "block-scalar-keep-and-indent",
        "block-scalar-indent-and-strip",
        "block-scalar-content",
        "block-scalar-header-text",
        "block-scalar-header-zero-indent",
        "block-scalar-indentation",
        "document-marker",
        "continuation-indentation",
        "mapping-indentation",
        "compact-indentation",
    ),
)
def test_tabs_separate_tokens_and_never_indent_them(document: str, expected: object) -> None:
    if expected is None:
        with pytest.raises(YAMLError):
            _yaml().load(document)
    else:
        assert _yaml().load(document) == expected


def test_other_declared_versions_keep_the_library_rules() -> None:
    loaded = _yaml().load("%YAML 1.1\n---\nvalue: 052\nflag: yes\n")

    assert loaded == {"value": 42, "flag": True}


def _yaml() -> YAML:
    yaml = YAML(typ="safe", pure=True)
    yaml.version = (1, 2)
    use_yaml_core_profile(yaml)
    return yaml

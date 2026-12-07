"""A program's manifest, its `program.yaml`: a value of each kind parses,
what breaks the format or a primitive's name rules is refused naming the
file and the value, and the file the forge hands a primitive is what the
primitive's own `read_manifest` accepts, checked against `exec` in the
checkout beside this one, on both forms, whose name rules both read from
exec's declaration.
"""

import importlib.util
import sys
from collections.abc import Collection
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from forge.domain import exact_json
from forge.domain.blocks.numbers import Better
from forge.domain.program_manifest import (
    EXEC_OWN_NAMES,
    MAX_MANIFEST,
    PROGRAMS_OWN_NAMES,
    Value,
    parse_program,
)
from forge.domain.workflow_definition import REPORT_NAME
from forge.domain.yaml_models import InvalidDefinition, Problem, path_text
from tests.conftest import sibling

PATH = "checker/program.yaml"
EVERY_KIND = """\
values:
  score: {better: higher, at_least: 0, at_most: 1}
  error: {type: number, better: lower, at_least: 0, optional: true}
  steps: {}
  note: {type: text, optional: true}
  verdict_detail: {type: text}
  verdict: {type: outcome, outcomes: {accepted: green, wrong_answer: red}, optional: true}
"""


def primitive(name: str, module: str) -> ModuleType:
    """The module `module` of `primitive-<name>`'s program, the package
    `src/<name>/`, from the checkout beside this one.
    """
    top = sibling(f"primitive-{name}", "src", name)
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, top / "__init__.py", submodule_search_locations=[str(top)]
        )
        assert spec is not None and spec.loader is not None
        package = importlib.util.module_from_spec(spec)
        sys.modules[name] = package
        spec.loader.exec_module(package)
    return importlib.import_module(f"{name}.{module}")


@pytest.fixture(scope="module", params=["one", "programs"])
def checker(request: pytest.FixtureRequest) -> tuple[ModuleType, frozenset[str]]:
    """exec's one form and its programs form, with the names the forge reads
    from exec's declaration for each.
    """
    own = {"one": EXEC_OWN_NAMES, "programs": PROGRAMS_OWN_NAMES}[request.param]
    shared: Any = primitive("exec", "shared")
    shared.DECLARATION = sibling("primitive-exec", "primitive.yaml")
    return primitive("exec", "inputs"), own


def refused(text: str, own_names: Collection[str] = EXEC_OWN_NAMES) -> InvalidDefinition:
    with pytest.raises(InvalidDefinition) as raised:
        parse_program(text, PATH, own_names=own_names)
    return raised.value


def read_by(
    module: ModuleType, manifest: bytes, tmp_path: Path, own: frozenset[str]
) -> dict[str, Any]:
    """The values `module`'s `read_manifest` reads from `manifest`, no value
    named one of `own`."""
    path = tmp_path / "program.yaml"
    path.write_bytes(manifest)
    read: dict[str, Any] = module.read_manifest(path, "the manifest", own)
    return read


def test_a_value_of_each_kind_parses_in_the_files_order() -> None:
    manifest = parse_program(EVERY_KIND, PATH, own_names=EXEC_OWN_NAMES)

    assert list(manifest.values) == [
        "score",
        "error",
        "steps",
        "note",
        "verdict_detail",
        "verdict",
    ]
    score, error, steps, note = (
        manifest.values[name] for name in ("score", "error", "steps", "note")
    )
    assert (score.type, score.optional, score.better, score.at_least, score.at_most) == (
        "number",
        False,
        Better.HIGHER,
        0,
        1,
    )
    assert (error.better, error.optional, error.at_most) == (Better.LOWER, True, None)
    assert (steps.type, steps.better, steps.at_least) == ("number", None, None)
    assert (note.type, note.optional) == ("text", True)
    verdict = manifest.values["verdict"]
    assert (verdict.type, verdict.optional, verdict.outcomes) == (
        "outcome",
        True,
        {"accepted": "green", "wrong_answer": "red"},
    )


@pytest.mark.parametrize(
    ("text", "path", "message"),
    [
        ("values: {}\nversion: 1\n", "version", "Unicon does not know this setting."),
        ("{}\n", "values", "This is required."),
        (
            "values:\n  score: {title: Score}\n",
            "values.score.title",
            "Unicon does not know this setting.",
        ),
        (
            "values:\n  note: {type: text, better: higher}\n",
            "values.note.better",
            "note is text, and only a number says which way is better or its bounds.",
        ),
        (
            "values:\n  note: {type: text, at_most: 1}\n",
            "values.note.at_most",
            "note is text, and only a number says which way",
        ),
        (
            "values:\n  score: {at_least: 2, at_most: 1}\n",
            "values.score.at_most",
            "score has at_least 2 above at_most 1, so no value fits.",
        ),
        ("values:\n  score: {better: faster}\n", "values.score.better", "higher or lower"),
        ("values:\n  score: {type: file}\n", "values.score.type", "number, text or outcome"),
        (
            "values:\n  verdict: {type: outcome}\n",
            "values.verdict.outcomes",
            "verdict is an outcome, so list each word it may be with its colour",
        ),
        (
            "values:\n  verdict: {type: outcome, outcomes: {accepted: teal}}\n",
            "values.verdict.outcomes.accepted",
            "This must be one of green, red",
        ),
        (
            "values:\n  note: {type: text, outcomes: {accepted: green}}\n",
            "values.note.outcomes",
            "Only an outcome lists outcomes. Remove them.",
        ),
        (
            "values:\n  verdict: {type: outcome, outcomes: {a: green}, better: higher}\n",
            "values.verdict.better",
            "verdict is an outcome",
        ),
        ("values:\n  score: {optional: 'yes'}\n", "values.score.optional", "true or false"),
        ("values:\n  score: {at_most: .inf}\n", "values.score.at_most", "a number"),
        (
            "values:\n  score: {at_least: -1e400}\n",
            "values.score.at_least",
            "too large for the primitive to read",
        ),
        (
            "values:\n  score: {at_most: 1" + "0" * 400 + "}\n",
            "values.score.at_most",
            "too large for the primitive to read",
        ),
        (
            "values:\n  values_error: {}\n",
            "values.values_error",
            "values_error is a name the primitive running the program gives itself.",
        ),
        ("values:\n  time_ms: {}\n", "values.time_ms", "time_ms is a name the primitive"),
        ("values:\n  stdout: {}\n", "values.stdout", "stdout is a name the primitive"),
        ("values:\n  Bad: {}\n", "values.Bad", "'Bad' cannot be a value's name."),
        ("values:\n  " + "a" * 65 + ": {}\n", "values." + "a" * 65, "at most 64"),
    ],
)
def test_a_manifest_that_breaks_a_rule_is_refused_naming_the_file_and_the_value(
    text: str, path: str, message: str
) -> None:
    problem = refused(text)

    assert [path_text(found["path"]) for found in problem.errors] == [path]
    assert message in problem.errors[0]["message"]
    assert PATH in problem.detail


def test_a_name_the_programs_form_gives_is_refused_only_on_that_form() -> None:
    text = "values:\n  signal: {type: text}\n  facts: {}\n"

    assert list(parse_program(text, PATH, own_names=EXEC_OWN_NAMES).values) == [
        "signal",
        "facts",
    ]
    assert [path_text(found["path"]) for found in refused(text, PROGRAMS_OWN_NAMES).errors] == [
        "values.signal",
        "values.facts",
    ]
    # How a program ended is exec's own on both forms.
    assert [path_text(found["path"]) for found in refused("values:\n  ended: {}\n").errors] == [
        "values.ended"
    ]


def test_a_manifest_over_the_size_is_refused_unread() -> None:
    padded = b"values: {}\n" + b"#" * MAX_MANIFEST

    with pytest.raises(InvalidDefinition) as raised:
        parse_program(padded, "diff/program.yaml", own_names=EXEC_OWN_NAMES)

    assert raised.value.errors == [
        Problem(path=(), message="A program.yaml can be at most 256 KB. Make it smaller.")
    ]
    fits = b"values: {}\n" + b"#" * (MAX_MANIFEST - 12)
    assert parse_program(fits, "diff/program.yaml", own_names=EXEC_OWN_NAMES).values == {}


def test_every_problem_is_listed_together() -> None:
    problem = refused("values:\n  output: {}\n  note: {type: text, better: higher}\n")

    assert problem.errors == [
        Problem(
            path=("values", "output"),
            message="output is a name the primitive running the program gives itself. "
            "Give this value another name.",
        ),
        Problem(
            path=("values", "note", "better"),
            message="note is text, and only a number says which way is better or its bounds. "
            "Remove this.",
        ),
    ]


@pytest.mark.parametrize(
    ("key", "shown"), [("1", "1"), ("true", "true"), ("2.5", "2.5"), ("null", "null")]
)
def test_a_name_that_is_not_text_is_one_problem_at_its_written_path(key: str, shown: str) -> None:
    problem = refused(f"values:\n  {key}: {{title: x}}\n  score: {{}}\n")

    assert problem.errors == [
        Problem(
            path=("values", shown),
            message=f"'{shown}' cannot be a value's name. Use at most 64 lower case letters, "
            "digits and underscores (_), starting with a letter.",
        )
    ]


def test_the_name_rules_are_the_primitives_own(checker: tuple[ModuleType, frozenset[str]]) -> None:
    module, own = checker

    assert module.VALUE_NAME.pattern == REPORT_NAME.pattern
    assert own == module.own_names(own == PROGRAMS_OWN_NAMES)
    assert frozenset(Value.model_fields) == module.VALUE_KEYS


@pytest.mark.parametrize(
    "text",
    [
        EVERY_KIND,
        "values: {}\n",
        "values:\n  share: {better: higher, at_least: 0.1, at_most: 1.0000000000000000001}\n",
        "values:\n  big: {at_least: -12345678901234567890123, at_most: 1e300}\n",
    ],
)
def test_the_primitive_reads_the_yaml_as_the_forge_parsed_it(
    checker: tuple[ModuleType, frozenset[str]], text: str, tmp_path: Path
) -> None:
    module, own = checker
    manifest = parse_program(text, PATH, own_names=own)

    read = read_by(module, text.encode(), tmp_path, own)

    assert list(read) == list(manifest.values)
    for name, value in manifest.values.items():
        assert (read[name].kind, read[name].optional) == (value.type, value.optional)
        assert (read[name].at_least, read[name].at_most) == (value.at_least, value.at_most)


@pytest.mark.parametrize(
    "values",
    [
        {"outcome": {"type": "number"}},
        {"time_ms": {"type": "number"}},
        {"Bad": {"type": "number"}},
        {"score": {"type": "number", "title": "Score"}},
        {"note": {"type": "text", "better": "higher"}},
        {"score": {"type": "number", "at_least": 2, "at_most": 1}},
        {"score": {"type": "number", "at_most": Decimal("1e400")}},
        {"score": {"type": "number", "at_least": -(10**400)}},
    ],
)
def test_what_the_forge_refuses_the_primitive_refuses_too(
    checker: tuple[ModuleType, frozenset[str]], values: dict[str, Any], tmp_path: Path
) -> None:
    """The forge refuses at the save what the primitive would refuse at the
    run, so no manifest it hands over is one the primitive refuses.
    """
    module, own = checker
    manifest = exact_json.dumps({"values": values}).encode()

    with pytest.raises(module.PrimitiveError):
        read_by(module, manifest, tmp_path, own)
    with pytest.raises(InvalidDefinition):
        parse_program(exact_json.dumps({"values": values}), PATH, own_names=own)

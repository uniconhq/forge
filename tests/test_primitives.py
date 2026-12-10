"""A primitive's declaration, `primitive.yaml`: the copy of exec's forge
ships with parses, keeps the runner's contract and is exec's own; a
declaration says `schema_version: 6` and holds its ports in forms; a file
or folder input says whether the primitive runs it (P1); every form
declares its outcome. exec's declaration parses with what it adds kept,
what a batch step gives once among it, and what breaks the format's rules
is refused.
"""

import itertools
import json
import subprocess
import textwrap
import typing
from importlib.resources import files
from pathlib import Path

import pytest

from forge.domain.blocks.numbers import Better
from forge.domain.contracts import schema_text, violation
from forge.domain.primitives import (
    OUTCOME_WORD,
    Colour,
    DefaultFrom,
    FromInput,
    FromMax,
    FromSum,
    PrimitiveDeclaration,
    PrimitiveForm,
    SourceBuilds,
    exec_declaration,
    parse_primitive,
)
from forge.domain.types import Type
from forge.domain.yaml_models import InvalidDefinition, Problem, load_yaml, path_text
from tests.conftest import sibling

EXEC = files("forge.domain") / "exec.yaml"
BUILD_MB = {
    "c": 192,
    "cpp": 704,
    "java": 256,
    "kotlin": 1600,
    "python": 128,
    "ipynb": 128,
    "javascript": 128,
    "typescript": 704,
    "csharp": 128,
    "rust": 256,
    "r": 512,
    "ruby": 128,
}
"""The memory each language's build needs, as exec declares it."""
BUILDS = "source_builds: {time_ms: 1, memory_mb: 1, c_memory_mb: 1}\n"
TOP = "schema_version: 6\ncommand: [run]\n" + BUILDS
BASE = "limits: {time_ms: 1, memory_mb: 1, pids: 1, output_mb: 1, gpus: 0}\n"
"""The start of a form."""
OUTCOME = (
    "outputs:\n  outcome: {type: outcome, outcomes: {finished: green, compile_error: purple}}\n"
)


def declaration(form: str, top: str = TOP) -> str:
    """A declaration of `top` and one form, `one`, holding `form`."""
    return top + "forms:\n  one:\n" + textwrap.indent(form, "    ")


def parsed(form: str) -> PrimitiveForm:
    return parse_primitive(declaration(form)).forms["one"]


def refused(text: str) -> list[Problem]:
    with pytest.raises(InvalidDefinition) as raised:
        parse_primitive(text)
    return raised.value.errors


def refused_form(form: str) -> list[Problem]:
    """The problems with a declaration of the one form `form`, each at its
    path in that form."""
    problems = refused(declaration(form))
    assert all(problem["path"][:2] == ("forms", "one") for problem in problems)
    return [Problem(path=problem["path"][2:], message=problem["message"]) for problem in problems]


def test_the_exec_forge_ships_with_parses() -> None:
    exec_ = exec_declaration()

    assert exec_.cache is True
    assert exec_.source_builds == SourceBuilds(time_ms=60000, memory_mb=256, c_memory_mb=1216)
    assert set(exec_.forms) == {"one", "programs", "build"}
    one = exec_.forms["one"]
    program = one.inputs["program"]
    assert (program.type, program.runs, program.many) == (Type.FOLDER, True, True)
    assert one.inputs["data"].runs is False
    assert one.inputs["language"].options == (
        "c",
        "cpp",
        "java",
        "kotlin",
        "python",
        "ipynb",
        "javascript",
        "typescript",
        "csharp",
        "rust",
        "r",
        "ruby",
    )
    assert one.inputs["entry"].optional is True
    assert one.inputs["cpu_time_limit"].default == 2
    wall = DefaultFrom(input="cpu_time_limit", scale=2, add=1)
    assert one.inputs["wall_time_limit"].default_from == wall
    programs = exec_.forms["programs"].inputs["programs"].inputs or {}
    assert programs["wall_time_limit"].default_from == wall
    assert one.limits is not None and one.limits.as_mapping() == {
        "time_ms": 7000,
        "memory_mb": 64,
        "pids": 160,
        "output_mb": 64,
        "gpus": 0,
    }
    assert one.limits.once_time_ms == 40000
    assert one.limits_from["time_ms"] == (
        FromInput(input="cpu_time_limit", scale=2000, add=3000),
        FromInput(input="wall_time_limit", scale=1000, add=3000),
    )


def test_the_exec_forge_ships_with_keeps_the_contract() -> None:
    assert violation(load_yaml(EXEC.read_bytes()), "primitive") is None


def test_the_exec_forge_ships_with_is_the_one_deploy_runs() -> None:
    """Forge's copy is `primitive.yaml` at the release tag deploy's manifest
    names exec by, so forge reads the inputs and outputs of the exec deploy
    runs. Until the manifest names one, it is the exec checkout's head."""
    pinned = json.loads(sibling("deploy", "images.json").read_text(encoding="utf-8"))
    image = pinned["images"].get("exec", "")
    tag = image.partition("@")[0].rpartition(":")[2] if image else "HEAD"
    exec_repo = sibling("primitive-exec")
    shown = subprocess.run(
        ["git", "-C", str(exec_repo), "show", f"{tag}:primitive.yaml"],
        capture_output=True,
        check=True,
    )
    assert EXEC.read_bytes() == shown.stdout


def test_execs_copies_of_the_job_files_are_forges() -> None:
    """exec's tests run the jobs forge writes, from copies of its goldens
    at the same paths."""
    copies = sibling("primitive-exec", "tests", "fixtures", "jobs")
    goldens = Path(__file__).parent / "fixtures" / "ci_files"
    found = [path for path in copies.rglob("*") if path.is_file()]
    assert found
    for path in found:
        assert path.read_bytes() == (goldens / path.relative_to(copies)).read_bytes(), path


def test_a_primitive_and_its_ports_say_what_they_are_for() -> None:
    exec_ = exec_declaration()
    plain = parse_primitive(declaration(BASE + OUTCOME))

    assert exec_.title == "Run programs"
    assert exec_.description is not None and exec_.description.startswith("Compiles")
    assert exec_.forms["build"].inputs["language"].description == (
        "The language the program is written in; ipynb is a Jupyter notebook."
    )
    assert exec_.forms["build"].outputs["outcome"].outcomes
    outcome = plain.forms["one"].outputs["outcome"]
    assert (plain.title, plain.description, outcome.description) == (None, None, None)


@pytest.mark.parametrize(
    ("top", "form", "path"),
    [
        ('title: ""\n', "", "title"),
        ('description: "Two\\nlines."\n', "", "description"),
        ("", 'description: "Two\\nlines."\n', "forms.one.description"),
        ("", "inputs:\n  x: {type: number, description: 3}\n", "forms.one.inputs.x.description"),
    ],
)
def test_a_title_or_description_is_one_line_of_text(top: str, form: str, path: str) -> None:
    text = declaration(BASE + OUTCOME + form, TOP + top)
    assert path in [path_text(problem["path"]) for problem in refused(text)]


def test_each_seeded_primitive_lists_each_outcome_with_its_colour() -> None:
    exec_ = exec_declaration()
    said = {name: form.outputs["outcome"].outcomes for name, form in exec_.forms.items()}

    assert said == {
        "one": {"finished": "green", "unfinished": "amber", "compile_error": "purple"},
        "programs": {"finished": "green", "compile_error": "purple"},
        "build": {"finished": "green", "compile_error": "purple"},
    }
    assert exec_.forms["one"].outputs["ended"].outcomes == {
        "finished": "green",
        "time_limit": "amber",
        "memory_limit": "amber",
        "output_limit": "amber",
        "crashed": "red",
    }


def test_an_outcome_is_any_word_of_the_contracts_pattern() -> None:
    primitive = json.loads(schema_text("primitive"))
    result = json.loads(schema_text("result"))
    once = result["$defs"]["once_result"]["properties"]["steps"]["additionalProperties"]

    assert primitive["$defs"]["outcome_word"]["pattern"] == f"^{OUTCOME_WORD.pattern}$"
    assert once["$ref"] == "primitive.schema.json#/$defs/outcome_word"


def test_the_colours_are_the_contracts() -> None:
    primitive = json.loads(schema_text("primitive"))

    assert list(typing.get_args(Colour)) == primitive["$defs"]["colour"]["enum"]


def test_an_outcome_lists_each_word_it_may_give_with_its_colour() -> None:
    declared = parsed(
        BASE
        + "outputs:\n  outcome:\n    type: outcome\n    outcomes:\n"
        + "      finished: green\n      crashed: red\n"
        + "  verdict: {type: outcome, outcomes: {accepted: green, wrong_answer: red}}\n"
    )

    # In the order the file gives them.
    assert list(declared.outputs["outcome"].outcomes or {}) == ["finished", "crashed"]
    assert declared.outputs["verdict"].outcomes == {"accepted": "green", "wrong_answer": "red"}


@pytest.mark.parametrize(
    ("outcomes", "path", "message"),
    [
        (
            "{Wrong: red}",
            "outputs.outcome.outcomes.Wrong",
            "Wrong is not an outcome's name. Use lower case letters and underscores (_), "
            "starting with a letter.",
        ),
        (
            "{_late: amber}",
            "outputs.outcome.outcomes._late",
            "_late is not an outcome's name.",
        ),
        ("{}", "outputs.outcome.outcomes", "Give at least one."),
        (
            "{finished: pink}",
            "outputs.outcome.outcomes.finished",
            "This must be one of green, red, amber, yellow, blue, purple or grey.",
        ),
        ("{finished: it finished}", "outputs.outcome.outcomes.finished", "This must be one of"),
    ],
)
def test_outcomes_that_are_not_words_each_with_a_colour_are_refused(
    outcomes: str, path: str, message: str
) -> None:
    problems = refused_form(
        BASE + f"outputs:\n  outcome: {{type: outcome, outcomes: {outcomes}}}\n"
    )

    assert [path_text(problem["path"]) for problem in problems] == [path]
    assert message in problems[0]["message"]


@pytest.mark.parametrize(
    ("ports", "path"),
    [
        (
            OUTCOME + "  log: {type: text, outcomes: {accepted: green}}\n",
            "outputs.log.outcomes",
        ),
        (
            "inputs:\n  n: {type: number, outcomes: {accepted: green}}\n" + OUTCOME,
            "inputs.n.outcomes",
        ),
    ],
)
def test_outcomes_on_a_port_that_is_not_an_outcome_are_refused(ports: str, path: str) -> None:
    assert refused_form(BASE + ports) == [
        {
            "path": tuple(path.split(".")),
            "message": "Only an outcome lists outcomes. Remove them.",
        }
    ]


def test_the_smallest_declaration_is_a_command_and_a_form_of_limits_and_an_outcome() -> None:
    declared = parsed(BASE + OUTCOME)

    assert (declared.limits_from, declared.inputs) == ({}, {})


def test_a_declaration_without_forms_is_refused() -> None:
    assert refused(TOP) == [{"path": ("forms",), "message": "This is required."}]
    assert refused(TOP + "forms: {}\n") == [{"path": ("forms",), "message": "Give at least one."}]


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_a_file_or_folder_port_without_runs_is_refused_naming_it(kind: str) -> None:
    problems = refused_form(BASE + f"inputs:\n  data: {{type: {kind}}}\n" + OUTCOME)

    assert problems == [
        {
            "path": ("inputs", "data"),
            "message": f"data is a {kind} port. Say whether the primitive runs it as a "
            "program, with runs: true or runs: false.",
        }
    ]


def test_a_port_given_by_its_types_name_alone_still_says_runs() -> None:
    assert [
        path_text(problem["path"])
        for problem in refused_form(BASE + "inputs:\n  data: file\n" + OUTCOME)
    ] == ["inputs.data"]


@pytest.mark.parametrize("kind", ["text", "number", "boolean", "enum, options: [a]"])
def test_runs_on_a_scalar_port_is_refused(kind: str) -> None:
    problems = refused_form(BASE + f"inputs:\n  k: {{type: {kind}, runs: false}}\n" + OUTCOME)

    assert problems == [
        {
            "path": ("inputs", "k", "runs"),
            "message": "This applies only to a file, folder or named_files port.",
        }
    ]


def test_runs_on_an_output_is_refused() -> None:
    problems = refused_form(
        BASE + "outputs:\n"
        "  outcome: {type: outcome, outcomes: {finished: green, compile_error: purple}}\n"
        "  out: {type: file, runs: true}\n"
    )

    assert problems == [
        {"path": ("outputs", "out", "runs"), "message": "This applies only to an input."}
    ]


@pytest.mark.parametrize(
    ("outputs", "path", "message"),
    [
        ("", "outputs", "Every primitive must have an output called outcome, of type outcome."),
        (
            "outputs:\n  result: text\n",
            "outputs",
            "Every primitive must have an output called outcome",
        ),
        (
            "outputs:\n  outcome: text\n",
            "outputs",
            "Every primitive must have an output called outcome",
        ),
        (
            "outputs:\n  outcome: {type: outcome, optional: true, outcomes: {finished: green}}\n",
            "outputs.outcome.optional",
            "The outcome cannot be optional: every step gives one.",
        ),
        (
            OUTCOME + "  verdict: outcome\n",
            "outputs.verdict.outcomes",
            "List each word it may give with its colour, such as {finished: green}.",
        ),
    ],
)
def test_every_primitive_declares_its_outcome(outputs: str, path: str, message: str) -> None:
    problems = refused_form(BASE + outputs)

    assert [path_text(problem["path"]) for problem in problems] == [path]
    assert message in problems[0]["message"]


def test_an_input_port_is_one_of_the_input_types() -> None:
    assert refused_form(BASE + "inputs:\n  k: outcome\n" + OUTCOME) == [
        {
            "path": ("inputs", "k", "type"),
            "message": "An input must be text, a number, true or false, an enum, a file, a "
            "folder, named files, programs or links.",
        }
    ]


@pytest.mark.parametrize(
    ("extra", "path"),
    [
        ("inputs:\n  kind: {type: enum}\n", "inputs.kind.options"),
        ("inputs:\n  kind: {type: text, options: [a]}\n", "inputs.kind.options"),
        ("inputs:\n  Kind: text\n", "inputs.Kind"),
        (
            "inputs:\n  kind: text\nlimits_from:\n  time_ms: [{input: kind}]\n",
            "limits_from.time_ms[0].input",
        ),
        ("limits_from:\n  time_ms: [{input: ghost}]\n", "limits_from.time_ms[0].input"),
        ("inputs:\n  n: number\nlimits_from:\n  disk_mb: [{input: n}]\n", "limits_from.disk_mb"),
        (
            "inputs:\n  n: number\nlimits_from:\n  time_ms: [{input: n, scale: 0}]\n",
            "limits_from.time_ms[0].scale",
        ),
        (
            "inputs:\n  n: number\nlimits_from:\n  time_ms: [{input: n, add: -1}]\n",
            "limits_from.time_ms[0].add",
        ),
        (
            "inputs:\n  n: number\nlimits_from:\n  memory_mb: [{input: n, values: {a: 1}}]\n",
            "limits_from.memory_mb[0].input",
        ),
        (
            "inputs:\n  k: {type: enum, options: [a, b]}\n"
            "limits_from:\n  memory_mb: [{input: k}]\n",
            "limits_from.memory_mb[0].input",
        ),
        (
            "inputs:\n  k: {type: enum, options: [a, b]}\n"
            "limits_from:\n  memory_mb: [{input: k, values: {a: 1}}]\n",
            "limits_from.memory_mb[0].values",
        ),
        (
            "inputs:\n  k: {type: enum, options: [a]}\n"
            "limits_from:\n  memory_mb: [{input: k, values: {a: -1}}]\n",
            "limits_from.memory_mb[0].values",
        ),
        ("colour: red\n", "colour"),
    ],
)
def test_a_declaration_that_breaks_the_format_is_refused_at_its_path(extra: str, path: str) -> None:
    assert path in [path_text(problem["path"]) for problem in refused_form(BASE + extra + OUTCOME)]


@pytest.mark.parametrize(
    ("limits", "path"),
    [
        ("{time_ms: 1, memory_mb: 1, pids: 1, output_mb: 1}", "limits.gpus"),
        ("{time_ms: 0, memory_mb: 1, pids: 1, output_mb: 1, gpus: 0}", "limits.time_ms"),
        ("{time_ms: 1, memory_mb: 1, pids: 1, output_mb: 1, gpus: -1}", "limits.gpus"),
    ],
)
def test_the_five_limits_are_all_given(limits: str, path: str) -> None:
    text = BASE.replace("{time_ms: 1, memory_mb: 1, pids: 1, output_mb: 1, gpus: 0}", limits)
    assert [path_text(problem["path"]) for problem in refused_form(text + OUTCOME)] == [path]


def test_a_primitive_names_its_command() -> None:
    problems = refused(declaration(BASE + OUTCOME, "schema_version: 6\n" + BUILDS))
    assert [path_text(problem["path"]) for problem in problems] == ["command"]


# Contract 6


def test_exec_reads_the_cache_names_files_and_takes_outputs_from_a_manifest() -> None:
    formed = exec_declaration()
    stepped = formed.for_step(
        ("program", "language", "cpu_time_limit", "memory_limit"), "unicon/exec"
    )
    assert isinstance(stepped, PrimitiveDeclaration)
    exec_ = stepped

    assert (exec_.schema_version, exec_.cache, exec_.outputs_from) == (6, True, "manifest")
    data = exec_.inputs["data"]
    assert (data.type, data.runs) == (Type.NAMED_FILES, False)
    assert exec_.inputs["manifest"].type is Type.FILE
    time_ms = exec_.outputs["time_ms"]
    assert (time_ms.better, time_ms.at_least, time_ms.at_most) == (Better.LOWER, 0, None)
    assert exec_.outputs["values_error"].better is None
    assert exec_.limits_from["memory_mb"] == (
        FromInput(input="memory_limit", add=256),
        FromInput(input="language", add=64, values=BUILD_MB),
    )


def test_execs_programs_form_runs_programs_linked_and_sizes_its_container() -> None:
    formed = exec_declaration()
    several = formed.for_step(("programs",), "unicon/exec")
    assert isinstance(several, PrimitiveDeclaration)

    assert (several.schema_version, several.cache, several.outputs_from) == (
        6,
        True,
        "programs",
    )
    programs = several.inputs["programs"]
    assert programs.type is Type.PROGRAMS and programs.runs is None
    assert programs.inputs is not None and programs.outputs is not None
    assert list(programs.inputs) == [
        "environment",
        "program",
        "language",
        "entry",
        "data",
        "manifest",
        "cpu_time_limit",
        "wall_time_limit",
        "memory_limit",
        "stops_others",
    ]
    assert programs.inputs["program"].runs is True
    assert programs.inputs["program"].type is Type.FOLDER
    assert programs.outputs["log"].once is True
    assert programs.inputs["data"].type is Type.NAMED_FILES
    assert (programs.outputs["ended"].type, list(programs.outputs["ended"].outcomes or {})) == (
        Type.OUTCOME,
        ["finished", "time_limit", "memory_limit", "output_limit", "crashed"],
    )
    assert programs.outputs["memory_kb"].better is Better.LOWER
    assert programs.outputs["ended_at"].at_least == 0
    assert several.inputs["links"].type is Type.LINKS
    assert set(several.outputs) == {"outcome"}
    assert programs.outputs["facts"].type is Type.FILE
    assert several.outputs["outcome"].once == ("compile_error",)
    assert several.limits_from["time_ms"] == (
        FromMax(max="programs.cpu_time_limit", scale=4000, add=6000),
        FromMax(max="programs.wall_time_limit", scale=2000, add=6000),
    )
    assert several.limits_from["memory_mb"] == (
        FromSum(sum="programs.memory_limit", add=1024),
        FromMax(max="programs.language", add=64, values=BUILD_MB),
    )


def test_exec_compiles_once_and_gives_its_log_and_a_compile_error_once() -> None:
    formed = exec_declaration()
    one = formed.forms["one"]
    built = formed.for_step(("program", "language"), "unicon/exec")
    assert isinstance(built, PrimitiveDeclaration)

    assert one.outputs["log"].once is True
    assert one.outputs["outcome"].once == ("compile_error",)
    assert one.outputs["outcome"].once_outcomes == ("compile_error",)
    assert one.outputs["output"].once is None
    assert one.limits is not None and one.limits.once_time_ms == 40000
    assert (built.outputs_from, set(built.inputs)) == (
        None,
        {"program", "language", "entry", "environment"},
    )
    assert set(built.outputs) == {"log", "outcome"}
    assert built.limits is not None and built.limits.once_time_ms == 40000


@pytest.mark.parametrize(
    "example",
    [
        "primitive.yaml",
        "primitive-v6.yaml",
        "primitive-v6-programs.yaml",
        "primitive-v6-programs-limits.yaml",
    ],
)
def test_the_runners_example_declarations_parse(example: str) -> None:
    text = sibling("runner", "examples", example).read_text(encoding="utf-8")
    assert parse_primitive(text).schema_version == 6


def test_a_declaration_says_schema_version_6() -> None:
    assert parse_primitive(declaration(BASE + OUTCOME)).schema_version == 6
    unnamed = "command: [run]\n" + BUILDS
    assert [
        path_text(problem["path"]) for problem in refused(declaration(BASE + OUTCOME, unnamed))
    ] == ["schema_version"]
    for other in ("4", "5", "7", "'6'", "true", "6.0"):
        top = f"schema_version: {other}\n" + unnamed
        assert refused(declaration(BASE + OUTCOME, top)) == [
            {"path": ("schema_version",), "message": "This must be 6."}
        ]


V6 = (
    BASE
    + """\
inputs:
  program: {type: file, runs: true}
  files: {type: named_files, runs: false}
outputs:
  outcome: {type: outcome, outcomes: {finished: green, compile_error: purple}}
  score: {type: number, better: higher, at_least: 0, at_most: 1}
"""
)
PROGRAMS_V6 = (
    BASE
    + """\
outputs_from: programs
limits_from:
  memory_mb: [{sum: programs.memory_limit, add: 512}]
inputs:
  programs:
    type: programs
    inputs:
      program: {type: folder, runs: true}
      memory_limit: number
      manifest: {type: file, runs: false, optional: true}
    outputs:
      ended: {type: outcome, outcomes: {finished: green, crashed: red}}
  links: {type: links, optional: true}
outputs:
  outcome: {type: outcome, outcomes: {finished: green, compile_error: purple}}
"""
)


def test_a_number_output_keeps_its_meaning() -> None:
    declared = parsed(V6)

    score = declared.outputs["score"]
    assert (score.better, score.at_least, score.at_most) == (Better.HIGHER, 0, 1)
    assert parsed(PROGRAMS_V6).inputs["links"].type is Type.LINKS


def test_only_a_file_or_folder_input_takes_several_values() -> None:
    port = "  program: {type: file, runs: true}"
    several = V6.replace(port, "  program: {type: file, runs: true, many: true}")
    number = V6.replace(port, port + "\n  n: {type: number, many: true}")
    output = V6.replace(
        "  score: {type: number,", "  out: {type: file, many: true}\n  score: {type: number,"
    )

    assert parsed(several).inputs["program"].many is True
    assert parsed(V6).inputs["program"].many is False
    assert refused_form(number) == [
        {
            "path": ("inputs", "n", "many"),
            "message": "Only a file or folder port takes several values.",
        }
    ]
    assert refused_form(output) == [
        {"path": ("outputs", "out", "many"), "message": "This applies only to an input."}
    ]


def test_only_an_optional_number_input_has_a_default() -> None:
    port = "  program: {type: file, runs: true}"
    given = V6.replace(port, port + "\n  n: {type: number, optional: true, default: 2}")
    required = V6.replace(port, port + "\n  n: {type: number, default: 2}")
    text = V6.replace(port, port + "\n  n: {type: text, optional: true, default: 2}")
    out = "  out: {type: number, optional: true, default: 2}\n"
    output = V6.replace("  score: {type: number,", out + "  score: {type: number,")

    assert parsed(given).inputs["n"].default == 2
    assert parsed(V6).inputs["program"].default is None
    for each in (required, text):
        assert refused_form(each) == [
            {
                "path": ("inputs", "n", "default"),
                "message": "Only an optional number has a default. Remove it.",
            }
        ]
    assert refused_form(output) == [
        {"path": ("outputs", "out", "default"), "message": "This applies only to an input."}
    ]


CPU = "  cpu: {type: number, optional: true, default: 2}\n"
WALL = "  wall: {type: number, optional: true, default_from: {input: cpu, scale: 2, add: 1}}\n"


def test_an_optional_number_input_may_take_its_default_from_another() -> None:
    port = "  program: {type: file, runs: true}\n"
    declared = parsed(V6.replace(port, port + CPU + WALL))
    inner = "      memory_limit: number\n"
    from_inner = (
        "      wall: {type: number, optional: true,"
        " default_from: {input: memory_limit, scale: 1, add: 0}}\n"
    )
    programs = parsed(PROGRAMS_V6.replace(inner, inner + from_inner)).inputs["programs"]

    wall = declared.inputs["wall"]
    assert wall.default_from == DefaultFrom(input="cpu", scale=2, add=1)
    assert wall.default is None
    assert (programs.inputs or {})["wall"].default_from == DefaultFrom(
        input="memory_limit", scale=1, add=0
    )


@pytest.mark.parametrize(
    ("old", "new", "path", "message"),
    [
        (
            "optional: true, default_from",
            "default_from",
            "inputs.wall.default_from",
            "Only an optional number with no default has default_from. Remove it.",
        ),
        (
            "{type: number, optional: true, default_from",
            "{type: text, optional: true, default_from",
            "inputs.wall.default_from",
            "Only an optional number with no default has default_from. Remove it.",
        ),
        (
            "optional: true, default_from",
            "optional: true, default: 5, default_from",
            "inputs.wall.default_from",
            "Only an optional number with no default has default_from. Remove it.",
        ),
        (
            "{input: cpu,",
            "{input: ghost,",
            "inputs.wall.default_from.input",
            "There is no number input called 'ghost' beside it.",
        ),
        (
            "{input: cpu,",
            "{input: name,",
            "inputs.wall.default_from.input",
            "There is no number input called 'name' beside it.",
        ),
        ("scale: 2,", "scale: 0,", "inputs.wall.default_from.scale", "This must be more than 0."),
        ("add: 1}", "add: -1}", "inputs.wall.default_from.add", "This must be at least 0."),
        ("scale: 2, ", "", "inputs.wall.default_from.scale", "This is required."),
    ],
)
def test_a_default_from_that_breaks_a_rule_is_refused_saying_which(
    old: str, new: str, path: str, message: str
) -> None:
    port = "  program: {type: file, runs: true}\n"
    text = V6.replace(port, port + CPU + WALL + "  name: {type: text, optional: true}\n")
    changed = text.replace(old, new)
    assert changed != text

    problems = refused_form(changed)

    assert [path_text(problem["path"]) for problem in problems] == [path]
    assert problems[0]["message"] == message


def test_a_default_from_on_an_output_or_naming_an_input_outside_its_programs_is_refused() -> None:
    out = "  out: {type: number, optional: true, default_from: {input: score, scale: 1, add: 0}}\n"
    output = V6.replace("  score: {type: number,", out + "  score: {type: number,")
    inner = "      memory_limit: number\n"
    outside = (
        "      wall: {type: number, optional: true,"
        " default_from: {input: links, scale: 1, add: 0}}\n"
    )

    assert refused_form(output) == [
        {"path": ("outputs", "out", "default_from"), "message": "This applies only to an input."}
    ]
    assert refused_form(PROGRAMS_V6.replace(inner, inner + outside)) == [
        {
            "path": ("inputs", "programs", "inputs", "wall", "default_from", "input"),
            "message": "There is no number input called 'links' beside it.",
        }
    ]


@pytest.mark.parametrize(
    ("text", "old", "new", "path", "message"),
    [
        (
            V6,
            "better: higher",
            "better: faster",
            "outputs.score.better",
            "This must be one of higher or lower.",
        ),
        (
            V6,
            "at_least: 0, at_most: 1",
            "at_least: 2, at_most: 1",
            "outputs.score.at_most",
            "at_least 2 is above at_most 1, so no value fits.",
        ),
        (
            V6,
            "  score: {type: number,",
            "  score: {type: text,",
            "outputs.score.better",
            "Only a number says which way is better or its bounds.",
        ),
        (
            V6,
            "  program: {type: file, runs: true}",
            "  program: {type: file, runs: true}\n  n: {type: number, at_least: 0}",
            "inputs.n.at_least",
            "This applies only to an output.",
        ),
        (
            V6,
            "  score: {type: number,",
            "  files: {type: named_files}\n  score: {type: number,",
            "outputs.files.type",
            "An output must be text, a number, true or false, an outcome, a file or a folder.",
        ),
        (
            V6,
            "  score: {type: number,",
            "  shape: {type: enum, options: [ok, bad]}\n  score: {type: number,",
            "outputs.shape.type",
            "An output must be text, a number, true or false, an outcome, a file or a folder.",
        ),
        (
            PROGRAMS_V6,
            "      ended: {type: outcome,",
            "      shape: {type: enum, options: [ok]}\n      ended: {type: outcome,",
            "inputs.programs.outputs.shape.type",
            "An output must be text, a number, true or false, an outcome, a file or a folder.",
        ),
        (
            PROGRAMS_V6,
            "      program: {type: folder, runs: true}\n",
            "",
            "inputs.programs.inputs.program",
            "A programs port's programs each take a program, a folder input called program "
            "with runs: true.",
        ),
        (
            PROGRAMS_V6,
            "      program: {type: folder, runs: true}",
            "      program: {type: folder, runs: false}",
            "inputs.programs.inputs.program",
            "A programs port's programs each take a program",
        ),
        (
            PROGRAMS_V6,
            "      program: {type: folder, runs: true}",
            "      program: {type: file, runs: true}",
            "inputs.programs.inputs.program",
            "A programs port's programs each take a program",
        ),
        (
            PROGRAMS_V6,
            "    outputs:\n"
            "      ended: {type: outcome, outcomes: {finished: green, crashed: red}}\n",
            "",
            "inputs.programs.outputs",
            "A programs port declares its programs' outputs.",
        ),
        (
            PROGRAMS_V6,
            "  links: {type: links, optional: true}",
            "  links: {type: links, optional: true, inputs: {}}",
            "inputs.links.inputs",
            "Only a programs port has this.",
        ),
        (
            PROGRAMS_V6,
            "outputs_from: programs\n",
            "",
            "outputs_from",
            "A primitive with a programs port needs outputs_from: programs.",
        ),
        (
            PROGRAMS_V6,
            "      manifest: {type: file, runs: false, optional: true}\n",
            "",
            "inputs.programs.inputs.manifest",
            "outputs_from: programs needs a file input called manifest",
        ),
        (
            PROGRAMS_V6,
            "sum: programs.memory_limit",
            "sum: programs.manifest",
            "limits_from.memory_mb[0].sum",
            "programs has no number input called 'manifest'.",
        ),
        (
            PROGRAMS_V6,
            "sum: programs.memory_limit",
            "sum: links.memory_limit",
            "limits_from.memory_mb[0].sum",
            "links is not a programs port.",
        ),
        (
            PROGRAMS_V6,
            "sum: programs.memory_limit",
            "sum: memory_limit",
            "limits_from.memory_mb[0].sum",
            "Give a programs port and one of its number inputs",
        ),
        (
            PROGRAMS_V6,
            "{sum: programs.memory_limit, add: 512}",
            "{sum: programs.memory_limit, input: memory_limit}",
            "limits_from.memory_mb[0]",
            "Give exactly one of input, sum and max.",
        ),
        (
            PROGRAMS_V6,
            "      memory_limit: number",
            "      memory_limit: number\n      wiring: links",
            "inputs.programs.inputs.wiring.type",
            "A program's input cannot be programs or links.",
        ),
        (
            PROGRAMS_V6,
            "      ended: {type: outcome,",
            "      verdict: outcome\n      ended: {type: outcome,",
            "inputs.programs.outputs.verdict.outcomes",
            "List each word it may give with its colour, such as {finished: green}.",
        ),
        (
            V6,
            "  program: {type: file, runs: true}",
            "  program: {type: file, runs: true}\n  links: links",
            "inputs.links",
            "Links need a programs port whose programs they link.",
        ),
        (
            V6,
            "inputs:\n",
            "outputs_from: manifest\ninputs:\n  manifest: {type: folder, runs: false}\n",
            "inputs.manifest",
            "outputs_from: manifest needs a file input called manifest",
        ),
    ],
)
def test_a_contract_6_declaration_that_breaks_a_rule_is_refused_saying_which(
    text: str, old: str, new: str, path: str, message: str
) -> None:
    changed = text.replace(old, new)
    assert changed != text

    problems = refused_form(changed)

    assert path in [path_text(problem["path"]) for problem in problems]
    assert message in next(
        problem["message"] for problem in problems if path_text(problem["path"]) == path
    )


ONCE = (
    BASE
    + """\
inputs:
  source: {type: folder, runs: true}
outputs:
  log: {type: text, once: true}
  outcome:
    type: outcome
    once: [compile_error]
    outcomes: {accepted: green, compile_error: purple}
"""
)


def test_an_output_a_batch_step_gives_once_says_so_and_the_outcome_lists_which() -> None:
    declared = parsed(ONCE)

    assert declared.outputs["log"].once is True
    assert declared.outputs["outcome"].once == ("compile_error",)
    assert declared.outputs["outcome"].once_outcomes == ("compile_error",)
    assert declared.outputs["log"].once_outcomes == ()
    plain = parsed(ONCE.replace("    once: [compile_error]\n", ""))
    assert plain.outputs["outcome"].once is None


@pytest.mark.parametrize(
    ("old", "new", "path", "message"),
    [
        (
            "  log: {type: text, once: true}",
            "  log: {type: text, once: [compile_error]}",
            "outputs.log.once",
            "Only the outcome port lists outcomes here. Say true.",
        ),
        (
            "    once: [compile_error]",
            "    once: []",
            "outputs.outcome.once",
            "List at least one outcome, such as compile_error.",
        ),
        (
            "    once: [compile_error]",
            "    once: [compile_error, compile_error]",
            "outputs.outcome.once[1]",
            "already listed",
        ),
        (
            "    once: [compile_error]",
            "    once: [time_limit]",
            "outputs.outcome.once[0]",
            "time_limit is not among the port's outcomes.",
        ),
        (
            "    once: [compile_error]",
            "    once: true",
            "outputs.outcome.once",
            "List the outcomes the step gives once, such as [compile_error].",
        ),
        (
            "  source: {type: folder, runs: true}",
            "  source: {type: folder, runs: true, once: true}",
            "inputs.source.once",
            "This applies only to an output.",
        ),
    ],
)
def test_once_that_breaks_a_rule_is_refused_saying_which(
    old: str, new: str, path: str, message: str
) -> None:
    changed = ONCE.replace(old, new)
    assert changed != ONCE

    problems = refused_form(changed)

    assert path in [path_text(problem["path"]) for problem in problems]
    assert message in next(
        problem["message"] for problem in problems if path_text(problem["path"]) == path
    )


def test_the_time_a_batch_step_takes_once_is_a_limit_of_its_own() -> None:
    limits = "{time_ms: 1, memory_mb: 1, pids: 1, output_mb: 1, gpus: 0}"
    timed = ONCE.replace(limits, limits[:-1] + ", once_time_ms: 40000}")
    assert timed != ONCE

    assert parsed(timed).limits.once_time_ms == 40000
    assert parsed(ONCE).limits.once_time_ms is None
    assert "limits.once_time_ms" in [
        path_text(problem["path"]) for problem in refused_form(timed.replace("40000", "0"))
    ]


def test_a_programs_port_is_called_programs() -> None:
    problems = refused_form(PROGRAMS_V6.replace("  programs:\n    type", "  players:\n    type"))

    assert {
        "path": ("inputs", "players"),
        "message": "A programs port must be called programs.",
    } in (problems)


_LIMITS = "{time_ms: 1, memory_mb: 1, pids: 1, output_mb: 1, gpus: 0}"
FORMS = f"""\
schema_version: 6
command: [run]
{BUILDS}forms:
  one:
    description: Runs one program.
    limits: {_LIMITS}
    inputs:
      program: {{type: text}}
    outputs:
      outcome: {{type: outcome, outcomes: {{finished: green, compile_error: purple}}}}
  several:
    limits: {{time_ms: 2, memory_mb: 1, pids: 1, output_mb: 1, gpus: 0}}
    inputs:
      bundle: {{type: text}}
    outputs:
      outcome: {{type: outcome, outcomes: {{finished: green, compile_error: purple}}}}
"""


def test_a_two_form_declaration_parses() -> None:
    declared = parse_primitive(FORMS)

    assert declared.limits is None and set(declared.forms) == {"one", "several"}
    assert declared.forms["one"].description == "Runs one program."
    assert set(declared.forms["one"].inputs) == {"program"}


def test_a_form_key_at_the_top_beside_forms_is_refused() -> None:
    assert refused(FORMS + f"limits: {_LIMITS}\n") == [
        {
            "path": ("limits",),
            "message": "A primitive gives this on each form, not here.",
        }
    ]


def test_a_form_name_must_be_a_port_name() -> None:
    text = FORMS.replace("  one:\n", "  One:\n")
    [problem] = refused(text)
    assert path_text(problem["path"]) == "forms.One"
    assert problem["message"].startswith("A form's name may use only")


def test_exec_has_at_most_four_forms_and_no_step_fits_two() -> None:
    """`for_step` picks the one form a step's inputs fit: a step fits a form
    when it gives every input the form requires and none it does not
    declare, so two forms clash when each declares every input either
    requires."""
    forms = exec_declaration().forms
    required = {
        name: {key for key, port in form.inputs.items() if not port.optional}
        for name, form in forms.items()
    }

    assert len(forms) <= 4
    for first, second in itertools.combinations(forms, 2):
        given = required[first] | required[second]
        assert not given <= set(forms[first].inputs) & set(forms[second].inputs), (first, second)


def test_a_form_whose_inputs_are_part_of_anothers_is_told_apart_by_what_it_lacks() -> None:
    """As exec's `build` is of `one`: a step giving `program` alone fits
    `several`, and one giving `only` too fits `one`."""
    text = FORMS.replace(
        "      program: {type: text}\n",
        "      program: {type: text}\n      only: {type: text}\n",
        1,
    ).replace("      bundle: {type: text}\n", "      program: {type: text}\n")
    declared = parse_primitive(text)

    one = declared.for_step(("program", "only"), "two")
    several = declared.for_step(("program",), "two")
    assert isinstance(one, PrimitiveDeclaration) and isinstance(several, PrimitiveDeclaration)
    assert (set(one.inputs), set(several.inputs)) == ({"program", "only"}, {"program"})


def test_for_step_picks_the_one_form_the_inputs_fit() -> None:
    declared = parse_primitive(FORMS)
    one = declared.for_step(("program",), "two")
    several = declared.for_step(("bundle",), "two")
    assert isinstance(one, PrimitiveDeclaration) and isinstance(several, PrimitiveDeclaration)
    assert one.forms == {} and set(one.inputs) == {"program"} and one.limits is not None
    assert one.limits.time_ms == 1
    assert several.forms == {} and set(several.inputs) == {"bundle"}
    assert several.limits is not None and several.limits.time_ms == 2


def test_for_step_refuses_inputs_that_fit_no_form() -> None:
    declared = parse_primitive(FORMS)
    none = declared.for_step(("other",), "two")
    assert none == (
        "The step's inputs fit no form of two. "
        "Give every required input of one form and no input it lacks: "
        "one (program), several (bundle)."
    )


def test_only_a_declarations_outcome_port_is_reserved() -> None:
    exec_ = exec_declaration()

    for form in exec_.forms.values():
        assert [name for name, port in form.outputs.items() if port.reserved] == ["outcome"]
    inner = exec_.forms["programs"].inputs["programs"].outputs or {}
    assert not any(port.reserved for port in inner.values())
    step = exec_.for_step(["program", "language", "memory_limit"], "unicon/exec")
    assert isinstance(step, PrimitiveDeclaration) and step.outputs["outcome"].reserved
    assert parsed(BASE + OUTCOME).outputs["outcome"].reserved

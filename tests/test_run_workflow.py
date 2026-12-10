"""The run workflow (SIMPLER-CORE.md 7):
`unicon/classic@v6` and `unicon/interactive@v4` from deploy's dev seed parse
and type against the contract 6 primitives beside this repo, a value of a
manifest is checked against its `program.yaml` and means what that file
says, the ports only contract 6 has take their own shapes, each refusal of
the format and the typing names its path, and what a task's save settles
later is recorded: who controls each program, the values of a manifest the
task gives, the judge's time limit and every place an input is given.
"""

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from forge.domain.blocks.numbers import Better
from forge.domain.port_values import accepted_types
from forge.domain.primitives import DefaultFrom, Port, PrimitiveDeclaration, exec_declaration
from forge.domain.program_manifest import MAX_MANIFEST
from forge.domain.run_workflow import (
    MANIFEST_FROM_STEP,
    Deferred,
    InputManifest,
    RunWorkflowCheck,
    TimeLimitOrder,
    WallLimit,
    WorkflowFiles,
    WorkflowManifest,
    manifest_paths,
)
from forge.domain.types import Type
from forge.domain.workflow_boxes import FlatWorkflow, flatten
from forge.domain.workflow_definition import (
    PIPELINE_STEPS,
    REFERENCE_ALONE,
    BadReference,
    Reference,
    RunWorkflow,
    parse_reference,
    reserved_message,
    run_workflow_of,
)
from forge.domain.yaml_models import (
    InvalidDefinition,
    Problem,
    already_listed,
    load_mapping,
    name_rule,
    path_text,
)
from forge.testing import CLASSIC, CLASSIC_REQUEST, RUN_WORKFLOWS, check_written
from tests.conftest import sibling

CLASSIC_V4 = "unicon/classic@v6"
INTERACTIVE_V2 = "unicon/interactive@v4"
# The request file of each workflow deploy's dev seed makes.
REQUEST = "request.yaml"


@pytest.fixture(scope="module")
def primitives() -> dict[str, PrimitiveDeclaration]:
    """The primitive the two workflows use."""
    return {"unicon/exec": exec_declaration()}


def folder(ref: str) -> Path:
    return sibling("deploy", RUN_WORKFLOWS[ref])


def document(ref: str) -> dict[str, Any]:
    return load_mapping("the workflow", (folder(ref) / REQUEST).read_bytes())


def test_the_fakes_classic_is_the_dev_seeds() -> None:
    assert document(CLASSIC_V4) == CLASSIC_REQUEST
    for name in ("diff/diff.py", "diff/program.yaml"):
        assert CLASSIC[name] == (folder(CLASSIC_V4) / name).read_bytes()


def files(ref: str, extra: Mapping[str, bytes] | None = None) -> WorkflowFiles:
    """The workflow's files in deploy's checkout, with `extra` added by
    path, as a version's commit would hold them.
    """
    top = folder(ref)
    held = {
        str(path.relative_to(top)): path.read_bytes()
        for path in top.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    held.update(extra or {})
    return WorkflowFiles(frozenset(held), held)


def checked(
    primitives: dict[str, PrimitiveDeclaration],
    given: dict[str, Any],
    workflow_files: WorkflowFiles | None,
) -> RunWorkflowCheck:
    return check_written(run_workflow_of(given), primitives, workflow_files)[1]


def problems(
    primitives: dict[str, PrimitiveDeclaration],
    given: dict[str, Any],
    ref: str = CLASSIC_V4,
) -> list[Problem]:
    return checked(primitives, given, files(ref)).problems


def refused(given: dict[str, Any]) -> list[Problem]:
    with pytest.raises(InvalidDefinition) as raised:
        run_workflow_of(given)
    return raised.value.errors


def step(given: dict[str, Any], step_id: str) -> dict[str, Any]:
    found: dict[str, Any] = next(each for each in given["steps"] if each["id"] == step_id)
    return found


# The format


@pytest.mark.parametrize("ref", list(RUN_WORKFLOWS))
def test_each_built_in_run_workflow_parses_and_types(
    primitives: dict[str, PrimitiveDeclaration], ref: str
) -> None:
    workflow = run_workflow_of(document(ref))

    assert isinstance(workflow, RunWorkflow)
    assert check_written(workflow, primitives, files(ref))[1].problems == []


def test_references_read_a_workflows_files_and_a_programs_outputs() -> None:
    assert parse_reference("workflow.diff/") == Reference("workflow", "diff/")
    assert parse_reference("workflow.diff/program.yaml") == Reference(
        "workflow", "diff/program.yaml"
    )
    with pytest.raises(BadReference):
        parse_reference("steps.game.entrant.time_ms")
    # Only forge's flat workflow names a linked step's program in its group.
    entrant = parse_reference("steps.game.entrant.time_ms", flat=True)
    assert entrant == Reference("steps", "game", "time_ms", "entrant")
    assert entrant.port == "entrant.time_ms"
    assert str(entrant) == "${{ steps.game.entrant.time_ms }}"
    assert str(Reference("workflow", "diff/")) == "${{ workflow.diff/ }}"
    for bad in (
        "workflow.",
        "workflow./x",
        "workflow.a//b",
        "workflow.../x",
        "workflow.a/../b",
        "workflow.a\\b",
        "workflow.a\nb",
        "workflow.a\tb",
        "workflow.a\x7fb",
        "workflow. x",
        "workflow.x /y",
        "workflow.diff/ x",
    ):
        with pytest.raises(BadReference):
            parse_reference(bad)


def test_a_bad_reference_lists_the_forms_a_reference_has() -> None:
    for bad in ("secrets.key", "test.input"):
        with pytest.raises(BadReference) as raised:
            parse_reference(bad)
        assert str(raised.value) == (
            f"Unicon cannot read ${{{{ {bad} }}}}. Write ${{{{ inputs.<id> }}}}, "
            "${{ steps.<id>.<output> }} or ${{ workflow.<path> }}."
        )
    with pytest.raises(BadReference) as spaced:
        parse_reference("workflow.diff/ x")
    assert str(spaced.value) == (
        "Unicon cannot read ${{ workflow.diff/ x }}. No part of the path can start or end "
        "with a space."
    )


def test_a_folder_output_is_not_a_column(primitives: dict[str, PrimitiveDeclaration]) -> None:
    given = document(CLASSIC_V4)
    given["outputs"]["output"] = "${{ steps.solution.output }}"

    found = checked(primitives, given, files(CLASSIC_V4))

    assert found.problems == []
    assert "output" not in found.reports
    assert found.outputs["output"].port is not None
    assert found.outputs["output"].port.type is Type.FOLDER
    assert "score" in found.reports


def test_the_compile_log_is_an_output_the_solution_step_gives_once(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    found = checked(primitives, document(CLASSIC_V4), files(CLASSIC_V4))

    assert found.problems == []
    log = found.outputs["log"].port
    assert log is not None and (log.type, log.once) == (Type.TEXT, True)
    outcome = found.steps["solution"].outputs["outcome"]
    assert outcome.once == ("compile_error",)
    assert found.steps["solution"].outputs["output"].once is None


@pytest.mark.parametrize("name", ["outcome", "time_limit"])
def test_a_report_named_outcome_or_like_an_input_is_refused(name: str) -> None:
    given = document(CLASSIC_V4)
    given["outputs"][name] = "${{ steps.solution.time_ms }}"

    [problem] = refused(given)

    assert path_text(problem["path"]) == f"outputs.{name}"
    if name == "time_limit":
        assert "an input of the workflow" in problem["message"]
    else:
        assert problem["message"] == reserved_message(name)


def test_an_input_named_outcome_is_refused() -> None:
    given = document(CLASSIC_V4)
    given["inputs"]["outcome"] = "number"

    [problem] = refused(given)

    assert problem == {"path": ("inputs", "outcome"), "message": reserved_message("outcome")}


def test_an_input_named_for_a_folder_of_the_task_is_refused() -> None:
    given = document(CLASSIC_V4)
    given["inputs"]["public"] = "file"

    [problem] = refused(given)

    assert path_text(problem["path"]) == "inputs.public"
    assert problem["message"].startswith("public/ is a folder of every task")


@pytest.mark.parametrize("name", ["time-limit", "1st", "Code", "_x", "a" * 65])
def test_an_input_is_named_as_a_column_a_formula_names(name: str) -> None:
    given = document(CLASSIC_V4)
    given["inputs"][name] = "number"

    [problem] = refused(given)

    assert path_text(problem["path"]) == f"inputs.{name}"
    assert problem["message"].startswith("An input's name may use at most 64 lower case letters")


@pytest.mark.parametrize("bad", ["Compare", "-compare", "a" * 41])
def test_a_badly_written_step_id_is_refused_at_its_id(bad: str) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["id"] = bad

    assert {"path": ("steps", 1, "id"), "message": name_rule(bad, 40)} in refused(given)


def test_a_step_id_given_twice_is_refused_at_the_second() -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["id"] = "solution"

    assert {"path": ("steps", 1, "id"), "message": already_listed("solution")} in refused(given)


@pytest.mark.parametrize("name", ["run-time", "1st", "Score", "_x", "a" * 65])
def test_a_badly_written_output_name_is_refused_at_the_output(name: str) -> None:
    given = document(CLASSIC_V4)
    given["outputs"][name] = "${{ steps.solution.time_ms }}"

    [problem] = refused(given)

    assert path_text(problem["path"]) == f"outputs.{name}"
    assert problem["message"].startswith("An output's name may use at most 64 lower case")


@pytest.mark.parametrize("name", PIPELINE_STEPS)
def test_a_step_cannot_take_the_name_of_a_step_unicon_adds(name: str) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["id"] = name
    given["outputs"]["score"] = f"${{{{ steps.{name}.score }}}}"

    assert refused(given) == [
        {
            "path": ("steps", 1, "id"),
            "message": f"{name} is the name of a step Unicon adds to a grading beside the "
            "workflow's own, so a workflow step cannot take it. Choose another id.",
        }
    ]


def test_an_unknown_setting_of_a_linked_step_is_refused_at_it(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    step(given, "judge")["with"]["zeta"] = "x"

    assert problems(primitives, given, INTERACTIVE_V2) == [
        {
            "path": ("steps", 1, "with", "zeta"),
            "message": "unicon/exec has no input called zeta. Remove it.",
            "step": "judge",
        },
    ]


# Steps and their ports


def test_a_run_workflow_has_no_test_fields(primitives: dict[str, PrimitiveDeclaration]) -> None:
    given = document(CLASSIC_V4)
    step(given, "solution")["with"]["data"]["input"] = "${{ test.input }}"

    [problem] = problems(primitives, given)

    assert path_text(problem["path"]) == "steps[0].with.data.input"
    assert problem["message"].startswith("Unicon cannot read ${{ test.input }}.")


def test_a_step_output_cannot_raise_a_limit(primitives: dict[str, PrimitiveDeclaration]) -> None:
    given = document(INTERACTIVE_V2)
    step(given, "decide")["with"]["memory_limit"] = "${{ steps.judge.memory_kb }}"
    step(given, "decide")["with"]["cpu_time_limit"] = "${{ steps.entrant.time_ms }}"

    found = problems(primitives, given, INTERACTIVE_V2)

    assert found == [
        {
            "path": ("steps", 2, "with", limit),
            "message": "This value raises a limit, so it must be known when the task is saved.",
            "step": "decide",
        }
        for limit in ("cpu_time_limit", "memory_limit")
    ]


def test_an_optional_output_reaches_only_an_optional_port(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["entry"] = "${{ steps.solution.values_error }}"
    step(given, "solution")["with"]["entry"] = "${{ inputs.language }}"

    assert problems(primitives, given) == []
    step(given, "compare")["with"]["data"]["note"] = "${{ steps.solution.values_error }}"
    assert problems(primitives, given) == [
        {
            "path": ("steps", 1, "with", "data", "note"),
            "message": "A named file is a file or a folder, not text.",
        }
    ]


def test_an_optional_output_or_input_into_a_required_port_is_refused(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    given["inputs"]["dialect"] = {"type": "text", "optional": True}
    step(given, "solution")["with"]["language"] = "${{ inputs.dialect }}"
    step(given, "compare")["with"]["language"] = "${{ steps.solution.values_error }}"

    assert problems(primitives, given) == [
        {
            "path": ("steps", 0, "with", "language"),
            "message": "That input is optional, so it can be given only to an optional port.",
        },
        {
            "path": ("steps", 1, "with", "language"),
            "message": "That output may be missing, so it can be given only to an optional port.",
        },
    ]


def test_an_enum_port_takes_only_its_options(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    given["inputs"]["language"]["options"] = ["c", "pascal"]
    step(given, "compare")["with"]["language"] = "cobol"

    [wired, typed] = problems(primitives, given)

    assert path_text(wired["path"]) == "steps[0].with.language"
    assert wired["message"].startswith("This takes one of c, cpp, ")
    assert wired["message"].endswith(", not pascal.")
    assert path_text(typed["path"]) == "steps[1].with.language"
    assert typed["message"].startswith("This takes one of c, cpp, ")
    assert typed["message"].endswith("ruby.")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("--data ${{ inputs.input }}", REFERENCE_ALONE),
        ("--name ${{ inputs.language", REFERENCE_ALONE),
        ("${{ inputs.input }} and ${{ inputs.answer }}", REFERENCE_ALONE),
    ],
)
def test_a_value_written_into_text_is_refused_at_its_port(
    primitives: dict[str, PrimitiveDeclaration], text: str, message: str
) -> None:
    given = document(CLASSIC_V4)
    given["inputs"]["dialect"] = {"type": "text", "optional": True}
    step(given, "compare")["with"]["entry"] = text

    assert problems(primitives, given) == [
        {"path": ("steps", 1, "with", "entry"), "message": message}
    ]


def test_a_steps_outcome_is_read_neither_as_an_input_nor_as_an_output(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["entry"] = "${{ steps.solution.outcome }}"
    given["outputs"]["ended"] = "${{ steps.solution.outcome }}"

    message = (
        "How solution ended is read as ${{ steps.solution.ended }}; its outcome is the "
        "platform's own."
    )
    assert problems(primitives, given) == [
        {"path": ("steps", 1, "with", "entry"), "message": message},
        {"path": ("outputs", "ended"), "message": message},
    ]


def test_how_a_step_ended_is_an_outcome_output_with_its_words(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    given["outputs"]["ended"] = "${{ steps.solution.ended }}"

    found = checked(primitives, given, files(CLASSIC_V4))

    assert found.problems == []
    ended = found.reports["ended"]
    assert ended.port is not None
    assert (ended.port.type, ended.step, ended.output, ended.self_reported_by) == (
        Type.OUTCOME,
        "solution",
        "ended",
        frozenset(),
    )
    assert ended.port.outcomes == {
        "finished": "green",
        "time_limit": "amber",
        "memory_limit": "amber",
        "output_limit": "amber",
        "crashed": "red",
    }


@pytest.mark.parametrize("raw", ["${{ inputs.time_limit }}", "${{ workflow.diff/diff.py }}", "3"])
def test_an_output_that_names_no_step_output_is_refused(
    primitives: dict[str, PrimitiveDeclaration], raw: str
) -> None:
    given = document(CLASSIC_V4)
    given["outputs"]["extra"] = raw

    assert problems(primitives, given) == [
        {
            "path": ("outputs", "extra"),
            "message": "An output names a step output of this workflow, such as "
            "${{ steps.<id>.<output> }}.",
        }
    ]


# Files of the workflow


def test_a_missing_file_of_the_workflow_is_refused(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["manifest"] = "${{ workflow.missing }}"
    step(given, "compare")["with"]["program"] = ["${{ workflow.missing/ }}"]

    assert problems(primitives, given) == [
        {
            "path": ("steps", 1, "with", "program", 0),
            "message": "The workflow has no folder missing/.",
        },
        {"path": ("steps", 1, "with", "manifest"), "message": "The workflow has no file missing."},
    ]


def test_a_folder_of_the_workflow_is_not_a_file(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["manifest"] = "${{ workflow.diff }}"

    assert problems(primitives, given) == [
        {
            "path": ("steps", 1, "with", "manifest"),
            "message": "diff is a folder of the workflow, not a file. A folder is written with "
            "a / at its end, ${{ workflow.diff/ }}, and given only where a folder is taken.",
        }
    ]
    step(given, "compare")["with"]["manifest"] = "${{ workflow.diff/ }}"
    assert problems(primitives, given) == [
        {"path": ("steps", 1, "with", "manifest"), "message": "This takes a file, not a folder."}
    ]


def test_a_file_fits_a_folder_port_and_is_never_written_into_text(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["program"] = ["${{ workflow.diff/diff.py }}"]
    assert problems(primitives, given) == []

    step(given, "compare")["with"]["entry"] = "--data ${{ workflow.diff/diff.py }}"
    assert problems(primitives, given) == [
        {"path": ("steps", 1, "with", "entry"), "message": REFERENCE_ALONE}
    ]


def test_a_port_that_takes_several_takes_a_list_of_wires_each_checked_on_its_own(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    compare = step(given, "compare")["with"]
    compare["program"] = ["${{ workflow.diff/ }}", "${{ inputs.answer }}"]
    assert problems(primitives, given) == []

    compare["program"] = ["${{ workflow.diff/ }}", "${{ inputs.language }}"]
    compare["entry"] = ["diff.py"]
    assert problems(primitives, given) == [
        {
            "path": ("steps", 1, "with", "program", 1),
            "message": "This takes a folder, not an enum.",
        },
        {
            "path": ("steps", 1, "with", "entry"),
            "message": "Give text, a number, true or false, or a ${{ }} reference, not a list, "
            "a set of settings or nothing.",
        },
    ]

    del compare["entry"]
    wrongs: tuple[object, ...] = ([], "${{ workflow.diff/ }}")
    for wrong in wrongs:
        compare["program"] = wrong
        assert problems(primitives, given) == [
            {
                "path": ("steps", 1, "with", "program"),
                "message": "This takes several values, so give a list of one or more, such as "
                '["${{ inputs.code }}"].',
            }
        ]


@pytest.mark.parametrize(
    ("declared", "accepted"),
    [
        ({"type": "text"}, ("text", "number", "boolean", "enum")),
        ({"type": "folder"}, ("file", "folder")),
        ({"type": "file"}, ("file",)),
        ({"type": "number", "optional": True}, ("number",)),
        ({"type": "enum", "options": ["c", "python"]}, ("enum",)),
        ({"type": "named_files"}, ()),
    ],
)
def test_a_port_accepts_the_types_that_fit_it_under_the_two_widenings(
    declared: dict[str, Any], accepted: tuple[str, ...]
) -> None:
    assert accepted_types(Port.model_validate(declared)) == tuple(Type(each) for each in accepted)


def test_without_its_files_a_workflows_paths_are_checked_for_their_form_alone(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["program"] = ["${{ workflow.elsewhere/ }}"]

    assert checked(primitives, given, None).problems == []


# Manifests and the values they declare


def test_a_value_of_the_diff_script_is_checked_against_its_program_yaml(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    found = checked(primitives, document(CLASSIC_V4), files(CLASSIC_V4))
    score, time_ms = found.reports["score"], found.reports["time_ms"]

    assert found.problems == []
    assert manifest_paths(run_workflow_of(document(CLASSIC_V4))) == {"diff/program.yaml"}
    assert found.steps["compare"].outputs["score"].type is Type.NUMBER
    compare = found.steps["compare"].program
    assert isinstance(compare.manifest, WorkflowManifest)
    assert compare.manifest.path == "diff/program.yaml"
    assert score.made_by == compare
    meaning = score.meaning("unicon/exec")
    assert meaning is not None
    assert (meaning.made_by, meaning.better, meaning.at_least, meaning.at_most) == (
        "diff/program.yaml",
        Better.HIGHER,
        0,
        1,
    )
    meaning = time_ms.meaning("unicon/exec")
    assert meaning is not None
    assert (meaning.made_by, meaning.title, meaning.unit, meaning.better, meaning.at_least) == (
        "unicon/exec",
        "Run time",
        "ms",
        Better.LOWER,
        0,
    )
    assert time_ms.made_by is None


def test_an_output_neither_the_primitive_nor_the_manifest_gives_is_refused_naming_it(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    given["outputs"]["nope"] = "${{ steps.compare.nope }}"

    assert problems(primitives, given) == [
        {
            "path": ("outputs", "nope"),
            "message": "The step compare has no output called nope: neither unicon/exec "
            "gives it nor diff/program.yaml declares it.",
        }
    ]


def test_a_program_yaml_that_does_not_read_is_refused_at_the_manifest_naming_the_file(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    broken = files(CLASSIC_V4, {"diff/program.yaml": b"values:\n  outcome: {}\n"})
    found = checked(primitives, document(CLASSIC_V4), broken)

    assert found.problems == [
        {
            "path": ("steps", 1, "with", "manifest"),
            "message": "diff/program.yaml, at values.outcome: outcome is a name the primitive "
            "running the program gives itself. Give this value another name.",
        }
    ]


def test_a_program_yaml_over_the_size_is_refused_at_the_manifest(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    padded = b"values: {}\n" + b"#" * MAX_MANIFEST
    found = checked(
        primitives, document(CLASSIC_V4), files(CLASSIC_V4, {"diff/program.yaml": padded})
    )

    assert found.problems == [
        {
            "path": ("steps", 1, "with", "manifest"),
            "message": "diff/program.yaml: A program.yaml can be at most 256 KB. Make it smaller.",
        }
    ]


def test_a_manifest_from_a_steps_output_is_refused(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["manifest"] = "${{ steps.solution.output }}"
    del given["outputs"]["verdict"]
    del given["outputs"]["score"]

    assert problems(primitives, given) == [
        {"path": ("steps", 1, "with", "manifest"), "message": MANIFEST_FROM_STEP}
    ]


def test_a_manifest_from_an_input_leaves_its_values_to_the_tasks_save(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    given["inputs"]["checker"] = "file"
    step(given, "compare")["with"]["manifest"] = "${{ inputs.checker }}"
    given["outputs"]["score"] = {"from": "${{ steps.compare.score }}", "unit": "points"}

    found = checked(primitives, given, files(CLASSIC_V4))

    assert found.problems == []
    assert found.deferred == [
        Deferred(("outputs", "verdict"), "compare", None, "verdict", None, False),
        Deferred(("outputs", "score"), "compare", None, "score", None, True),
    ]
    assert found.reports["score"].port is None
    assert found.reports["score"].meaning("unicon/exec") is None
    manifest = found.steps["compare"].program.manifest
    assert isinstance(manifest, InputManifest) and manifest.input == "checker"
    assert "time_ms" in manifest.own_names and "values_error" in manifest.own_names


def test_a_report_of_a_program_the_entrants_code_reaches_records_its_inputs(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["program"] = ["${{ inputs.code }}"]
    step(given, "compare")["with"]["language"] = "${{ inputs.language }}"

    found = checked(primitives, given, files(CLASSIC_V4))

    assert found.problems == []
    assert found.reports["score"].self_reported_by == {"code"}
    assert found.reports["time_ms"].self_reported_by == frozenset()
    # The program alone is code the step runs; the language picks a compiler.
    assert found.steps["solution"].program.controlled_by == {"code"}


def test_an_input_in_the_organisers_program_makes_its_reports_self_reported(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    given["inputs"]["helper"] = {"type": "file"}
    step(given, "compare")["with"]["program"] = ["${{ workflow.diff/ }}", "${{ inputs.helper }}"]

    found = checked(primitives, given, files(CLASSIC_V4))

    assert found.problems == []
    assert found.steps["compare"].program.controlled_by == {"helper"}
    assert found.reports["score"].self_reported_by == {"helper"}
    assert found.reports["verdict"].self_reported_by == {"helper"}


def test_the_values_of_the_organisers_programs_are_not_self_reported(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    found = checked(primitives, document(CLASSIC_V4), files(CLASSIC_V4))

    assert found.problems == []
    assert found.reports["verdict"].made_by == found.steps["compare"].program
    assert found.reports["verdict"].self_reported_by == frozenset()


def test_what_exec_says_of_the_entrants_checker_is_not_self_reported(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["program"] = ["${{ inputs.code }}"]
    step(given, "compare")["with"]["language"] = "${{ inputs.language }}"
    given["outputs"]["why"] = "${{ steps.compare.values_error }}"
    given["outputs"]["ended"] = "${{ steps.compare.ended }}"

    found = checked(primitives, given, files(CLASSIC_V4))

    assert found.problems == []
    assert found.reports["verdict"].self_reported_by == {"code"}
    for name in ("why", "ended"):
        assert found.reports[name].made_by is None
        assert found.reports[name].self_reported_by == frozenset()


def test_a_programs_reports_are_marked_per_program(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    found = checked(primitives, document(INTERACTIVE_V2), files(INTERACTIVE_V2))

    assert found.problems == []
    assert found.steps["entrant+judge"].programs["judge"].controlled_by == {"judge"}
    assert found.steps["entrant+judge"].programs["entrant"].controlled_by == {"code"}
    assert found.steps["decide"].program.controlled_by == frozenset()


def test_a_programs_reports_are_its_outputs_and_may_be_missing(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    step(given, "judge")["with"]["manifest"] = "${{ workflow.judge/program.yaml }}"
    given["outputs"]["score"] = "${{ steps.judge.score }}"
    judge_files = files(
        INTERACTIVE_V2,
        {"judge/program.yaml": b"values:\n  score: {better: higher, at_least: 0, at_most: 1}\n"},
    )

    found = checked(primitives, given, judge_files)

    assert found.problems == []
    score = found.steps["entrant+judge"].outputs["judge.score"]
    assert (score.type, score.optional, score.better) == (Type.NUMBER, True, Better.HIGHER)
    assert found.reports["score"].self_reported_by == {"judge"}
    step(given, "decide")["with"]["cpu_time_limit"] = "${{ steps.judge.score }}"
    given["outputs"]["oops"] = "${{ steps.entrant.score }}"
    assert checked(primitives, given, judge_files).problems == [
        {
            "path": ("steps", 2, "with", "cpu_time_limit"),
            "message": "This value raises a limit, so it must be known when the task is saved.",
            "step": "decide",
        },
        {
            "path": ("outputs", "oops"),
            "message": "The step entrant has no output called score: unicon/exec "
            "gives no score of a program, and entrant is given no manifest that declares one.",
        },
    ]


def test_interactive_v2_records_the_entrant_input_reaching_only_the_entrant_program(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    given["outputs"]["score"] = "${{ steps.judge.score }}"

    found = checked(primitives, given, files(INTERACTIVE_V2))

    assert found.problems == []
    game = found.steps["entrant+judge"]
    entrant, judge = game.programs["entrant"], game.programs["judge"]
    assert entrant.controlled_by == {"code"}
    assert entrant.manifest is None
    assert judge.controlled_by == {"judge"}
    assert isinstance(judge.manifest, InputManifest)
    assert judge.manifest.input == "judge_manifest"
    assert "facts" in judge.manifest.own_names
    assert found.reports["score"].self_reported_by == {"judge"}
    assert found.deferred == [
        Deferred(("outputs", "score"), "entrant+judge", "judge", "score", None)
    ]
    rule = DefaultFrom(input="cpu_time_limit", scale=2, add=1)
    assert found.time_limits == [
        TimeLimitOrder(
            ("steps", 1, "with", "cpu_time_limit"),
            "entrant+judge",
            "judge",
            WallLimit("judge_time_limit", rule),
            "entrant",
            WallLimit("time_limit", rule),
        )
    ]
    assert [use.raises_limit for use in found.uses["judge_time_limit"]] == [True]
    assert [use.path for use in found.uses["input"]] == [("steps", 1, "with", "data", "input")]


def test_a_judges_time_limit_must_be_longer_where_the_save_knows_both(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    programs = {name: step(given, name)["with"] for name in ("entrant", "judge")}
    programs["entrant"]["cpu_time_limit"] = 2
    programs["judge"]["cpu_time_limit"] = 2

    [problem] = problems(primitives, given, INTERACTIVE_V2)

    assert path_text(problem["path"]) == "steps[1].with.cpu_time_limit"
    assert "needs a longer wall time limit than entrant's 5 seconds" in problem["message"]
    programs["judge"]["cpu_time_limit"] = Decimal("4.5")
    assert checked(primitives, given, files(INTERACTIVE_V2)).time_limits == []
    assert problems(primitives, given, INTERACTIVE_V2) == []
    programs["judge"]["cpu_time_limit"] = programs["entrant"]["cpu_time_limit"] = (
        "${{ inputs.time_limit }}"
    )
    assert [
        path_text(problem["path"]) for problem in problems(primitives, given, INTERACTIVE_V2)
    ] == ["steps[1].with.cpu_time_limit"]


def test_a_judge_given_no_time_limit_has_the_wall_limit_of_execs_default(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    programs = {name: step(given, name)["with"] for name in ("entrant", "judge")}
    programs["entrant"]["cpu_time_limit"] = 2
    del programs["judge"]["cpu_time_limit"]

    [problem] = problems(primitives, given, INTERACTIVE_V2)

    assert path_text(problem["path"]) == "steps[1].with"
    assert "needs a longer wall time limit than entrant's 5 seconds" in problem["message"]
    programs["entrant"]["cpu_time_limit"] = 1
    assert problems(primitives, given, INTERACTIVE_V2) == []


def test_a_judge_needs_a_longer_wall_limit_than_the_wall_limit_its_peer_is_given(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    programs = {name: step(given, name)["with"] for name in ("entrant", "judge")}
    del programs["entrant"]["cpu_time_limit"]
    programs["entrant"]["wall_time_limit"] = 60
    programs["judge"]["cpu_time_limit"] = 5

    [problem] = problems(primitives, given, INTERACTIVE_V2)

    assert path_text(problem["path"]) == "steps[1].with.cpu_time_limit"
    assert "needs a longer wall time limit than entrant's 60 seconds" in problem["message"]
    programs["judge"]["cpu_time_limit"] = 30
    assert problems(primitives, given, INTERACTIVE_V2) == []


def test_two_programs_given_manifests_are_not_held_to_each_others_time_limit(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    programs = {name: step(given, name)["with"] for name in ("entrant", "judge")}
    programs["referee"] = {**programs["judge"], "cpu_time_limit": 3}
    given["steps"].insert(2, {"id": "referee", "use": "unicon/exec", "with": programs["referee"]})
    programs["judge"]["cpu_time_limit"] = 3
    programs["entrant"]["cpu_time_limit"] = 1
    given["links"] += ["referee <-> judge"]

    found = checked(primitives, given, files(INTERACTIVE_V2))

    assert found.problems == []
    assert found.time_limits == []
    programs["entrant"]["cpu_time_limit"] = 3
    assert [
        path_text(problem["path"]) for problem in problems(primitives, given, INTERACTIVE_V2)
    ] == [
        "steps[1].with.cpu_time_limit",
        "steps[2].with.cpu_time_limit",
    ]


# Named files, programs and links


@pytest.mark.parametrize("name", [".x", "a/b", "..", ""])
def test_a_named_file_is_called_by_a_plain_name(
    primitives: dict[str, PrimitiveDeclaration], name: str
) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["data"][name] = "${{ inputs.input }}"

    [problem] = problems(primitives, given)

    assert path_text(problem["path"]) == f"steps[1].with.data.{name}"
    assert problem["message"].startswith(f"{name!r} cannot be a file's name.")


def test_a_named_file_may_be_a_folder(primitives: dict[str, PrimitiveDeclaration]) -> None:
    given = document(CLASSIC_V4)
    step(given, "compare")["with"]["data"]["lib"] = "${{ inputs.code }}"

    assert problems(primitives, given) == []


def test_a_linked_step_is_checked_as_its_own_step(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = document(INTERACTIVE_V2)
    step(given, "entrant")["with"]["colour"] = "blue"
    del step(given, "judge")["with"]["program"]

    paths = [path_text(problem["path"]) for problem in problems(primitives, given, INTERACTIVE_V2)]

    assert paths == ["steps[0].with.colour", "steps[1].with.program"]


def test_a_step_reading_a_step_it_is_linked_with_is_refused() -> None:
    given = document(INTERACTIVE_V2)
    step(given, "judge")["with"]["data"]["entrant"] = "${{ steps.entrant.output }}"

    assert flatten(run_workflow_of(given), {}, {}) == [
        {
            "path": ("steps", 1, "with", "data", "entrant"),
            "message": "judge reads entrant, a step it is linked with, and linked steps run at "
            "the same time. Read it in a later step, or through the pipe.",
            "step": "judge",
        }
    ]


def between(given: dict[str, Any], reads: str) -> dict[str, Any]:
    """`given` with a step `prep`, reading `reads`, written between entrant and judge."""
    prep = {
        "id": "prep",
        "use": "unicon/exec",
        "with": {
            "program": ["${{ inputs.judge }}"],
            "language": "python",
            "cpu_time_limit": 1,
            "memory_limit": 64,
            "data": {"read": reads},
        },
    }
    given["steps"].insert(1, prep)
    return given


def run_ids(given: dict[str, Any]) -> list[str]:
    flat = flatten(run_workflow_of(given), {}, {})
    assert isinstance(flat, FlatWorkflow), flat
    return [step.id for step in flat.workflow.steps]


def test_a_step_between_linked_steps_that_they_read_runs_before_them(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = between(document(INTERACTIVE_V2), "${{ inputs.input }}")
    step(given, "judge")["with"]["data"]["prep"] = "${{ steps.prep.output }}"

    assert run_ids(given) == ["prep", "entrant+judge", "decide"]
    assert problems(primitives, given, INTERACTIVE_V2) == []


def test_a_step_between_linked_steps_that_reads_them_runs_after_them(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = between(document(INTERACTIVE_V2), "${{ steps.entrant.facts }}")

    assert run_ids(given) == ["entrant+judge", "prep", "decide"]
    assert problems(primitives, given, INTERACTIVE_V2) == []


def test_a_step_linked_steps_wait_for_that_reads_them_is_refused() -> None:
    given = between(document(INTERACTIVE_V2), "${{ steps.entrant.facts }}")
    step(given, "judge")["with"]["data"]["prep"] = "${{ steps.prep.output }}"

    assert flatten(run_workflow_of(given), {}, {}) == [
        {
            "path": ("steps", 1, "with", "data", "read"),
            "message": "prep reads entrant, which runs together with judge, and they wait for "
            "prep or a step written after it, so no order runs them. Read entrant after them, "
            "or through the pipe.",
            "step": "prep",
        }
    ]


# Sizes


def test_a_sum_or_a_max_over_the_programs_sizes_the_container(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    formed = primitives["unicon/exec"]
    several = formed.for_step(("programs",), "unicon/exec")
    assert isinstance(several, PrimitiveDeclaration)
    exec_ = formed
    programs: dict[str, dict[str, int | Decimal]] = {
        "entrant": {"cpu_time_limit": 1, "memory_limit": 1024},
        "judge": {"cpu_time_limit": Decimal("2.5"), "memory_limit": 64},
    }

    # The programs' memory limits are summed with the form's room of
    # 1024 MB; the compile box, of the largest of their languages, is the
    # other source.
    assert several.item_limits({}, programs) == {
        "time_ms": 16000,
        "memory_mb": 2112,
        "pids": 1056,
        "output_mb": 512,
        "gpus": 0,
    }
    small: dict[str, dict[str, int | Decimal]] = {
        "only": {"cpu_time_limit": Decimal("0.0001"), "memory_limit": 256}
    }
    assert several.item_limits({}, small)["memory_mb"] == 256 + 1024
    kotlin = {"only": {**small["only"], "language": frozenset({"kotlin"})}}
    assert several.item_limits({}, kotlin)["memory_mb"] == 1600 + 64
    assert several.limits is not None
    assert several.item_limits({}) == several.limits.as_mapping()
    one = exec_.for_step(("program", "language", "cpu_time_limit", "memory_limit"), "unicon/exec")
    assert isinstance(one, PrimitiveDeclaration)
    sized = one.item_limits({"cpu_time_limit": 10, "memory_limit": 2048})
    assert (sized["time_ms"], sized["memory_mb"]) == (23000, 2304)
    assert one.item_limits({"cpu_time_limit": 10, "memory_limit": 256})["memory_mb"] == 512

    def memory_mb(*languages: str) -> object:
        given: dict[str, int | frozenset[str]] = {
            "memory_limit": 256,
            "language": frozenset(languages),
        }
        return one.item_limits(given)["memory_mb"]

    # A language's build, beside exec's room, the largest of those it may
    # be, when it is more than the run's.
    assert memory_mb("cpp") == 768
    assert memory_mb("kotlin") == memory_mb("cpp", "kotlin") == 1664
    assert memory_mb("r") == 576
    assert memory_mb("python") == memory_mb("c") == 512


def test_a_limit_is_the_largest_of_its_time_sources_whose_input_is_given(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    formed = primitives["unicon/exec"]
    one = formed.for_step(
        ("program", "language", "cpu_time_limit", "wall_time_limit", "memory_limit"), "unicon/exec"
    )
    several = formed.for_step(("programs",), "unicon/exec")
    assert isinstance(one, PrimitiveDeclaration) and isinstance(several, PrimitiveDeclaration)

    def time_ms(values: dict[str, int]) -> object:
        return one.item_limits({**values, "memory_limit": 256})["time_ms"]

    assert time_ms({"cpu_time_limit": 2, "wall_time_limit": 10}) == 13000
    assert time_ms({"cpu_time_limit": 10, "wall_time_limit": 10}) == 23000
    assert time_ms({"wall_time_limit": 10}) == 13000
    assert time_ms({}) == 7000
    programs: dict[str, dict[str, int | Decimal]] = {
        "entrant": {"cpu_time_limit": 3, "memory_limit": 256},
        "judge": {"wall_time_limit": 10, "memory_limit": 256},
    }
    sized = several.item_limits({}, programs)
    assert sized["time_ms"] == 26000
    del programs["judge"]["wall_time_limit"]
    assert several.item_limits({}, programs)["time_ms"] == 18000


def test_a_step_giving_one_forms_inputs_checks_as_that_form(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    given = {
        "inputs": {"code": "folder"},
        "steps": [
            {
                "id": "run",
                "use": "unicon/exec",
                "with": {
                    "program": ["${{ inputs.code }}"],
                    "language": "python",
                    "memory_limit": 64,
                },
            }
        ],
    }
    found = checked(primitives, given, None)

    assert found.problems == []
    resolved = found.steps["run"].declaration
    assert resolved.forms == {}
    assert set(resolved.inputs) == set(exec_declaration().forms["one"].inputs)
    assert resolved.limits is not None and resolved.limits.time_ms == 7000


def test_a_step_giving_inputs_of_no_one_form_is_refused(
    primitives: dict[str, PrimitiveDeclaration],
) -> None:
    words = (
        "The step's inputs fit no form of unicon/exec. "
        "Give every required input of one form and no input it lacks: "
        "one (environment, program, language, memory_limit), programs (programs), "
        "build (environment, language)."
    )
    neither = {"steps": [{"id": "run", "use": "unicon/exec"}]}
    assert problems(primitives, neither) == [{"path": ("steps", 0, "use"), "message": words}]

"""The workflow request: an empty one has one problem, a reference reads as
owner/name@version, a value is a whole reference or holds no `${{`, a
missing key is refused at its path, and only a number takes a unit.
"""

import copy
from typing import Any

import pytest

from forge.domain.errors import InvalidName
from forge.domain.port_values import stray_units
from forge.domain.workflow_definition import (
    BadReference,
    Reference,
    WorkflowRef,
    parse_workflow_ref,
    run_workflow_of,
    typed_code,
    whole_reference,
)
from forge.domain.yaml_models import InvalidDefinition, Problem, load_mapping, path_text
from forge.testing import CLASSIC_REQUEST


def classic() -> dict[str, Any]:
    return copy.deepcopy(CLASSIC_REQUEST)


def refused(document: dict[str, Any]) -> list[Problem]:
    with pytest.raises(InvalidDefinition) as raised:
        run_workflow_of(document)
    return raised.value.errors


def paths(problems: list[Problem]) -> list[str]:
    return [path_text(problem["path"]) for problem in problems]


# The classic workflow


def test_a_workflow_with_no_steps_has_one_problem() -> None:
    assert refused({"steps": []}) == [
        {
            "path": ("steps",),
            "message": "A workflow needs at least one step. Add one from the tray.",
        }
    ]


# The request


def test_a_missing_key_is_refused_at_its_path() -> None:
    document = classic()
    del document["steps"]

    assert refused(document) == [{"path": ("steps",), "message": "This is required."}]


def test_a_workflow_uses_at_most_32_primitive_versions() -> None:
    steps = "".join(f"  - {{id: s{n}, use: unicon/p{n}@v1}}\n" for n in range(33))

    with pytest.raises(InvalidDefinition) as raised:
        run_workflow_of(load_mapping("the workflow", f"steps:\n{steps}"))

    assert paths(raised.value.errors) == ["steps"]


@pytest.mark.parametrize("kind", ["named_files", "programs", "links"])
def test_a_workflow_input_takes_none_of_a_ports_own_types(kind: str) -> None:
    """`named_files`, `programs` and `links` are a primitive's input ports'
    alone, though they share `Type`.
    """
    document = classic()
    document["inputs"]["extra"] = {"type": kind}

    problems = refused(document)

    assert paths(problems) == ["inputs.extra.type"]


@pytest.mark.parametrize(
    ("kind", "words"),
    [
        ("text", "text"),
        ("boolean", "true or false"),
        ("file", "a file"),
        ("folder", "a folder"),
        ("enum", "one of a list"),
    ],
)
def test_only_a_number_takes_a_unit_and_the_refusal_names_the_input(kind: str, words: str) -> None:
    document = classic()
    document["inputs"]["checker"] = {"type": kind, "title": "Checker", "unit": "seconds"}
    if kind == "enum":
        document["inputs"]["checker"]["options"] = ["exact", "tokens"]

    assert stray_units(run_workflow_of(document)) == [
        {
            "path": ("inputs", "checker", "unit"),
            "message": f"Only a number takes a unit, and checker is {words}. "
            "Remove the unit, or make checker a number.",
        }
    ]


def test_an_input_names_itself_to_the_organisers_form() -> None:
    workflow = run_workflow_of(CLASSIC_REQUEST)
    time_limit = workflow.inputs["time_limit"]

    assert (time_limit.title, time_limit.unit) == ("Time limit", "seconds")
    assert workflow.inputs["code"].unit is None


# References


def test_a_reference_is_owner_name_and_version() -> None:
    ref = parse_workflow_ref("my-org/tunable-eval@1.0.2")
    assert ref == WorkflowRef("my-org", "tunable-eval", "1.0.2")
    assert str(ref) == "my-org/tunable-eval@1.0.2"


@pytest.mark.parametrize(
    "text",
    ["classic", "unicon/classic", "unicon/classic@", "Unicon/classic@v1", "a/b/c@v1", "a/b@-v1"],
)
def test_a_malformed_reference_is_refused(text: str) -> None:
    with pytest.raises(InvalidName):
        parse_workflow_ref(text)


def test_the_references_in_a_value_are_found() -> None:
    assert whole_reference("${{ inputs.time_limit }}") == Reference("inputs", "time_limit")
    assert whole_reference(" ${{inputs.input}} ") == Reference("inputs", "input")
    assert whole_reference("${{ steps.run.output }}") == Reference("steps", "run", "output")
    assert whole_reference("--n ${{ inputs.n }}") is None
    assert str(Reference("steps", "run", "output")) == "${{ steps.run.output }}"


@pytest.mark.parametrize(
    "text",
    [
        "${{ secrets.key }}",
        "${{ inputs }}",
        "${{ steps.run }}",
        "${{ test.input }}",
    ],
)
def test_a_reference_a_workflow_does_not_make_is_refused(text: str) -> None:
    with pytest.raises(BadReference):
        whole_reference(text)


@pytest.mark.parametrize("name", ["run", "results", "images", "environment", "workflow_sha"])
def test_an_input_named_like_one_forge_passes_is_refused(name: str) -> None:
    given = classic()
    given["inputs"][name] = {"type": "text"}
    assert refused(given) == [
        {
            "path": ("inputs", name),
            "message": f"{name} is a name Unicon passes to every workflow itself. Name the "
            "input otherwise.",
        }
    ]


def test_text_holding_a_reference_or_dollar_braces_is_refused() -> None:
    given = {
        "steps": [{"with": {"a": "${{ inputs.n }}", "b": "--n ${{ inputs.n }}", "c": "a ${{"}}],
        "description": "plain {{ text }} and ${x}",
    }
    assert [problem["path"] for problem in typed_code(given, references=True)] == [
        ("steps", 0, "with", "b"),
        ("steps", 0, "with", "c"),
    ]
    assert [problem["path"] for problem in typed_code(given, references=False)] == [
        ("steps", 0, "with", "a"),
        ("steps", 0, "with", "b"),
        ("steps", 0, "with", "c"),
    ]


@pytest.mark.parametrize(
    "path", ["values.yaml", ".forgejo/", ".forgejo/workflows/main.yml", ".github/a.yml"]
)
def test_a_reference_to_a_file_forge_writes_is_refused(path: str) -> None:
    with pytest.raises(BadReference, match="Unicon writes"):
        whole_reference(f"${{{{ workflow.{path} }}}}")
    with pytest.raises(BadReference, match="Unicon writes"):
        whole_reference(f"${{{{ workflow@1.{path} }}}}", flat=True)
    assert whole_reference("${{ workflow.scorer/values.yaml }}") == Reference(
        "workflow", "scorer/values.yaml"
    )

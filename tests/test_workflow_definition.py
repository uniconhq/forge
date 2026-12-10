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
    Pipe,
    Reference,
    WorkflowRef,
    parse_workflow_ref,
    pipes,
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


@pytest.mark.parametrize("name", ["run", "results", "workflow_sha"])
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


# Links


def linked(*links: str, **withs: dict[str, Any]) -> dict[str, Any]:
    """Two exec steps, entrant and judge, a box step, and `links`."""
    run = {"program": ["${{ inputs.code }}"], "language": "python", "memory_limit": 64}
    return {
        "inputs": {"code": {"type": "folder"}},
        "steps": [
            {"id": "entrant", "use": "unicon/exec", "with": {**run, **withs.get("entrant", {})}},
            {"id": "judge", "use": "unicon/exec", "with": {**run, **withs.get("judge", {})}},
            {"id": "boxed", "use": "unicon/classic@v6", "with": {}},
        ],
        "links": list(links),
    }


def test_links_join_two_exec_steps_one_way_or_both() -> None:
    workflow = run_workflow_of(linked("judge -> entrant"))
    assert workflow.link_pairs() == [("judge", "entrant")]
    both = run_workflow_of(linked("entrant <-> judge", judge={"stops_others": True}))
    assert both.link_pairs() == [("entrant", "judge"), ("judge", "entrant")]


def test_each_link_that_cannot_be_is_refused_at_it() -> None:
    found = refused(
        linked(
            "entrant -> nobody",
            "entrant -> boxed",
            "judge -> judge",
            "entrant->judge",
            "entrant <-> judge",
            "judge -> entrant",
        )
    )

    assert found == [
        {
            "path": ("links", 0),
            "message": "nobody is not a step of this workflow, and a link joins two of its steps.",
        },
        {
            "path": ("links", 1),
            "message": "boxed uses unicon/classic@v6, and a link joins steps that use unicon/exec.",
        },
        {"path": ("links", 2), "message": "A link joins two different steps."},
        {
            "path": ("links", 3),
            "message": "Write a link as a -> b, or a <-> b for both ways, a and b two step ids.",
        },
        {
            "path": ("links", 5),
            "message": "judge and entrant are linked above already, and judge <-> entrant "
            "links them both ways.",
        },
    ]


def test_a_one_way_link_and_its_reverse_are_written_as_one_link() -> None:
    [problem] = refused(linked("entrant -> judge", "judge -> entrant"))

    assert problem == {
        "path": ("links", 1),
        "message": "judge and entrant are linked above already, and judge <-> entrant "
        "links them both ways.",
    }


def test_a_linked_steps_id_names_its_pipes() -> None:
    document = linked("entrant -> judge-2")
    document["steps"][1]["id"] = "judge-2"

    [problem] = refused(document)

    assert problem["message"].startswith("A linked step's id names its pipes")


def test_each_link_makes_a_pipe_each_way_it_runs_and_a_draft_s_others_are_skipped() -> None:
    document = linked("judge -> nobody", "broken", "entrant -> judge")

    assert pipes(document) == [
        Pipe(2, "entrant", "judge", "/pipes/to_judge", "/pipes/from_entrant"),
    ]
    assert pipes(linked("entrant <-> judge")) == [
        Pipe(0, "entrant", "judge", "/pipes/to_judge", "/pipes/from_entrant"),
        Pipe(0, "judge", "entrant", "/pipes/to_entrant", "/pipes/from_judge"),
    ]


def test_a_linked_step_is_not_called_wall_clock() -> None:
    document = linked("entrant -> wall_clock")
    document["steps"][1]["id"] = "wall_clock"

    [problem] = refused(document)

    assert problem["message"] == (
        "wall_clock is what Unicon says stopped linked steps that ran out of time. "
        "Rename wall_clock."
    )


def test_a_step_may_be_written_between_linked_steps() -> None:
    document = linked("entrant -> judge")
    document["steps"].insert(1, {**document["steps"][0], "id": "between"})

    run_workflow_of(document)


def test_a_workflow_links_steps_in_its_links_alone() -> None:
    document = linked(entrant={"programs": {}, "links": []}, judge={"stops_others": True})

    assert paths(refused(document)) == [
        "steps[0].with.programs",
        "steps[0].with.links",
        "steps[1].with.stops_others",
    ]


def test_at_most_eight_steps_are_linked_together() -> None:
    document = linked()
    run = document["steps"][0]["with"]
    document["steps"][2:2] = [
        {"id": f"p{number}", "use": "unicon/exec", "with": run} for number in range(8)
    ]
    document["links"] = ["entrant -> judge", *(f"judge -> p{number}" for number in range(6))]
    run_workflow_of(document)
    document["links"].append("judge -> p6")

    [problem] = refused(document)

    assert problem["path"] == ("links",)
    assert problem["message"] == (
        "Linked steps run together, at most 8 at once, and entrant, judge, p0, p1, p2, p3, "
        "p4, p5, p6 are 9. Link fewer."
    )

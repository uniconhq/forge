"""A run workflow using another as a step: the version expands every box
into primitive steps, refuses a workflow that would hold itself, and counts
the cap across the whole expansion.
"""

from pathlib import Path
from typing import Any

import pytest

from forge.domain.errors import NotFound
from forge.domain.identity import AsUser
from forge.domain.run_workflow import WorkflowFiles, check_run_workflow
from forge.domain.sessions import Session
from forge.domain.workflow_boxes import placed
from forge.domain.workflow_definition import RunWorkflow, run_workflow_of
from forge.domain.yaml_models import InvalidDefinition, load_mapping, path_text
from forge.runtime.setup import Setup
from forge.services import sessions, workflows
from forge.services.workflow_boxes import Expanded, expand
from forge.services.workflows import Box, BoxInput, BoxOutput
from forge.testing import workflow_files
from tests.conftest import sibling
from tests.services.conftest import Acme, signed_in

CLASSIC = sibling("deploy", "devseed/workflows/judgekit/classic/v1")

BUILD = """\
inputs:
  code: {type: folder}
  language: {type: enum, options: [c, cpp, java, python]}
steps:
  - id: compile
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: ${{ inputs.language }}
outputs:
  log: ${{ steps.compile.log }}
"""

SOLVE = """\
inputs:
  code: {type: folder}
  language: {type: enum, options: [c, cpp, java, python]}
  input: {type: file}
  time_limit: {type: number}
  memory_limit: {type: number}
steps:
  - id: solution
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: ${{ inputs.language }}
      data:
        input: ${{ inputs.input }}
      cpu_time_limit: ${{ inputs.time_limit }}
      memory_limit: ${{ inputs.memory_limit }}
outputs:
  output: ${{ steps.solution.output }}
  ended: ${{ steps.solution.ended }}
  time_ms: ${{ steps.solution.time_ms }}
  memory_kb: ${{ steps.solution.memory_kb }}
  log: ${{ steps.solution.log }}
"""

JUDGE = """\
inputs:
  output: {type: folder}
  answer: {type: file}
steps:
  - id: compare
    use: unicon/exec
    with:
      program: ["${{ workflow.diff/ }}"]
      language: python
      manifest: ${{ workflow.diff/program.yaml }}
      cpu_time_limit: 3
      memory_limit: 256
      data:
        output: ${{ inputs.output }}
        answer: ${{ inputs.answer }}
outputs:
  verdict: ${{ steps.compare.verdict }}
  score: ${{ steps.compare.score }}
"""

OUTER = """\
inputs:
  code: {type: folder, title: Solution}
  language: {type: enum, options: [c, cpp, java, python], title: Language}
  input: {type: file, title: Input}
  answer: {type: file, title: Answer}
  time_limit: {type: number, title: Time limit, unit: seconds}
  memory_limit: {type: number, title: Memory limit, unit: MB}
steps:
  - id: solve
    use: bob/solve@v1
    with:
      code: ${{ inputs.code }}
      language: ${{ inputs.language }}
      input: ${{ inputs.input }}
      time_limit: ${{ inputs.time_limit }}
      memory_limit: ${{ inputs.memory_limit }}
  - id: judge
    use: bob/judge@v1
    with:
      output: ${{ steps.solve.output }}
      answer: ${{ inputs.answer }}
outputs:
  verdict: ${{ steps.judge.verdict }}
  score: ${{ steps.judge.score }}
  ended: {from: "${{ steps.solve.ended }}", title: How it ended}
  time_ms: {from: "${{ steps.solve.time_ms }}", title: Run time, unit: ms}
  memory_kb: {from: "${{ steps.solve.memory_kb }}", title: Memory used, unit: KB}
  log: {from: "${{ steps.solve.log }}", title: Compile log}
"""

WRAP = """\
inputs:
  output: {type: folder}
  answer: {type: file}
steps:
  - id: wrap
    use: bob/judge@v1
    with:
      output: ${{ inputs.output }}
      answer: ${{ inputs.answer }}
outputs:
  score: ${{ steps.wrap.score }}
"""

SCORED = """\
inputs:
  output: {type: folder}
  answer: {type: file}
steps:
  - id: box
    use: bob/wrap@v1
    with:
      output: ${{ inputs.output }}
      answer: ${{ inputs.answer }}
outputs:
  score: ${{ steps.box.score }}
"""

OPTIONAL = """\
inputs:
  code: {type: folder}
  language: {type: enum, options: [python]}
  note: {type: text, optional: true}
steps:
  - id: whole
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: ${{ inputs.language }}
      entry: ${{ inputs.note }}
"""

COMP = """\
inputs:
  code: {type: folder}
  language: {type: enum, options: [python]}
  note: {type: text}
steps:
  - id: compile
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: ${{ inputs.language }}
      entry: ${{ inputs.note }}
"""

PLAY = """\
inputs:
  code: {type: folder}
  judge: {type: folder}
  manifest: {type: file}
  time_limit: {type: number}
  judge_time_limit: {type: number}
steps:
  - id: entrant
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: python
      cpu_time_limit: ${{ inputs.time_limit }}
      memory_limit: 256
  - id: judge
    use: unicon/exec
    with:
      program: ["${{ inputs.judge }}"]
      language: python
      manifest: ${{ inputs.manifest }}
      cpu_time_limit: ${{ inputs.judge_time_limit }}
      memory_limit: 256
links: [entrant <-> judge]
"""

LEAF = """\
steps:
  - id: run
    use: unicon/exec
    with:
      program: ["${{ workflow.leaf/ }}"]
      language: python
"""
LEAF_FILES = {"leaf/main.py": b"print(1)\n"}


def _held(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


async def _own(setup: Setup, acme: Acme) -> Session:
    bob = await signed_in(setup, acme.fake, 8)
    return bob


async def _expanded(setup: Setup, bob: Session, text: str) -> Expanded:
    async with setup.unit_of_work() as ctx:
        reader = AsUser(bob.user_id, await sessions.credential_for(ctx, bob.id))
        return await expand(ctx, reader, _run(text), own=None)


async def _version(
    setup: Setup,
    acme: Acme,
    bob: Session,
    name: str,
    text: str,
    extra: dict[str, bytes] | None = None,
    version: str = "v1",
) -> None:
    if ("bob", f"{name}.workflow") not in acme.fake.state.repos:
        await workflows.create(setup, bob, "bob", name)
    repo = acme.fake.state.repos[("bob", f"{name}.workflow")]
    acme.fake.state.commit(repo, workflow_files(text, **(extra or {})), "copy", 8)
    await workflows.create_version(setup, bob, "bob", name, version)


def _request(text: str) -> dict[str, Any]:
    return load_mapping("the workflow", text)


def _run(text: str) -> RunWorkflow:
    return run_workflow_of(_request(text))


async def test_a_boxed_classic_matches_the_flat_one_but_for_paths_and_the_pin(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "solve", SOLVE)
    judge_files = {
        path: content for path, content in _held(CLASSIC).items() if path != "request.yaml"
    }
    await _version(setup, acme, bob, "judge", JUDGE, judge_files)
    await _version(setup, acme, bob, "outer", OUTER)

    expanded = await _expanded(setup, bob, OUTER)
    assert expanded.problems == []
    assert expanded.flat is not None
    flat = expanded.flat
    assert [step.id for step in flat.workflow.steps] == ["solve/solution", "judge/compare"]
    assert flat.pins == ("bob/solve@v1", "bob/judge@v1")
    compare = flat.workflow.steps[1].with_
    assert compare["program"] == ["${{ workflow@2.diff/ }}"]
    assert compare["manifest"] == "${{ workflow@2.diff/program.yaml }}"
    assert compare["data"]["output"] == "${{ steps.solve/solution.output }}"
    assert flat.workflow.steps[0].with_["program"] == ["${{ inputs.code }}"]
    assert flat.workflow.outputs["score"] == "${{ steps.judge/compare.score }}"

    classic = _held(CLASSIC)
    classic_files = WorkflowFiles(
        frozenset(classic),
        {path: content for path, content in classic.items() if path.endswith("program.yaml")},
    )
    classic_check = check_run_workflow(
        _run(classic["request.yaml"].decode()), expanded.primitives, classic_files
    )
    boxed = placed(
        check_run_workflow(
            flat.workflow,
            expanded.primitives,
            None,
            inner_files=expanded.inner_files,
            boxes=flat.boxes,
            flat=True,
        ),
        flat,
    )
    assert classic_check.problems == []
    assert boxed.problems == []
    renamed = {"solution": "solve/solution", "compare": "judge/compare"}
    for name, report in classic_check.reports.items():
        got = boxed.reports[name]
        assert got.step == renamed.get(report.step, report.step)
        assert got.output == report.output
        assert got.port == report.port
        assert got.title == report.title
        assert got.unit == report.unit


async def test_an_output_read_through_two_boxes_keeps_the_ports_meaning(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    judge_files = {
        path: content for path, content in _held(CLASSIC).items() if path != "request.yaml"
    }
    await _version(setup, acme, bob, "judge", JUDGE, judge_files)
    await _version(setup, acme, bob, "wrap", WRAP)
    await _version(setup, acme, bob, "scored", SCORED)

    expanded = await _expanded(setup, bob, SCORED)
    assert expanded.flat is not None and expanded.problems == []
    checked = check_run_workflow(
        expanded.flat.workflow,
        expanded.primitives,
        None,
        inner_files=expanded.inner_files,
        boxes=expanded.flat.boxes,
        flat=True,
    )
    assert checked.problems == []
    classic = _held(CLASSIC)
    classic_files = WorkflowFiles(
        frozenset(classic),
        {path: content for path, content in classic.items() if path.endswith("program.yaml")},
    )
    classic_check = check_run_workflow(
        _run(classic["request.yaml"].decode()), expanded.primitives, classic_files
    )
    assert checked.outputs["score"].port == classic_check.reports["score"].port
    assert checked.outputs["score"].step == "box/wrap/compare"


async def test_an_optional_input_left_out_drops_the_port(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "optional", OPTIONAL)
    outer = """\
inputs:
  code: {type: folder}
steps:
  - id: build
    use: bob/optional@v1
    with:
      code: ${{ inputs.code }}
      language: python
"""
    await _version(setup, acme, bob, "caller", outer)
    expanded = await _expanded(setup, bob, outer)
    assert expanded.flat is not None and expanded.problems == []
    assert "entry" not in expanded.flat.workflow.steps[0].with_


async def test_a_loop_of_two_is_refused_at_the_outer_box_naming_the_path(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "a", LEAF, LEAF_FILES)
    await _version(setup, acme, bob, "b", "steps:\n  - id: back\n    use: bob/a@v1\n", version="v2")
    closing = "steps:\n  - id: inner\n    use: bob/b@v2\n"
    repo = acme.fake.state.repos[("bob", "a.workflow")]
    acme.fake.state.commit(repo, workflow_files(closing), "loop", 8)

    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "a", "v2")

    assert refused.value.errors == [
        {
            "path": ("steps", 0, "use"),
            "message": (
                "`inner/back` uses bob/a@v1, and bob/a is already on that path, so the "
                "workflow would hold itself."
            ),
            "step": "inner/back",
        }
    ]


async def test_a_chain_of_calls_deeper_than_four_is_refused_at_the_step_that_goes_past(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "e", LEAF, LEAF_FILES)
    for name, step, inner in [
        ("d", "fifth", "e"),
        ("c", "fourth", "d"),
        ("b", "third", "c"),
        ("a", "second", "b"),
    ]:
        await _version(setup, acme, bob, name, f"steps:\n  - id: {step}\n    use: bob/{inner}@v1\n")
    four_deep = "steps:\n  - id: first\n    use: bob/b@v1\n"
    assert await workflows.check(setup, bob, _request(four_deep)) == ()

    five_deep = "steps:\n  - id: before\n    use: bob/e@v1\n  - id: first\n    use: bob/a@v1\n"
    with pytest.raises(InvalidDefinition) as refused:
        await _version(setup, acme, bob, "top", five_deep)

    assert refused.value.errors == [
        {
            "path": ("steps", 1, "use"),
            "message": (
                "`first/second/third/fourth/fifth` uses bob/e@v1, which nests workflows 5 deep, "
                "and a workflow may nest them at most 4 deep."
            ),
            "step": "first/second/third/fourth/fifth",
        }
    ]


async def test_a_workflow_holding_itself_is_refused_when_the_check_names_it(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    made = await workflows.create(setup, bob, "bob", "held")
    await _version(setup, acme, bob, "held", LEAF, LEAF_FILES)
    draft = "steps:\n  - id: again\n    use: bob/held@v1\n"
    assert await workflows.check(setup, bob, _request(draft)) == ()

    found = await workflows.check(setup, bob, _request(draft), workflow=made.id)
    message = (
        "`again` uses bob/held@v1, and bob/held is already on that path, so the workflow "
        "would hold itself."
    )
    assert found == ({"path": ("steps", 0, "use"), "message": message, "step": "again"},)
    repo = acme.fake.state.repos[("bob", "held.workflow")]
    acme.fake.state.commit(repo, workflow_files(draft), "self", 8)
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "held", "v2")
    assert refused.value.errors == [
        {"path": ("steps", 0, "use"), "message": message, "step": "again"}
    ]


async def test_a_box_that_cannot_be_opened_is_refused(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    missing = "steps:\n  - id: box\n    use: bob/missing@v1\n"
    opened = await workflows.check(setup, bob, _request(missing))
    assert opened == (
        {
            "path": ("steps", 0, "use"),
            "message": (
                "Unicon cannot open bob/missing@v1: there is no such primitive or workflow "
                "at that version."
            ),
        },
    )


async def test_a_box_with_is_refused_for_an_unknown_key_a_missing_one_and_a_bad_value(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "build", BUILD)

    unknown = """\
inputs:
  code: {type: folder}
steps:
  - id: build
    use: bob/build@v1
    with:
      code: ${{ inputs.code }}
      language: python
      extra: 1
"""
    missing = """\
inputs:
  code: {type: folder}
steps:
  - id: build
    use: bob/build@v1
    with:
      language: python
"""
    unfit = """\
inputs:
  code: {type: folder}
steps:
  - id: build
    use: bob/build@v1
    with:
      code: 1
      language: python
"""
    assert await workflows.check(setup, bob, _request(unknown)) == (
        {
            "path": ("steps", 0, "with", "extra"),
            "message": "extra is not an input of bob/build@v1, whose inputs are code, language.",
        },
    )
    assert await workflows.check(setup, bob, _request(missing)) == (
        {
            "path": ("steps", 0, "with", "code"),
            "message": "build gives no value for code, which bob/build@v1 needs.",
        },
    )
    assert await workflows.check(setup, bob, _request(unfit)) == (
        {
            "path": ("steps", 0, "with", "code"),
            "message": "This takes a folder, not a number.",
        },
        {
            "path": ("steps", 0),
            "message": "In `build/compile`: This takes a folder, not a number.",
            "step": "build/compile",
        },
    )


async def test_a_problem_inside_a_box_names_the_step_and_the_outer_box(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "comp", COMP)
    outer = """\
inputs:
  code: {type: folder}
steps:
  - id: build
    use: bob/comp@v1
    with:
      code: ${{ inputs.code }}
      language: python
      note: ${{ steps.nope.program }}
"""
    found = await workflows.check(setup, bob, _request(outer))
    inside = [problem for problem in found if problem.get("step") == "build/compile"]
    assert inside == [
        {
            "path": ("steps", 0),
            "message": "In `build/compile`: There is no step called nope before this one.",
            "step": "build/compile",
        }
    ]


async def test_a_written_workflow_pin_is_refused(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    text = """\
steps:
  - id: compile
    use: unicon/exec
    with:
      program: ["${{ workflow@1.src/ }}"]
      language: python
"""
    found = await workflows.check(setup, bob, _request(text))
    assert [path_text(problem["path"]) for problem in found] == ["steps[0].with.program[0]"]
    assert "workflow@1.src/" in found[0]["message"]


async def test_steps_linked_inside_a_box_run_as_one_step(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "play", PLAY)
    outer = """\
inputs:
  code: {type: folder}
  judge: {type: folder}
  manifest: {type: file}
  time_limit: {type: number}
  judge_time_limit: {type: number}
steps:
  - id: play
    use: bob/play@v1
    with:
      code: ${{ inputs.code }}
      judge: ${{ inputs.judge }}
      manifest: ${{ inputs.manifest }}
      time_limit: ${{ inputs.time_limit }}
      judge_time_limit: ${{ inputs.judge_time_limit }}
"""
    await _version(setup, acme, bob, "match", outer)
    expanded = await _expanded(setup, bob, outer)
    assert expanded.flat is not None and expanded.problems == []
    [game] = expanded.flat.workflow.steps
    assert game.id == "play/entrant+judge"
    assert expanded.flat.linked == {"play/entrant+judge": ("play/entrant", "play/judge")}
    assert set(game.with_["programs"]) == {"entrant", "judge"}
    assert game.with_["links"] == ["entrant -> judge", "judge -> entrant"]
    assert game.with_["programs"]["entrant"]["program"] == ["${{ inputs.code }}"]


async def test_the_cap_counts_every_use_of_the_expansion(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    for number in range(1, 32):
        await _version(setup, acme, bob, "leaf", LEAF, LEAF_FILES, f"v{number}")
    steps = "\n".join(f"  - id: n{number}\n    use: bob/leaf@v{number}" for number in range(1, 31))
    await _version(setup, acme, bob, "wide", f"steps:\n{steps}\n")
    outer = "steps:\n  - id: box\n    use: bob/wide@v1\n  - id: extra\n    use: bob/leaf@v31\n"
    found = await workflows.check(setup, bob, _request(outer))
    assert found == (
        {
            "path": ("steps",),
            "message": (
                "Expanded, this workflow uses 33 different workflow versions and primitives, "
                "and at most 32 are allowed. Use fewer."
            ),
        },
    )


TIMED = """\
description: |
  Compiles a solution and runs it once,
  under a second.
inputs:
  code: {type: folder, title: Solution}
  language: {type: enum, options: [python], title: Language}
  note: {type: text, optional: true, title: Note}
steps:
  - id: run
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: ${{ inputs.language }}
      entry: ${{ inputs.note }}
      cpu_time_limit: 1
      memory_limit: 256
outputs:
  log: ${{ steps.run.log }}
  time_ms: ${{ steps.run.time_ms }}
  ended: ${{ steps.run.ended }}
"""


async def test_a_run_workflow_version_is_a_box_with_its_inputs_and_outputs(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "timed", TIMED)
    await _version(setup, acme, bob, "timed", TIMED + "\n", version="v2")

    face = await workflows.box(setup, bob, "bob/timed@v1")
    later = await workflows.box(setup, bob, "bob/timed@v2")

    assert face == Box(
        True,
        (
            BoxInput("code", "folder", None, False, "Solution", None, ("file", "folder")),
            BoxInput("language", "enum", ("python",), False, "Language", None, ("enum",)),
            BoxInput(
                "note", "text", None, True, "Note", None, ("text", "number", "boolean", "enum")
            ),
        ),
        (
            BoxOutput("log", "text", None, None, None, None, None, "text", True),
            BoxOutput("time_ms", "number", None, None, "lower", 0, None, "number"),
            BoxOutput(
                "ended",
                "outcome",
                None,
                None,
                None,
                None,
                None,
                "text",
                outcomes={
                    "finished": "green",
                    "time_limit": "amber",
                    "memory_limit": "amber",
                    "output_limit": "amber",
                    "crashed": "red",
                },
            ),
        ),
        "v2",
        "Compiles a solution and runs it once,\nunder a second.\n",
    )
    assert later.newer_version is None


async def test_an_output_is_once_when_its_port_says_or_its_step_reads_no_repeated_input(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "timed", TIMED)

    alone = await workflows.box(setup, bob, "bob/timed@v1", repeated=())
    repeated = await workflows.box(setup, bob, "bob/timed@v1", repeated=("note",))

    # The compile log is the same for every item; the run time is the
    # step's, done for each run once it reads a repeated input.
    assert [(output.name, output.once) for output in alone.outputs] == [
        ("log", True),
        ("time_ms", True),
        ("ended", True),
    ]
    assert [(output.name, output.once) for output in repeated.outputs] == [
        ("log", True),
        ("time_ms", False),
        ("ended", False),
    ]


async def test_a_box_of_a_version_there_is_not_is_not_found(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "timed", TIMED)
    ada = await signed_in(setup, acme.fake, 7)

    assert (await workflows.box(setup, ada, "bob/timed@v1")).inputs
    with pytest.raises(NotFound, match="There is no workflow bob/timed@v2 that you can read"):
        await workflows.box(setup, ada, "bob/timed@v2")


PAIR = """\
inputs:
  sub: {type: folder}
steps:
  - id: x
    use: unicon/exec
    with:
      program: ["${{ workflow.leaf/ }}"]
      language: python
      memory_limit: 64
  - id: y
    use: unicon/exec
    with:
      program: ["${{ workflow.leaf/ }}"]
      language: python
      memory_limit: 64
      data: {sub: "${{ inputs.sub }}"}
outputs:
  out: ${{ steps.x.output }}
"""

AROUND = """\
inputs:
  code: {type: folder}
steps:
  - id: entrant
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: python
      memory_limit: 64
  - id: helper
    use: bob/pair@v1
    with:
      sub: ${{ steps.entrant.output }}
  - id: judge
    use: unicon/exec
    with:
      program: ["${{ inputs.code }}"]
      language: python
      memory_limit: 64
links: [entrant <-> judge]
"""


async def test_a_box_reading_linked_steps_runs_after_them(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "pair", PAIR, LEAF_FILES)
    expanded = await _expanded(setup, bob, AROUND)
    assert expanded.flat is not None and expanded.problems == []
    assert [step.id for step in expanded.flat.workflow.steps] == [
        "entrant+judge",
        "helper/x",
        "helper/y",
    ]
    assert await workflows.check(setup, bob, _request(AROUND)) == ()


async def test_a_box_linked_steps_wait_for_that_reads_them_is_refused(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await _version(setup, acme, bob, "pair", PAIR, LEAF_FILES)
    outer = AROUND.replace("links:", '      data: {h: "${{ steps.helper.out }}"}\nlinks:')
    assert await workflows.check(setup, bob, _request(outer)) == (
        {
            "path": ("steps", 1, "with", "sub"),
            "message": "helper reads entrant, which runs together with judge, and they wait for "
            "helper or a step written after it, so no order runs them. Read entrant after them, "
            "or through the pipe.",
            "step": "helper",
        },
    )

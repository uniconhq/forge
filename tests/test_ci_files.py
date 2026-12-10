"""The files forge builds from a request (6.2, 6.3, 6.7, 6.8): each
fixture's files as written down beside this test, a version's request read
back from its two files, nothing people typed in a Forgejo file, the data
a task's `task.yaml` holds, and no job holding a token but the job token
and its grading's own.

Set `UNICON_WRITE_GOLDEN=1` to write the fixtures afresh, then read them.
"""

import os
import subprocess
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from forge.domain import exact_json
from forge.domain.ci_files.facts import size_problems, task_facts
from forge.domain.ci_files.jobs import (
    FILES_TOO_LARGE,
    LFS_PULL,
    PORT_ENV,
    PREFIX,
    TYPES_ENV,
    VALUE_MAX,
)
from forge.domain.ci_files.main_file import (
    LOCK_FILE,
    MAIN_FILE,
    MainFacts,
    WorkflowUse,
    called,
    identifier_problems,
    read_request,
    version_problems,
    workflow_files,
)
from forge.domain.ci_files.task_file import (
    GRADE_PATH,
    SAVE_PATH,
    SCORE_PATH,
    Call,
    Pinned,
    TaskFacts,
    build_task,
    read_task,
)
from forge.domain.content import blob_id, named_by
from forge.domain.definitions import task_of
from forge.domain.definitions.basics import TASK_FILE
from forge.domain.environment import (
    PLATFORMS,
    TASK_SET,
    Environment,
    EnvironmentLock,
    LanguageLock,
    own_set,
)
from forge.domain.grading import PLATFORM_MACHINE
from forge.domain.primitives import exec_declaration
from forge.domain.run_plan import (
    EXEC_USE,
    FileFact,
    RunPlan,
    files_named,
    plan_runs,
)
from forge.domain.run_plan.environment_plan import asked_of, fitted, with_environment
from forge.domain.run_task import RunTask, check_run_task
from forge.domain.run_workflow import WorkflowFiles, check_run_workflow
from forge.domain.workflow_definition import VALUES_FILE, run_workflow_of
from forge.domain.yaml_models import dump_yaml, load_mapping, load_yaml
from forge.services.workflow_boxes import primitive_use
from forge.testing import classic_task

GOLDEN = Path(__file__).parent / "fixtures" / "ci_files"
TESTING_DATA = Path(__file__).parent.parent / "forge" / "testing_data"
CLASSIC = load_mapping("the workflow", (TESTING_DATA / "classic" / "request.yaml").read_bytes())
CLASSIC_FILES = {
    str(path.relative_to(TESTING_DATA / "classic")): path.read_bytes()
    for path in (TESTING_DATA / "classic").rglob("*")
    if path.is_file()
}
EXEC = primitive_use(exec_declaration())
USES: dict[str, Any] = {"unicon/exec": EXEC}
WORKFLOW = WorkflowUse("unicon/classic.workflow", "a" * 40)
INNER = WorkflowUse("acme/inner.workflow", "b" * 40)
MAIN_FACTS = MainFacts("unicon/classic.workflow", USES)
BOX = {
    "description": "Runs the inner workflow, then counts its words.",
    "inputs": {"code": {"type": "folder", "title": "Code"}, "name": {"type": "text"}},
    "steps": [
        {
            "id": "box",
            "use": "acme/inner@v1",
            "with": {"source": "${{ inputs.code }}", "n": 3, "label": "${{ inputs.name }}"},
        },
        {
            "id": "count",
            "use": "unicon/exec",
            "with": {
                "program": ["${{ workflow.count/ }}"],
                "language": "python",
                "data": {"text": "${{ steps.box.result }}"},
                "memory_limit": 256,
            },
        },
    ],
    "outputs": {"words": {"from": "${{ steps.count.output }}", "title": "Words"}},
}
INNER_TYPES = {"acme/inner@v1": {"source": "folder", "n": "number", "label": "text"}}
INNER_REQUEST = {
    "inputs": {"source": {"type": "folder"}, "n": {"type": "number"}},
    "steps": [{"id": "run", "use": "unicon/exec", "with": {"program": ["${{ inputs.source }}"]}}],
    "outputs": {"result": "${{ steps.run.output }}"},
}
VALUE_TASK = """\
name: Mean
workflow: unicon/classic@v6
inputs:
  code: {entrant: {label: Your solution}}
  language: {entrant: {options: [python]}}
  time_limit: 2
  memory_limit: 256
runs:
  - {input: 1.in, answer: 1.ans}
scoring:
  values:
    mean: {block: exec, program: programs/mean/, language: python, over: {runs: all}}
  show:
    always: {values: [mean]}
"""
MEAN_MANIFEST = b"values:\n  mean: {better: higher, at_least: 0.5}\n"
ODD = 'UNICON_END\n\u0085\u2028\u2029 it\'s "$HOME" {{ x }} \\ yes'


def _built(request: Mapping[str, Any], facts: TaskFacts) -> dict[str, bytes]:
    return {path: content for path, content in build_task(request, facts).items() if content}


def _golden(case: str, files: Mapping[str, bytes]) -> None:
    folder = GOLDEN / case
    if os.environ.get("UNICON_WRITE_GOLDEN"):
        for path, content in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_bytes(content)
    written = {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }
    assert written == dict(files)


SUBMISSION_TOKEN = "${{ fromJSON(inputs.run).submission_token }}"


def test_no_job_holds_a_token_but_the_job_token_and_its_gradings_own() -> None:
    """And every checkout of another repo names its `ref`."""
    files = sorted(GOLDEN.rglob("*.yml"))
    assert files
    for path in files:
        text = path.read_text()
        assert "secrets" not in text, path
        for job in (yaml.safe_load(text).get("jobs") or {}).values():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/checkout@"):
                    given = step["with"]
                    assert given.get("token", SUBMISSION_TOKEN) == SUBMISSION_TOKEN, path
                    assert "repository" not in given or given.get("ref"), path


def test_a_checkout_of_another_repo_with_the_job_token_fetches_its_lfs_files_with_none() -> None:
    """Forgejo refuses a job token the LFS files of any repo but the job's
    own, so such a checkout fetches none and a fetch with no credential
    follows it; every other checkout fetches its LFS files itself."""
    pulled = 0
    for path in sorted(GOLDEN.rglob("*.yml")):
        for job in (yaml.safe_load(path.read_text()).get("jobs") or {}).values():
            steps = job.get("steps", [])
            for index, step in enumerate(steps):
                if not step.get("uses", "").startswith("actions/checkout@"):
                    continue
                given = step["with"]
                other = "repository" in given and "token" not in given
                assert given["lfs"] is not other, path
                if other:
                    pulled += 1
                    follow = steps[index + 1]
                    assert follow["run"] == LFS_PULL.format(path=given["path"]), path
                    assert follow.get("if") == step.get("if"), path
    assert pulled


def test_every_exec_job_gives_every_input_its_form_requires() -> None:
    """exec's tests run these jobs as they stand."""
    forms = exec_declaration().forms.values()
    found = 0
    for path in sorted(GOLDEN.rglob("*.yml")):
        for job in (yaml.safe_load(path.read_text()).get("jobs") or {}).values():
            for step in job.get("steps", []):
                env = step.get("env", {})
                if TYPES_ENV not in env:
                    continue
                found += 1
                given = {
                    name.removeprefix(PORT_ENV).split("/")[0]
                    for name in env
                    if name.startswith(PORT_ENV)
                }
                assert any(
                    {key for key, port in form.inputs.items() if not port.optional}
                    <= given
                    <= set(form.inputs)
                    for form in forms
                ), (path, given)
    assert found


def _fact(content: bytes) -> FileFact:
    return FileFact(size=len(content), blob=blob_id(content))


def _planned(request: Mapping[str, Any], files: Mapping[str, bytes]) -> tuple[RunPlan, RunTask]:
    """The plan a save makes of `request` over the classic workflow."""
    primitives = {EXEC_USE: exec_declaration()}
    workflow = run_workflow_of(CLASSIC)
    held = CLASSIC_FILES
    checked = check_run_workflow(workflow, primitives, WorkflowFiles(frozenset(held), held))
    definition = task_of(request)
    found = check_run_task(
        definition,
        workflow,
        checked,
        frozenset(files),
        {path: content for path, content in files.items() if path.endswith("program.yaml")},
        previous=None,
        submitted=False,
        machine=PLATFORM_MACHINE,
    )
    assert found.task is not None, found.problems
    named = files_named(workflow, found.task)
    planned = plan_runs(
        definition,
        workflow,
        checked,
        found.task,
        ref=str(definition.workflow),
        workflow_id="w1",
        commit=WORKFLOW.sha,
        task_files={
            path: _fact(files[path]) for entry in named.task for path in named_by(files, entry)
        },
        workflow_files={
            path: _fact(held[path]) for entry in named.workflow for path in named_by(held, entry)
        },
        machine=PLATFORM_MACHINE,
    )
    assert planned.plan is not None, planned.problems
    return planned.plan, found.task


def _saved(request: dict[str, Any], files: Mapping[str, bytes]) -> tuple[dict[str, Any], TaskFacts]:
    """`request`'s facts worked out from its plan and a lock of what each
    set asks for, as a save does."""
    plan, task = _planned(request, files)
    asked = asked_of(plan, task_of(request).environment, task.entrant)
    lock = EnvironmentLock(
        sets={
            key: {
                platform: {
                    language: LanguageLock(asked=entry, picked=f"{language} 1", fingerprint="f")
                    for language, entry in environment.requirements().items()
                }
                for platform in PLATFORMS
            }
            for key, environment in asked.items()
        }
    )
    built = fitted(plan, lock, task.entrant, PLATFORM_MACHINE)
    assert built.plan is not None, built.problems
    facts = task_facts(
        built.plan,
        task,
        workflow=WORKFLOW,
        declarations=CLASSIC["inputs"],
        pins=(WORKFLOW,),
        exec_use=EXEC,
        lock=lock,
        results_origin="http://machines.test:3900",
    )
    return request, facts


def _classic_task() -> tuple[dict[str, Any], TaskFacts]:
    return _saved(*classic_task("Sum of Two"))


def _check_task() -> tuple[dict[str, Any], TaskFacts]:
    """The starter task with a check naming its folder without a `/`."""
    request, files = classic_task("Sum of Two")
    request["checks"] = [
        {"submit": {"code": "checks/good", "language": "python"}, "expect": {"score": 1}}
    ]
    return _saved(request, {**files, "checks/good/main.py": b"print(3)\n"})


def _value_files() -> tuple[dict[str, Any], dict[str, bytes]]:
    _, files = classic_task("Mean")
    files = {
        **files,
        "programs/mean/main.py": b"print(1)\n",
        "programs/mean/program.yaml": MEAN_MANIFEST,
    }
    return load_mapping(TASK_FILE, VALUE_TASK), files


def _value_task() -> tuple[dict[str, Any], TaskFacts]:
    return _saved(*_value_files())


def _doc(content: bytes) -> dict[str, Any]:
    document = load_yaml(content)
    assert isinstance(document, dict)
    return document


def _jobs(content: bytes) -> dict[str, Any]:
    jobs: dict[str, Any] = _doc(content)["jobs"]
    return jobs


def _prep(job: Mapping[str, Any]) -> dict[str, str]:
    """The variables a step job hands exec."""
    env: dict[str, str] = next(step for step in job["steps"] if TYPES_ENV in step.get("env", {}))[
        "env"
    ]
    return env


def test_the_classic_workflows_files_are_as_written_down() -> None:
    files = workflow_files(CLASSIC, MAIN_FACTS)
    _golden("classic-workflow", files)


def test_a_workflow_that_calls_another_by_commit_is_as_written_down() -> None:
    facts = MainFacts("acme/outer.workflow", {**USES, "acme/inner@v1": INNER})
    files = workflow_files(BOX, facts)
    call = _jobs(files[MAIN_FILE])["box"]
    assert call["name"] == "acme/inner@v1"
    assert call["uses"] == f"acme/inner.workflow/{MAIN_FILE}@{INNER.sha}"
    assert call["with"]["prefix"] == "${{ inputs.prefix }}box."
    assert call["with"]["n"] == '"3"'
    assert "secrets" not in call
    count = _jobs(files[MAIN_FILE])["count"]
    assert count["needs"] == ["box"]
    assert _prep(count)["PORT_data/text"] == "${{ needs.box.outputs.result }}"
    _golden("box-workflow", files)


def test_the_classic_tasks_files_are_as_written_down() -> None:
    files = _built(*_classic_task())
    assert list(_jobs(files[SAVE_PATH])) == ["build-compare"]
    assert SCORE_PATH not in files
    _golden("classic-task", files)


def test_a_task_with_a_check_calls_the_workflow_for_it_at_the_save() -> None:
    files = _built(*_check_task())
    call = _jobs(files[SAVE_PATH])["c1"]
    assert call["needs"] == ["build-compare"]
    assert call["with"]["prefix"] == "c1-"
    assert "images" not in call["with"]
    assert call["with"]["code"] == '{"task": "/checks/good/"}'
    assert call["with"]["language"] == '"python"'
    assert call["with"]["input"] == _jobs(files[GRADE_PATH])["grade"]["with"]["input"]
    _golden("check-task", files)


def test_a_task_with_a_value_program_builds_it_at_the_save_and_runs_it_in_score_yml() -> None:
    files = _built(*_value_task())
    score = _jobs(files[SCORE_PATH])
    assert list(score) == ["fetch", "exec-mean"]
    assert score["exec-mean"]["needs"] == ["fetch"]
    assert list(_jobs(files[SAVE_PATH])) == ["build-compare", "build-mean"]
    ports = _prep(score["exec-mean"])
    assert ports["PORT_manifest"] == '{"task": "/programs/mean/program.yaml"}'
    assert exact_json.loads(ports["PORT_data/runs.json"]) == {
        "runs": [run.id for run in _planned(*_value_files())[0].runs]
    }
    _golden("value-task", files)


LINKED: dict[str, Any] = {
    "steps": [
        {"id": "entrant", "use": "unicon/exec", "with": {"memory_limit": 64}},
        {
            "id": "judge",
            "use": "unicon/exec",
            "with": {"stops_others": True, "memory_limit": 64},
        },
        {
            "id": "after",
            "use": "unicon/exec",
            "with": {"data": {"facts": "${{ steps.judge.facts }}"}},
        },
    ],
    "links": ["entrant <-> judge"],
    "outputs": {"time": "${{ steps.entrant.time_ms }}"},
}
"""Two linked steps, read on by a later step and an output."""


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(CLASSIC, id="classic"),
        pytest.param(BOX, id="box"),
        pytest.param({"steps": []}, id="empty"),
        pytest.param(
            {"steps": [{"id": "a", "with": {}}, {"use": "unicon/exec", "with": {}}]}, id="half"
        ),
        pytest.param({"steps": [{"id": "a", "with": {"files": {"x": "one"}}}]}, id="nested"),
        pytest.param(
            {
                "steps": [
                    {
                        "id": "a",
                        "use": "unicon/exec",
                        "with": {"cpu_time_limit": 1.5, "entry": "2", "x": None},
                    }
                ]
            },
            id="typed",
        ),
        pytest.param(LINKED, id="linked"),
        pytest.param(
            {**LINKED, "steps": [LINKED["steps"][i] for i in (0, 2, 1)]}, id="linked apart"
        ),
        pytest.param(
            {**LINKED, "steps": [LINKED["steps"][i] for i in (2, 0, 1)]}, id="linked after"
        ),
        pytest.param(
            {**LINKED, "steps": [LINKED["steps"][i] for i in (0, 0, 1)]}, id="linked twice"
        ),
        pytest.param(
            {"steps": [], "outputs": {"score": "${{ steps.a.b }}", "odd": "words"}}, id="outputs"
        ),
        pytest.param(
            {
                "steps": [
                    {
                        "id": "a",
                        "use": "unicon/exec@v9",
                        "with": {"cpu_time_limit": 2, "stops_others": True, "entry": "2"},
                    }
                ]
            },
            id="unresolved",
        ),
    ],
)
def test_a_versions_request_reads_back_from_its_two_files(request_: dict[str, Any]) -> None:
    facts = MainFacts("acme/outer.workflow", {**USES, "acme/inner@v1": INNER})
    files = workflow_files(request_, facts)
    assert read_request(files[MAIN_FILE], files[VALUES_FILE], INNER_TYPES) == request_


def test_linked_steps_run_as_one_job_whose_outputs_later_jobs_read() -> None:
    files = workflow_files(LINKED, MAIN_FACTS)
    jobs = _jobs(files[MAIN_FILE])
    assert [job["name"] for job in jobs.values()] == [
        f"{PREFIX}entrant+judge",
        f"{PREFIX}after",
    ]
    ports = _prep(jobs["_1"])
    assert exact_json.loads(ports["PORT_links"]) == ["entrant -> judge", "judge -> entrant"]
    assert ports["PORT_programs/judge/stops_others"] == '"true"'
    after = _prep(jobs["after"])
    assert exact_json.loads(after["PORT_data/facts"]) == {
        "step": f"{PREFIX}entrant+judge",
        "output": "judge.facts",
    }


def test_linked_steps_written_around_a_step_run_where_what_they_read_is_done() -> None:
    prep = {"id": "prep", "use": "unicon/exec", "with": {"memory_limit": 64}}
    judge = {**LINKED["steps"][1], "with": {"data": {"prep": "${{ steps.prep.facts }}"}}}
    request = {**LINKED, "steps": [LINKED["steps"][0], prep, judge, LINKED["steps"][2]]}

    files = workflow_files(request, MAIN_FACTS)

    assert [job["name"] for job in _jobs(files[MAIN_FILE]).values()] == [
        f"{PREFIX}prep",
        f"{PREFIX}entrant+judge",
        f"{PREFIX}after",
    ]
    assert read_request(files[MAIN_FILE], files[VALUES_FILE]) == request


def test_a_value_typed_into_a_nested_workflow_reads_back_as_the_type_it_declares() -> None:
    facts = MainFacts("acme/outer.workflow", {**USES, "acme/inner@v1": INNER})
    boxes = {"steps": [{"id": "box", "use": "acme/inner@v1", "with": {"n": 3}}]}
    files = workflow_files(boxes, facts)
    assert called(files[MAIN_FILE]) == ["acme/inner@v1"]
    assert read_request(files[MAIN_FILE], files[VALUES_FILE], INNER_TYPES) == boxes
    unread = read_request(files[MAIN_FILE], files[VALUES_FILE])
    assert unread["steps"][0]["with"] == {"n": "3"}


def test_a_typed_value_reaches_main_yml_only_as_one_json_text_in_its_port() -> None:
    request = {
        "description": ODD,
        "inputs": {"n": {"type": "text", "title": ODD}},
        "steps": [
            {
                "id": "a",
                "use": "unicon/exec",
                "with": {"entry": ODD, "language": "${{ inputs.n }}"},
            }
        ],
        "outputs": {"out": {"from": "${{ steps.a.output }}", "title": ODD}},
    }
    files = workflow_files(request, MAIN_FACTS)
    assert _prep(_jobs(files[MAIN_FILE])["a"])["PORT_entry"] == exact_json.dumps(ODD)
    assert files[MAIN_FILE].count(b"UNICON_END") == 1
    assert read_request(files[MAIN_FILE], files[VALUES_FILE]) == request


@pytest.mark.parametrize(
    ("raw", "where"),
    [
        pytest.param({"steps": [{"id": "A b"}]}, ("steps", 0, "id"), id="id"),
        pytest.param({"steps": [{"use": "not a ref"}]}, ("steps", 0, "use"), id="use"),
        pytest.param({"steps": [{"with": {"a b": 1}}]}, ("steps", 0, "with", "a b"), id="port"),
        pytest.param(
            {"steps": [{"with": {"files": {"x'": 1}}}]},
            ("steps", 0, "with", "files", "x'"),
            id="file",
        ),
        pytest.param({"outputs": {"Bad": "x"}}, ("outputs", "Bad"), id="output"),
        pytest.param(
            {"steps": [{"with": {"a": '${{ steps.a"b.out }}'}}]},
            ("steps", 0, "with", "a"),
            id="quoted-step",
        ),
        pytest.param(
            {"steps": [{"with": {"a": {"b": ["${{ steps.a.p q.out }}"]}}}]},
            ("steps", 0, "with", "a", "b", 0),
            id="spaced-program",
        ),
        pytest.param(
            {"outputs": {"out": {"from": "${{ steps.a.o\u2028ut }}"}}},
            ("outputs", "out", "from"),
            id="u2028-output",
        ),
        pytest.param(
            {"outputs": {"out": "${{ steps.a'.out }}"}}, ("outputs", "out"), id="output-reference"
        ),
        pytest.param({"inputs": {"run": "text"}}, ("inputs", "run"), id="forge-input"),
        pytest.param({"inputs": {"Code": "text"}}, ("inputs", "Code"), id="input"),
        pytest.param(
            {"steps": [{"with": {"a": "${{ inputs.B }}"}}]},
            ("steps", 0, "with", "a"),
            id="input-reference",
        ),
        pytest.param(
            {"steps": [{"with": {"a": ["x", "${{ inputs.b }}"]}}]},
            ("steps", 0, "with", "a", 1),
            id="reference-in-list",
        ),
        pytest.param(
            {"steps": [{"with": {"a": "x" * VALUE_MAX}}]},
            ("steps", 0, "with", "a"),
            id="too-large",
        ),
    ],
)
def test_a_draft_may_not_name_what_main_yml_cannot_hold(
    raw: dict[str, Any], where: tuple[Any, ...]
) -> None:
    assert [problem["path"] for problem in identifier_problems(raw)] == [where]


def test_a_reference_is_an_item_only_of_a_port_that_takes_several() -> None:
    raw = {
        "steps": [
            {
                "use": "unicon/exec",
                "with": {
                    "program": ["${{ workflow.a/ }}", "${{ inputs.b }}"],
                    "programs": {"p": {"program": ["${{ inputs.b }}"]}},
                    "links": ["${{ inputs.b }}"],
                },
            }
        ]
    }
    assert [problem["path"] for problem in identifier_problems(raw)] == [
        ("steps", 0, "with", "links", 0)
    ]


def test_a_port_that_takes_several_writes_each_item_as_its_own_port_and_reads_back() -> None:
    request = {
        "inputs": {"code": {"type": "folder"}, "helper": {"type": "file"}},
        "steps": [
            {
                "id": "a",
                "use": "unicon/exec",
                "with": {
                    "program": ["${{ inputs.code }}", "${{ inputs.helper }}"],
                    "language": "python",
                },
            },
            {
                "id": "b",
                "use": "unicon/exec",
                "with": {
                    "programs": {
                        "p": {"program": ["${{ workflow.p/ }}", "${{ steps.a.output }}"]},
                    },
                },
            },
        ],
    }
    files = workflow_files(request, MAIN_FACTS)
    one, several = _prep(_jobs(files[MAIN_FILE])["a"]), _prep(_jobs(files[MAIN_FILE])["b"])
    assert (one["PORT_program/0"], one["PORT_program/1"]) == (
        "${{ inputs.code }}",
        "${{ inputs.helper }}",
    )
    assert "PORT_program" not in one
    assert several["PORT_programs/p/program/0"] == '{"workflow": "/p/"}'
    assert several["PORT_programs/p/program/1"] == (
        '{"step": "${{ inputs.prefix }}a", "output": "output"}'
    )
    assert read_request(files[MAIN_FILE], files[VALUES_FILE]) == request


def test_data_named_by_digits_reads_back_as_named_files() -> None:
    request = {
        "inputs": {"a": {"type": "file"}, "b": {"type": "file"}},
        "steps": [
            {
                "id": "a",
                "use": "unicon/exec",
                "with": {
                    "program": ["${{ workflow.p/ }}"],
                    "language": "python",
                    "data": {"0": "${{ inputs.a }}", "1": "${{ inputs.b }}"},
                },
            },
        ],
    }
    files = workflow_files(request, MAIN_FACTS)
    assert read_request(files[MAIN_FILE], files[VALUES_FILE]) == request


def test_data_named_environment_reads_back_and_only_the_lock_port_is_dropped() -> None:
    request = {
        "inputs": {"a": {"type": "file"}},
        "steps": [
            {
                "id": "a",
                "use": "unicon/exec",
                "with": {
                    "program": ["${{ workflow.p/ }}"],
                    "language": "python",
                    "data": {"environment": "${{ inputs.a }}"},
                },
            },
        ],
    }
    files = workflow_files(request, MAIN_FACTS)
    assert read_request(files[MAIN_FILE], files[VALUES_FILE]) == request


def test_a_version_may_not_pass_its_own_files_to_a_box() -> None:
    request = {
        "steps": [{"id": "box", "use": "acme/inner@v1", "with": {"d": "${{ workflow.d/ }}"}}]
    }
    problems = version_problems(request, frozenset({"acme/inner@v1"}))
    assert [problem["path"] for problem in problems] == [("steps", 0, "with", "d")]


def test_a_version_may_not_pass_its_own_files_to_a_box_inside_a_list() -> None:
    given = {"d": ["${{ inputs.code }}", "${{ workflow.d/ }}"]}
    request = {"steps": [{"id": "box", "use": "acme/inner@v1", "with": given}]}
    problems = version_problems(request, frozenset({"acme/inner@v1"}))
    assert [problem["path"] for problem in problems] == [("steps", 0, "with", "d", 1)]


def test_a_tasks_facts_come_from_its_plan_and_task_yaml_holds_none_of_grade_yml() -> None:
    request, _ = classic_task("Sum of Two")
    _, facts = _classic_task()

    assert [job.path for job in facts.builds] == ["build-compare"]
    assert facts.grade.values == {
        "code": '{"entrant": "code"}',
        "language": '{"entrant": "language"}',
        "input": '{"task": ["/1.in"]}',
        "answer": '{"task": ["/1.ans"]}',
        "time_limit": '"2"',
        "memory_limit": '"256"',
    }
    assert size_problems(facts, task_of(request)) == []
    files = _built(request, facts)
    held = load_mapping(TASK_FILE, files[TASK_FILE])
    assert list(held) == ["name", "inputs", "scoring"]
    assert list(held["inputs"]) == ["code", "language"]
    pinned = Pinned("unicon/classic@v6", CLASSIC["inputs"])
    assert read_task(files[TASK_FILE], None, files[GRADE_PATH], pinned).request == request


def test_a_draft_whose_workflow_is_not_pinned_keeps_its_whole_request_in_task_yaml() -> None:
    request, _ = classic_task("Sum of Two")
    files = _built(request, TaskFacts())
    assert load_mapping(TASK_FILE, files[TASK_FILE]) == request
    assert read_task(files[TASK_FILE], None, files[GRADE_PATH], None).request == request


def test_parts_and_typed_values_read_back_from_grade_yml() -> None:
    request = load_mapping(
        TASK_FILE,
        b"""\
name: Tour
workflow: unicon/classic@v6
inputs:
  code: {entrant: {parts: [{title: Small}, {}]}}
  language: python
  time_limit: 2.5
  memory_limit: 256
runs:
  - {input: 1.in, answer: 1.ans, code: 1}
  - {input: 1.in, answer: 2.ans, code: 2}
scoring:
  values:
    total: {block: count, over: {runs: all}}
""",
    )
    facts = TaskFacts(
        workflow=WORKFLOW,
        grade=Call(
            {
                "code": '{"entrant": "code", "part": [1, 2]}',
                "language": '"python"',
                "input": '{"task": ["/1.in", "/1.in"]}',
                "answer": '{"task": ["/1.ans", "/2.ans"]}',
                "time_limit": '"2.5"',
                "memory_limit": '"256"',
            }
        ),
    )
    files = _built(request, facts)
    assert "language" not in load_mapping(TASK_FILE, files[TASK_FILE])["inputs"]
    pinned = Pinned("unicon/classic@v6", CLASSIC["inputs"])
    assert read_task(files[TASK_FILE], None, files[GRADE_PATH], pinned).request == request


def test_a_value_over_the_most_a_step_takes_is_refused_where_the_task_gives_it() -> None:
    request, facts = _check_task()
    many = exact_json.dumps({"task": ["/" + "x" * 100] * (VALUE_MAX // 100)})
    grade = replace(facts.grade, values={**facts.grade.values, "input": many})
    check = replace(facts.checks[0], values={**facts.checks[0].values, "input": many, "code": many})
    problems = size_problems(replace(facts, grade=grade, checks=[check]), task_of(request))
    assert [problem["path"] for problem in problems] == [
        ("runs",),
        ("inputs",),
        ("checks", 0, "submit", "code"),
    ]


def test_task_files_over_what_one_checkout_takes_together_are_refused() -> None:
    request, facts = _check_task()
    half = exact_json.dumps({"task": ["/" + "x" * 100] * (VALUE_MAX // 200)})
    grade = replace(facts.grade, values={**facts.grade.values, "input": half})
    check = replace(facts.checks[0], values={**grade.values, "answer": half})
    assert size_problems(replace(facts, grade=grade), task_of(request)) == []
    problems = size_problems(replace(facts, grade=grade, checks=[check]), task_of(request))
    assert problems == [{"path": ("checks", 0, "submit"), "message": FILES_TOO_LARGE}]


def test_the_lock_is_a_task_file_and_each_exec_step_reads_its_own_set() -> None:
    """A build of the workflow's own program reads the workflow's set, keyed
    by what it asks for, and no call passes the lock."""
    request, files = classic_task("Sum of Two")
    plan, task = _planned(request, files)
    python = LanguageLock(asked={}, picked="python 3.13", fingerprint="f")
    lock = EnvironmentLock(
        sets={
            key: {platform: {"python": python} for platform in PLATFORMS}
            for key in (TASK_SET, own_set(None))
        }
    )
    facts = task_facts(
        with_environment(plan, lock, task.entrant),
        task,
        workflow=WORKFLOW,
        declarations=CLASSIC["inputs"],
        pins=(WORKFLOW,),
        exec_use=EXEC,
        lock=lock,
        results_origin="http://machines.test:3900",
    )
    built = _built(request, facts)
    assert exact_json.loads(built[LOCK_FILE]) == lock.model_dump(mode="json")
    assert "environment" not in _jobs(built[GRADE_PATH])["grade"]["with"]
    assert _prep(_jobs(built[SAVE_PATH])["build-compare"])["PORT_environment"] == (
        exact_json.dumps({"task": "/lock.json", "set": own_set(None)})
    )
    assert read_task(built[TASK_FILE], built[LOCK_FILE]).lock == lock.model_dump(mode="json")
    assert LOCK_FILE not in _built(request, replace(facts, lock=None))


@pytest.mark.parametrize(
    ("results", "fetched"),
    [
        ("http://machines.test:3900/unicon-results/results/1/runs.json?X-Amz=1", True),
        ("file:///proc/self/environ", False),
        ("http://machines.test:39000/unicon-results/runs.json", False),
        ("http://machines.test:3900.evil.test/runs.json", False),
        ("http://machines.test:3900@evil.test/runs.json", False),
        ("http://169.254.169.254/latest/meta-data/", False),
        ("", False),
    ],
)
def test_fetch_takes_the_runs_file_only_from_the_stores_origin(
    tmp_path: Path, results: str, fetched: bool
) -> None:
    """`score.yml`'s `fetch` run by `sh`, with a stand-in `curl` that
    writes down what it was given."""
    step = _jobs(_built(*_value_task())[SCORE_PATH])["fetch"]["steps"][0]
    (tmp_path / "curl").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > curl.args\n')
    (tmp_path / "curl").chmod(0o755)
    env = {**step["env"], "RESULTS": results, "PATH": f"{tmp_path}:/usr/bin:/bin"}

    done = subprocess.run(["sh", "-ec", step["run"]], cwd=tmp_path, env=env, check=False)

    assert (done.returncode == 0) is fetched
    assert (tmp_path / "curl.args").exists() is fetched
    if fetched:
        args = (tmp_path / "curl.args").read_text().splitlines()
        assert args[args.index("--proto") + 1] == "=http"
        assert args[args.index("--max-redirs") + 1] == "0"
        assert args[-1] == results


def _uses(document: object) -> list[str]:
    found: list[str] = []
    if isinstance(document, dict):
        for key, value in document.items():
            if key == "uses" and isinstance(value, str):
                found.append(value)
            found += _uses(value)
    elif isinstance(document, list):
        for each in document:
            found += _uses(each)
    return found


def test_every_file_runs_our_actions_at_main_and_mints_no_token() -> None:
    files = {
        **workflow_files(CLASSIC, MAIN_FACTS),
        **_built(*_value_task()),
        **_built(*_check_task()),
    }
    for path, content in files.items():
        if not path.endswith(".yml"):
            continue
        assert b"enable-openid-connect" not in content
        assert b"retention-days" not in content
        assert b"container:\n      image" not in content
        for uses in _uses(load_yaml(content)):
            assert uses.endswith("@main") or "/.forgejo/workflows/main.yml@" in uses, uses


@pytest.mark.parametrize(
    "value",
    [
        "yes",
        "on",
        "No",
        "~",
        "null",
        "2026-11-14",
        "0o7",
        "1_000",
        "0x1F",
        ".inf",
        "1e3",
        "12:30",
        "\u2028",
        "\u0085",
    ],
)
def test_a_text_reads_back_as_text_in_yaml_1_1_and_1_2(value: str) -> None:
    written = dump_yaml({"value": value})
    assert load_yaml(written) == {"value": value}
    assert yaml.safe_load(written) == {"value": value}
    assert written.isascii()


def test_a_workflows_packages_are_kept_and_key_its_own_programs_set() -> None:
    environment = {"python": {"packages": ["six"]}}
    request = {
        "environment": environment,
        "steps": [
            {
                "id": "a",
                "use": "unicon/exec",
                "with": {"program": ["${{ workflow.check/ }}"], "language": "python"},
            }
        ],
    }
    files = workflow_files(request, MAIN_FACTS)
    assert read_request(files[MAIN_FILE], files[VALUES_FILE]) == request
    assert exact_json.loads(_prep(_jobs(files[MAIN_FILE])["a"])["PORT_environment"]) == {
        "task": "/lock.json",
        "set": own_set(Environment.model_validate(environment)),
    }


def test_a_draft_whose_environment_is_not_valid_gives_its_own_programs_no_lock() -> None:
    request = {
        "environment": {"python": {"packages": "six"}},
        "steps": [
            {
                "id": "a",
                "use": "unicon/exec",
                "with": {"program": ["${{ workflow.check/ }}"], "language": "python"},
            }
        ],
    }
    files = workflow_files(request, MAIN_FACTS)
    assert "PORT_environment" not in _prep(_jobs(files[MAIN_FILE])["a"])
    assert read_request(files[MAIN_FILE], files[VALUES_FILE]) == request

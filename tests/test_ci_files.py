"""The files forge builds from a request (6.2, 6.3, 6.7, 6.8): each
fixture's files as written down beside this test, a version's request read
back from its two files, nothing people typed in a Forgejo file, and the
data a task's `task.yaml` holds.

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
from forge.domain.ci_files.jobs import FILES_TOO_LARGE, VALUE_MAX
from forge.domain.ci_files.main_file import (
    MAIN_FILE,
    MainFacts,
    WorkflowUse,
    build_main,
    build_values,
    called,
    copy_path,
    copy_root,
    identifier_problems,
    pinned_images,
    read_request,
    version_problems,
    workflow_files,
)
from forge.domain.ci_files.task_file import (
    GRADE_PATH,
    LOCK_FILE,
    SAVE_PATH,
    SCORE_PATH,
    Call,
    CopyUse,
    Pinned,
    TaskFacts,
    build_task,
    read_task,
)
from forge.domain.content import blob_id, named_by
from forge.domain.definitions import task_of
from forge.domain.definitions.basics import TASK_FILE
from forge.domain.grading import PLATFORM_MACHINE
from forge.domain.primitives import parse_primitive
from forge.domain.run_plan import (
    PROGRAM_USES,
    FileFact,
    RunPlan,
    files_named,
    plan_runs,
)
from forge.domain.run_task import RunTask, check_run_task
from forge.domain.run_workflow import WorkflowFiles, check_run_workflow
from forge.domain.workflow_definition import VALUES_FILE, run_workflow_of
from forge.domain.yaml_models import dump_yaml, load_mapping, load_yaml
from forge.services.workflow_boxes import primitive_use
from forge.testing import PRIMITIVES, classic_task

GOLDEN = Path(__file__).parent / "fixtures" / "ci_files"
TESTING_DATA = Path(__file__).parent.parent / "forge" / "testing_data"
CLASSIC = load_mapping("the workflow", (TESTING_DATA / "classic" / "request.yaml").read_bytes())
CLASSIC_FILES = {
    str(path.relative_to(TESTING_DATA / "classic")): path.read_bytes()
    for path in (TESTING_DATA / "classic").rglob("*")
    if path.is_file()
}
EXEC = replace(
    primitive_use(parse_primitive(PRIMITIVES["unicon/exec@v4"])),
    image="ghcr.io/uniconhq/exec@sha256:" + "1" * 64,
    command=("unicon-exec", "run"),
)
USES: dict[str, Any] = {"unicon/exec@v4": EXEC}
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
            "use": "unicon/exec@v4",
            "with": {
                "source": "${{ workflow.count/ }}",
                "language": "python",
                "stdin": "${{ steps.box.result }}",
            },
        },
    ],
    "outputs": {"words": {"from": "${{ steps.count.output }}", "title": "Words"}},
}
INNER_TYPES = {"acme/inner@v1": {"source": "folder", "n": "number", "label": "text"}}
INNER_REQUEST = {
    "inputs": {"source": {"type": "folder"}, "n": {"type": "number"}},
    "steps": [{"id": "run", "use": "unicon/exec@v4", "with": {"source": "${{ inputs.source }}"}}],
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
tests:
  - {input: 1.in, answer: 1.ans}
scoring:
  values:
    mean: {block: exec, program: programs/mean/, language: python, over: {runs: all}}
  show:
    always: {values: [mean]}
"""
MEAN_MANIFEST = b"reports:\n  mean: {better: higher, at_least: 0.5}\n"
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


def _fact(content: bytes) -> FileFact:
    return FileFact(size=len(content), blob=blob_id(content))


def _planned(request: Mapping[str, Any], files: Mapping[str, bytes]) -> tuple[RunPlan, RunTask]:
    """The plan a save makes of `request` over the classic workflow."""
    primitives = {use: parse_primitive(text) for use, text in PRIMITIVES.items()}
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
        secrets=frozenset(),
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
        images={step.id: primitives[str(step.use)].image for step in workflow.steps},
        machine=PLATFORM_MACHINE,
        programs={use: primitives[use] for use in PROGRAM_USES if use in primitives},
    )
    assert planned.plan is not None, planned.problems
    return planned.plan, found.task


def _saved(
    request: dict[str, Any],
    files: Mapping[str, bytes],
    workflow: WorkflowUse | CopyUse = WORKFLOW,
) -> tuple[dict[str, Any], TaskFacts]:
    """`request`'s facts worked out from its plan, as a save does."""
    plan, task = _planned(request, files)
    facts = task_facts(
        plan,
        task,
        workflow=workflow,
        declarations=CLASSIC["inputs"],
        pins=(WORKFLOW,),
        uses=USES,
        lock=None,
        results_origin="http://machines.test:3900",
    )
    return request, facts


def _classic_task(workflow: WorkflowUse | CopyUse = WORKFLOW) -> tuple[dict[str, Any], TaskFacts]:
    return _saved(*classic_task("Sum of Two"), workflow)


def _check_task() -> tuple[dict[str, Any], TaskFacts]:
    """The starter task with a check naming its folder without a `/`."""
    request, files = classic_task("Sum of Two")
    request["checks"] = [
        {"submit": {"code": "checks/good", "language": "python"}, "expect": {"verdict": "accepted"}}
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
    """A step job's `unicon-step prepare` variables."""
    env: dict[str, str] = next(step for step in job["steps"] if step.get("id") == "prep")["env"]
    return env


def test_the_classic_workflows_files_are_as_written_down() -> None:
    files = workflow_files(CLASSIC, MAIN_FACTS)
    # Each step's image is pinned by digest in the version itself.
    assert pinned_images(files[MAIN_FILE]) == {"solution": EXEC.image, "compare": EXEC.image}
    _golden("classic-workflow", files)


def test_a_workflow_that_calls_another_by_commit_is_as_written_down() -> None:
    facts = MainFacts("acme/outer.workflow", {**USES, "acme/inner@v1": INNER})
    files = workflow_files(BOX, facts)
    call = _jobs(files[MAIN_FILE])["box"]
    assert call["name"] == "acme/inner@v1"
    assert call["uses"] == f"acme/inner.workflow/{MAIN_FILE}@{INNER.sha}"
    assert call["with"]["prefix"] == "${{ inputs.prefix }}box."
    assert call["with"]["n"] == '"3"'
    assert call["secrets"] == "inherit"
    count = _jobs(files[MAIN_FILE])["count"]
    assert count["needs"] == ["box"]
    assert _prep(count)["PORT_stdin"] == "${{ needs.box.outputs.result }}"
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
    assert exact_json.loads(ports["PORT_files/runs.json"]) == {
        "runs": [run.id for run in _planned(*_value_files())[0].runs]
    }
    _golden("value-task", files)


def test_a_private_copy_is_called_from_the_task_repo_and_reads_its_files_there() -> None:
    files = _built(*_classic_task(CopyUse("classic")))
    files[copy_path("classic")] = build_main(CLASSIC, replace(MAIN_FACTS, copy="classic"))
    files[copy_root("classic") + VALUES_FILE] = build_values(CLASSIC)
    assert _jobs(files[GRADE_PATH])["grade"]["uses"] == "./.forgejo/workflows/classic.yml"
    compare = _jobs(files[copy_path("classic")])["compare"]
    assert _prep(compare)["PORT_source"] == '{"task": "/workflows/classic/diff/"}'
    checkouts = [
        step["with"]["path"]
        for step in compare["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkouts == ["step/in/task", "step/in/submission"]
    _golden("private-copy", files)


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param(CLASSIC, id="classic"),
        pytest.param(BOX, id="box"),
        pytest.param({"steps": []}, id="empty"),
        pytest.param(
            {"steps": [{"id": "a", "with": {}}, {"use": "unicon/exec@v4", "with": {}}]}, id="half"
        ),
        pytest.param({"steps": [{"id": "a", "with": {"files": {"x": "one"}}}]}, id="nested"),
        pytest.param(
            {
                "steps": [
                    {
                        "id": "a",
                        "use": "unicon/exec@v4",
                        "with": {"time_limit": 1.5, "self_reported": True, "args": "2", "x": None},
                    }
                ]
            },
            id="typed",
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
                        "with": {"time_limit": 2, "self_reported": True, "args": "2"},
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
                "use": "unicon/exec@v4",
                "with": {"args": ODD, "language": "${{ inputs.n }}"},
            }
        ],
        "outputs": {"out": {"from": "${{ steps.a.output }}", "title": ODD}},
    }
    files = workflow_files(request, MAIN_FACTS)
    assert _prep(_jobs(files[MAIN_FILE])["a"])["PORT_args"] == exact_json.dumps(ODD)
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


def test_a_version_may_not_pass_its_own_files_to_a_box() -> None:
    request = {
        "steps": [{"id": "box", "use": "acme/inner@v1", "with": {"d": "${{ workflow.d/ }}"}}]
    }
    problems = version_problems(request, frozenset({"acme/inner@v1"}))
    assert [problem["path"] for problem in problems] == [("steps", 0, "with", "d")]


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
tests:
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
        ("tests",),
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


def test_the_lock_is_a_task_file_every_call_and_exec_step_reads() -> None:
    request, facts = _classic_task()
    lock = {"version": 1, "prefix": "/opt/unicon", "platforms": {}}
    files = _built(request, replace(facts, lock=lock))
    assert exact_json.loads(files[LOCK_FILE]) == lock
    assert _jobs(files[GRADE_PATH])["grade"]["with"]["environment"] == '{"task": "/lock.json"}'
    assert _prep(_jobs(files[SAVE_PATH])["build-compare"])["PORT_environment"] == (
        '{"task": "/lock.json"}'
    )
    assert read_task(files[TASK_FILE], files[LOCK_FILE]).lock == lock
    assert LOCK_FILE not in _built(*_classic_task())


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
            assert (
                uses.endswith("@main")
                or uses.startswith("docker://")
                or "/.forgejo/workflows/main.yml@" in uses
            ), uses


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

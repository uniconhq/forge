"""A task's files (6.3, 6.8): `task.yaml`, the settings no CI file holds,
`lock.json`, the prepared environment, and the Forgejo files `grade.yml`,
`save.yml` and `score.yml`, which say what runs.

`grade.yml` calls the workflow, pinned by commit, with each of its inputs'
values, as one JSON text each (Decision 22): the settings, and each test's
values as a column over the runs. `task.yaml` holds the rest of the
request: its name, the entrant's form, `environment`, scoring, the checks
and submissions. A draft whose workflow is not pinned keeps its whole
request in `task.yaml`. `save.yml` calls the workflow again for each
check, with the check's values in place of the entrant's.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from forge.domain import exact_json
from forge.domain.ci_files.jobs import (
    BASE_LABEL,
    ORG_TOKEN,
    UPLOAD,
    Repo,
    StepJob,
    job_keys,
    step_job,
)
from forge.domain.ci_files.main_file import (
    ENVIRONMENT,
    MAIN_FILE,
    PrimitiveUse,
    WorkflowUse,
    copy_path,
    typed_value,
)
from forge.domain.content import in_ci_folder
from forge.domain.definitions.basics import TASK_FILE
from forge.domain.types import declared
from forge.domain.yaml_models import dump_yaml, load_yaml

LOCK_FILE = "lock.json"
GRADE_PATH = ".forgejo/workflows/grade.yml"
SAVE_PATH = ".forgejo/workflows/save.yml"
SCORE_PATH = ".forgejo/workflows/score.yml"
FORGE_PATHS = (TASK_FILE, LOCK_FILE, GRADE_PATH, SAVE_PATH, SCORE_PATH)
"""The files of a task repo forge builds."""
LOCK = exact_json.dumps({"task": f"/{LOCK_FILE}"})
"""The value of every `environment` port: the task's lock."""


def forge_writes(path: str) -> bool:
    """Whether forge writes the task's file or folder at `path`: one it
    builds, or anything in the CI's folders. No person changes one."""
    return path in FORGE_PATHS or in_ci_folder(path)


FETCH = "fetch"
FETCH_MINUTES = 5
"""`fetch`'s `timeout-minutes`: one download of at most a few MB."""
FETCH_SCRIPT = (
    'case "$RESULTS" in "$ORIGIN"/*) ;; '
    '*) echo "fetch: the results link is not the store\'s" >&2; exit 1 ;; esac\n'
    "mkdir -p step/out\n"
    'curl --fail --silent --show-error --max-redirs 0 --proto "=${{ORIGIN%%:*}}" '
    '--max-filesize {most} --output step/out/runs.json "$RESULTS"'
)
"""`fetch`'s script: the runs file from the results link, only from the
store's own origin and scheme, with no redirect."""


@dataclass(frozen=True, slots=True)
class CopyUse:
    """A private copy of a workflow in the task repo (6.7), by its name."""

    name: str


@dataclass(frozen=True, slots=True)
class Call:
    """One call of the workflow: the value of each of its inputs the task
    gives."""

    values: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OwnJob:
    """A job of the task's own, not the workflow's: a `build-*` step at the
    save or an `exec-*` value program, by its path, with each port's
    value."""

    path: str
    use: str
    primitive: PrimitiveUse
    image: str
    ports: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class TaskFacts:
    """What building a task's files needs beside the request, worked out at
    the save; a draft leaves what it could not work out empty. `checks` is
    each check's call, `pins` the workflows a build reads, the task's own
    first, `results_max` the most bytes `fetch` takes, and `results_origin`
    the origin of the store's links, the only one it takes them from."""

    workflow: WorkflowUse | CopyUse | None = None
    grade: Call = Call()
    checks: Sequence[Call] = ()
    lock: Mapping[str, Any] | None = None
    pins: Sequence[WorkflowUse] = ()
    builds: Sequence[OwnJob] = ()
    scores: Sequence[OwnJob] = ()
    results_max: int = 0
    results_origin: str = ""


def _entrant(text: str) -> bool:
    value = exact_json.loads(text)
    return isinstance(value, dict) and "entrant" in value


def _task_yaml(request: Mapping[str, Any], facts: TaskFacts) -> bytes:
    if not isinstance(facts.workflow, WorkflowUse):
        return dump_yaml(dict(request))
    settings = {name for name, text in facts.grade.values.items() if not _entrant(text)}
    kept: dict[str, Any] = {}
    for key, value in request.items():
        if key == "inputs":
            kept[key] = {name: each for name, each in value.items() if name not in settings}
        elif key not in ("workflow", "tests"):
            kept[key] = value
    return dump_yaml(kept)


def _call(facts: TaskFacts, call: Call, prefix: str, needs: Sequence[str] = ()) -> dict[str, Any]:
    job: dict[str, Any] = {"needs": list(needs)} if needs else {}
    sha = ""
    if isinstance(facts.workflow, WorkflowUse):
        job["uses"] = f"{facts.workflow.repo}/{MAIN_FILE}@{facts.workflow.sha}"
        sha = facts.workflow.sha
    elif isinstance(facts.workflow, CopyUse):
        job["uses"] = f"./{copy_path(facts.workflow.name)}"
    given = {
        "workflow_sha": sha,
        "prefix": prefix,
        "run": "${{ inputs.run }}",
        **({ENVIRONMENT: LOCK} if facts.lock is not None else {}),
        **call.values,
    }
    return job | {"with": given, "secrets": {"checkout": ORG_TOKEN}}


def _dispatch(*names: str) -> dict[str, Any]:
    return {"workflow_dispatch": {"inputs": {name: {"required": True} for name in names}}}


def _own(facts: TaskFacts, job: OwnJob, needs: str) -> dict[str, Any]:
    ports = dict(job.ports)
    if ENVIRONMENT in job.primitive.ports and facts.lock is not None:
        ports[ENVIRONMENT] = LOCK
    return step_job(
        StepJob(
            step=job.path,
            use=job.use,
            needs=(needs,) if needs else (),
            boxed=job.primitive.boxed,
            cache=job.primitive.cache,
            command=job.primitive.command,
            token=ORG_TOKEN,
            types=job.primitive.ports,
            ports=ports,
            repos={
                index: Repo(f"pins/{index}", pin.repo, pin.sha)
                for index, pin in enumerate(facts.pins)
            },
            image=job.image,
            own=True,
        )
    )


def _grade(facts: TaskFacts) -> bytes:
    return dump_yaml({"on": _dispatch("run"), "jobs": {"grade": _call(facts, facts.grade, "")}})


def _save(facts: TaskFacts) -> bytes | None:
    if not facts.builds and not facts.checks:
        return None
    keys = job_keys([job.path for job in facts.builds])
    jobs: dict[str, Any] = {}
    for index, (key, job) in enumerate(zip(keys, facts.builds, strict=True)):
        jobs[key] = _own(facts, job, keys[index - 1] if index else "")
    for number, call in enumerate(facts.checks, start=1):
        jobs[f"c{number}"] = _call(facts, call, f"c{number}-", keys[-1:])
    return dump_yaml({"on": _dispatch("run"), "jobs": jobs})


def _score(facts: TaskFacts) -> bytes | None:
    if not facts.scores:
        return None
    jobs: dict[str, Any] = {
        FETCH: {
            "runs-on": BASE_LABEL,
            "timeout-minutes": FETCH_MINUTES,
            "steps": [
                {
                    "run": FETCH_SCRIPT.format(most=facts.results_max),
                    "env": {"RESULTS": "${{ inputs.results }}", "ORIGIN": facts.results_origin},
                },
                {"uses": UPLOAD, "with": {"name": f"out-{FETCH}", "path": "step/out"}},
            ],
        }
    }
    keys = job_keys([job.path for job in facts.scores])
    for index, (key, job) in enumerate(zip(keys, facts.scores, strict=True)):
        jobs[key] = _own(facts, job, keys[index - 1] if index else FETCH)
    return dump_yaml({"on": _dispatch("run", "results"), "jobs": jobs})


def build_task(request: Mapping[str, Any], facts: TaskFacts) -> dict[str, bytes | None]:
    """Every file of the task forge writes, none for one the task has not,
    so a save removes it. A half-done request builds too (Open question 31).
    """
    return {
        TASK_FILE: _task_yaml(request, facts),
        LOCK_FILE: exact_json.dumps(dict(facts.lock)).encode() if facts.lock is not None else None,
        GRADE_PATH: _grade(facts),
        SAVE_PATH: _save(facts),
        SCORE_PATH: _score(facts),
    }


@dataclass(frozen=True, slots=True)
class Pinned:
    """The workflow `grade.yml` calls, as the reader needs it: its
    reference, `owner/name@version`, and its inputs as declared."""

    ref: str
    inputs: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ReadTask:
    """A task's request read back from its files, and the lock it was
    saved with."""

    request: dict[str, Any]
    lock: dict[str, Any] | None = None


def _grade_call(grade: bytes) -> dict[str, Any]:
    document = load_yaml(grade)
    call = document.get("jobs", {}).get("grade") if isinstance(document, dict) else None
    if not isinstance(call, dict):
        raise ValueError("grade.yml is not of forge's shape")
    return call


def pinned_use(grade: bytes | None) -> WorkflowUse | None:
    """The workflow version `grade.yml` calls, none for a draft's that
    calls none."""
    if grade is None:
        return None
    repo, found, sha = str(_grade_call(grade).get("uses", "")).rpartition(f"/{MAIN_FILE}@")
    return WorkflowUse(repo, sha) if found and not repo.startswith("./") else None


def _joined(task: Mapping[str, Any], grade: bytes, pinned: Pinned) -> dict[str, Any]:
    """The request `task.yaml` and `grade.yml` were split from: each
    setting and test value typed back as the workflow declares it."""
    given = _grade_call(grade).get("with", {})
    form = task.get("inputs") or {}
    inputs: dict[str, Any] = {}
    columns: dict[str, list[Any]] = {}
    for name, declaration in pinned.inputs.items():
        kind = declared(declaration)
        kind = kind.get("type") if isinstance(kind, dict) else None
        if name in form:
            inputs[name] = form[name]
        if name not in given:
            continue
        value = exact_json.loads(given[name])
        if isinstance(value, dict) and "entrant" in value:
            if "part" in value:
                columns[name] = value["part"]
        elif isinstance(value, dict) and "task" in value:
            paths = value["task"]
            if isinstance(paths, list):
                columns[name] = [path.removeprefix("/") for path in paths]
            else:
                inputs[name] = paths.removeprefix("/")
        elif isinstance(value, dict) and "value" in value:
            columns[name] = [typed_value(each, kind) for each in value["value"]]
        else:
            inputs[name] = typed_value(value, kind)
    request: dict[str, Any] = {"name": task["name"]} if "name" in task else {}
    request["workflow"] = pinned.ref
    if inputs:
        request["inputs"] = inputs
    if columns:
        count = len(next(iter(columns.values())))
        request["tests"] = [
            {name: column[index] for name, column in columns.items()} for index in range(count)
        ]
    return request | {key: value for key, value in task.items() if key not in request}


def read_task(
    task: bytes | None,
    lock: bytes | None = None,
    grade: bytes | None = None,
    pinned: Pinned | None = None,
) -> ReadTask:
    """The request `task.yaml` and, given the workflow it calls, `grade.yml`
    hold, and `lock.json`; an empty request for no `task.yaml`.
    `ValueError` for files not of forge's shape."""
    if task is None:
        return ReadTask({})
    document = load_yaml(task)
    if not isinstance(document, dict):
        raise ValueError("task.yaml is not of forge's shape")
    request = _joined(document, grade, pinned) if grade is not None and pinned else document
    return ReadTask(request, exact_json.loads(lock) if lock is not None else None)

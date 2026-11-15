"""A task's files (6.3, 6.8): `task.yaml`, which holds the request and
what forge's readers need, `lock.json`, the prepared environment, and the
Forgejo files `grade.yml`, `save.yml` and `score.yml`, which say what
runs. Only `task.yaml` and `lock.json` are read back.

`task.yaml`'s keys: `request`, the request as the editor sent it; `runs`,
each run's `id`, `key`, `early` and `titles`; `released`, the runs shown
early while the task's results are released; and `plan`, what forge's
readers need. `grade.yml` calls the workflow with each of its inputs'
values, as one JSON text each (Decision 22), and `save.yml` calls it again
for each check, with the check's values in place of the entrant's.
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
)
from forge.domain.content import in_ci_folder
from forge.domain.definitions.basics import TASK_FILE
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
    gives, and each primitive step's image by its path in the call."""

    values: Mapping[str, str] = field(default_factory=dict)
    images: Mapping[str, str] = field(default_factory=dict)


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
    first, `plan` what forge reads of a publication (`facts.plan_input`),
    `results_max` the most bytes `fetch` takes, and `results_origin` the
    origin of the store's links, the only one it takes them from."""

    workflow: WorkflowUse | CopyUse | None = None
    grade: Call = Call()
    checks: Sequence[Call] = ()
    runs: Sequence[Mapping[str, Any]] = ()
    released: Sequence[str] | None = None
    lock: Mapping[str, Any] | None = None
    pins: Sequence[WorkflowUse] = ()
    builds: Sequence[OwnJob] = ()
    scores: Sequence[OwnJob] = ()
    results_max: int = 0
    results_origin: str = ""
    plan: Mapping[str, Any] | None = None


def _task_yaml(request: Mapping[str, Any], facts: TaskFacts) -> bytes:
    document: dict[str, Any] = {"request": dict(request), "runs": list(facts.runs)}
    if facts.released is not None:
        document["released"] = list(facts.released)
    if facts.plan is not None:
        document["plan"] = dict(facts.plan)
    return dump_yaml(document)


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
        "images": exact_json.dumps(dict(call.images)),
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
class ReadTask:
    """A task's `task.yaml` read back: the request, the lock it was saved
    with, and a publication's plan and runs, none for a draft's."""

    request: dict[str, Any]
    lock: dict[str, Any] | None = None
    plan: dict[str, Any] | None = None
    runs: list[Any] = field(default_factory=list)
    released: list[str] | None = None


def read_task(task: bytes | None, lock: bytes | None = None) -> ReadTask:
    """`task.yaml` and `lock.json` read back, an empty request for none.
    `ValueError` for files not of forge's shape."""
    if task is None:
        return ReadTask({})
    document = load_yaml(task)
    if not isinstance(document, dict) or not isinstance(document.get("request"), dict):
        raise ValueError("task.yaml is not of forge's shape")
    return ReadTask(
        document["request"],
        exact_json.loads(lock) if lock is not None else None,
        document.get("plan"),
        document.get("runs") or [],
        document.get("released"),
    )

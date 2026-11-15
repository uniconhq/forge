"""The facts of a task's files, worked out from its plan with the
planner's rules: the value of each workflow input in each call, the
task's own jobs with their images and the locked environment. No plan is
stored: forge plans a publication again from its files when it reads it."""

import math
from collections.abc import Mapping, Sequence
from typing import Any

from forge.domain import exact_json
from forge.domain.checks import TaskCheck
from forge.domain.ci_files.jobs import FILES_TOO_LARGE, VALUE_MAX, VALUE_TOO_LARGE
from forge.domain.ci_files.main_file import ENVIRONMENT, NO_USE, PrimitiveUse, WorkflowUse
from forge.domain.ci_files.task_file import Call, CopyUse, OwnJob, TaskFacts
from forge.domain.definitions import Part, TaskDefinition
from forge.domain.environment import EnvironmentLock
from forge.domain.grading import CHECKOUT_ALLOWANCE, wall_of
from forge.domain.port_values import scalar_to_text
from forge.domain.run_plan.models import PipelineStep, RunPlan
from forge.domain.run_plan.records import PIPELINES, RUN_ENTRY_KB
from forge.domain.run_task.models import RunTask
from forge.domain.types import FILES, declared
from forge.domain.yaml_models import Problem


def step_path(step: str) -> str:
    """A plan step's path in the files: its ids joined by `.`, since an
    artifact's name may not hold `/`."""
    return step.replace("/", ".")


def minutes_of(held: list[PipelineStep]) -> int:
    """A step job's `timeout-minutes`: its wall time and the checkout
    allowance, up to whole minutes, which is all Forgejo takes."""
    seconds = wall_of([each.limits.time_ms for each in held])
    return math.ceil((seconds + CHECKOUT_ALLOWANCE.total_seconds()) / 60)


def memory_of(held: list[PipelineStep]) -> int:
    """A step's memory in MB: the most any of its containers is given."""
    return max(each.limits.memory_mb for each in held)


def held_steps(plan: RunPlan, kind: str) -> dict[str, list[PipelineStep]]:
    """Each step of a pipeline by its id, with the pipeline steps it holds."""
    found: dict[str, list[PipelineStep]] = {}
    for each in plan.pipeline(kind):  # type: ignore[arg-type]
        found.setdefault(each.step, []).append(each)
    return found


def _given(value: object, files: bool) -> Any:
    """A value the task gives an input, as its pointer: a task path for a
    file or folder, the value as text for any other type."""
    return {"task": f"/{value}"} if files else scalar_to_text(value)


def _column(values: Sequence[object], files: bool) -> dict[str, Any]:
    """A value per run, aligned with the runs."""
    if files:
        return {"task": [f"/{each}" for each in values]}
    return {"value": [scalar_to_text(each) for each in values]}


def call_values(
    task: RunTask, declarations: Mapping[str, Any], check: TaskCheck | None = None
) -> dict[str, str]:
    """Each workflow input's value in one call, as one JSON text (Decision
    22): the entrant's, or, in a check's call, the check's; the run's, a
    column over the runs; or the task's setting. An input the task leaves
    out is not passed."""
    found: dict[str, Any] = {}
    for name, declaration in declarations.items():
        kind = declared(declaration)
        files = isinstance(kind, dict) and kind.get("type") in FILES
        parts = [part.number for run in task.runs if isinstance(part := run.key.get(name), Part)]
        if name in task.entrant and check is None:
            found[name] = {"entrant": name, "part": parts} if parts else {"entrant": name}
        elif name in task.entrant and check is not None:
            found[name] = (
                _column([check.part(name, number) for number in parts], files)
                if parts
                else _given(check.part(name, None), files)
            )
        elif task.runs and name in task.runs[0].key:
            found[name] = _column([run.key[name] for run in task.runs], files)
        elif name in task.settings:
            found[name] = _given(task.settings[name], files)
    return {name: exact_json.dumps(value) for name, value in found.items()}


def _own_value(value: Mapping[str, Any]) -> str:
    """A port's value in the plan, as a job of the task's own reads it: a
    build reads the pinned workflow `pin`, and a value's program the runs
    file of `runs`."""
    if "task" in value:
        return exact_json.dumps({"task": f"/{value['task']}"})
    if "workflow" in value:
        return exact_json.dumps({"workflow": f"/{value['workflow']}", "pin": value.get("pin", 0)})
    if "runs" in value:
        return exact_json.dumps({"runs": list(value["runs"])})
    return exact_json.dumps(scalar_to_text(value["value"]))


def _own_ports(inputs: Mapping[str, Any]) -> dict[str, str]:
    found: dict[str, str] = {}
    for port, value in inputs.items():
        if port == ENVIRONMENT:
            continue
        if "files" in value:
            found |= {f"{port}/{name}": _own_value(each) for name, each in value["files"].items()}
        else:
            found[port] = _own_value(value)
    return found


def task_facts(
    plan: RunPlan,
    task: RunTask,
    *,
    workflow: WorkflowUse | CopyUse,
    declarations: Mapping[str, Any],
    pins: tuple[WorkflowUse, ...],
    uses: Mapping[str, PrimitiveUse],
    lock: EnvironmentLock | None,
    results_origin: str,
) -> TaskFacts:
    """The facts of a planned task's files. `declarations` is the
    workflow's inputs as declared, `uses` what each primitive the plan's
    steps use resolved to, `pins` the workflows a build step may read, the
    task's own first, and `results_origin` the origin of the store's
    links."""
    builds: list[OwnJob] = []
    scores: list[OwnJob] = []
    for kind in PIPELINES:
        for name in held_steps(plan, kind):
            step = plan.steps[name]
            if kind == "score" or (kind == "save" and step.check is None):
                own = OwnJob(
                    step_path(name),
                    step.primitive,
                    uses.get(step.primitive, NO_USE),
                    step.image,
                    _own_ports(step.inputs or {}),
                )
                (builds if kind == "save" else scores).append(own)
    return TaskFacts(
        workflow=workflow,
        grade=Call(call_values(task, declarations)),
        checks=[Call(call_values(task, declarations, check)) for check in task.checks],
        lock=lock.model_dump(mode="json") if lock is not None else None,
        pins=pins,
        builds=builds,
        scores=scores,
        results_max=len(plan.runs) * RUN_ENTRY_KB * 1024,
        results_origin=results_origin,
    )


def size_problems(facts: TaskFacts, task: TaskDefinition) -> list[Problem]:
    """Each value the task's calls pass over `VALUE_MAX`, such as a column
    of too many runs: the task's own, at its input or the tests, then each
    check's in its place."""
    columns = set(task.columns)
    problems = [
        Problem(
            path=("tests",) if name in columns else ("inputs", name),
            message=VALUE_TOO_LARGE,
        )
        for name, value in facts.grade.values.items()
        if len(value.encode()) > VALUE_MAX
    ]
    if _task_lines(facts.grade.values) > VALUE_MAX:
        problems.append(Problem(path=("inputs",), message=FILES_TOO_LARGE))
    for index, call in enumerate(facts.checks):
        problems += [
            Problem(path=("checks", index, "submit", name), message=VALUE_TOO_LARGE)
            for name, value in call.values.items()
            if len(value.encode()) > VALUE_MAX and facts.grade.values.get(name) != value
        ]
        if _task_lines(call.values) > VALUE_MAX >= _task_lines(facts.grade.values):
            problems.append(Problem(path=("checks", index, "submit"), message=FILES_TOO_LARGE))
    return problems


def _task_lines(values: Mapping[str, str]) -> int:
    """The bytes of every task path the values name, a line each: what one
    step's checkout is given at most, in one variable."""
    total = 0
    for value in values.values():
        pointer = exact_json.loads(value)
        if isinstance(pointer, dict) and "task" in pointer:
            paths = pointer["task"] if isinstance(pointer["task"], list) else [pointer["task"]]
            total += sum(len(path.encode()) + 1 for path in paths)
    return total

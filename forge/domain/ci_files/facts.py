"""The facts of a task's files, worked out from its plan with the
planner's rules: the runs, the value of each workflow input in each call,
each step's image, the task's own jobs, the locked environment, and the
plan itself, which forge reads back from a publication's `task.yaml`
rather than planning it again (Open question 28)."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from forge.domain import exact_json
from forge.domain.checks import TaskCheck
from forge.domain.ci_files.jobs import FILES_TOO_LARGE, VALUE_MAX, VALUE_TOO_LARGE
from forge.domain.ci_files.main_file import ENVIRONMENT, NO_USE, PrimitiveUse, WorkflowUse
from forge.domain.ci_files.task_file import Call, CopyUse, OwnJob, TaskFacts
from forge.domain.environment import EnvironmentLock
from forge.domain.grading import CHECKOUT_ALLOWANCE, wall_of
from forge.domain.port_values import scalar_to_text
from forge.domain.run_plan.changes import Compared, compared_from, compared_of, compared_record
from forge.domain.run_plan.models import PipelineStep, RunPlan
from forge.domain.run_plan.records import PIPELINES, RUN_ENTRY_KB
from forge.domain.run_task.models import Run, RunsFile, RunTask
from forge.domain.run_task.records import Part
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


def plan_input(plan: RunPlan, task: RunTask) -> dict[str, Any]:
    """What `task.yaml` keeps for forge's readers: the plan but its runs and
    released runs, which `runs` holds, and each step's inputs, which
    `main.yml` and the task's calls say, with what a later save compares in
    their place; and what the task's check found of the values that read
    its runs."""
    found = plan.model_dump(
        by_alias=True,
        exclude_none=True,
        exclude={
            "schema_version": True,
            "runs": True,
            "released": True,
            "steps": {name: {"inputs", "items"} for name in plan.steps},
        },
    )
    if plan.released is not None:
        found["released"] = [step.model_dump(exclude_none=True) for step in plan.released.grading]
    return found | {
        "compared": compared_record(compared_of(plan)),
        "self_reported_values": sorted(task.self_reported_values()),
        "reads": {name: sorted(runs) for name, runs in sorted(task.runs_read().items())},
        "self_reported_shown": sorted(task.self_reported_shown()),
    }


@dataclass(frozen=True, slots=True)
class Published:
    """A publication as forge reads it from its `task.yaml`: its plan, with
    no step's inputs, what a later save compares of it, and what its check
    found of its runs."""

    plan: RunPlan
    compared: Compared
    runs: RunsFile


def published(
    held: Mapping[str, Any] | None, runs: Sequence[Any], released: Sequence[str] | None
) -> Published:
    """The publication `task.yaml`'s plan, runs and released runs hold.
    `ValueError` for one that holds no plan, as only a draft's does."""
    if held is None:
        raise ValueError("the task's files hold no plan")
    rest = dict(held)
    compared = compared_from(rest.pop("compared"))
    values = frozenset(rest.pop("self_reported_values"))
    reads = {name: frozenset(each) for name, each in rest.pop("reads").items()}
    shown = frozenset(rest.pop("self_reported_shown"))
    grading = rest.pop("released", None)
    plan = RunPlan.model_validate(
        {
            **rest,
            "runs": runs,
            "released": None if grading is None else {"early": released, "grading": grading},
        }
    )
    file = RunsFile(
        tuple(
            Run(
                run.id,
                {
                    name: Part(value["part"]) if isinstance(value, dict) else value
                    for name, value in run.key.items()
                },
                run.early,
            )
            for run in plan.runs
        ),
        {name: (each.type, each.parts) for name, each in plan.entrant.items()},
        {each.column: frozenset(each.inputs) for each in plan.confirmations},
        values,
        reads,
        shown,
    )
    return Published(plan, compared, file)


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
    images: dict[int, dict[str, str]] = {}
    builds: list[OwnJob] = []
    scores: list[OwnJob] = []
    for kind in PIPELINES:
        for name in held_steps(plan, kind):
            step = plan.steps[name]
            path = step_path(name)
            if kind == "score" or (kind == "save" and step.check is None):
                own = OwnJob(
                    path,
                    step.primitive,
                    uses.get(step.primitive, NO_USE),
                    step.image,
                    _own_ports(step.inputs or {}),
                )
                (builds if kind == "save" else scores).append(own)
            else:
                images.setdefault(step.check.index if step.check is not None else 0, {})[path] = (
                    step.image
                )
    return TaskFacts(
        workflow=workflow,
        grade=Call(call_values(task, declarations), images.get(0, {})),
        checks=[
            Call(call_values(task, declarations, check), images.get(check.index, {}))
            for check in task.checks
        ],
        runs=[run.model_dump(exclude_none=True) for run in plan.runs],
        released=list(plan.released.early) if plan.released is not None else None,
        lock=lock.model_dump(mode="json") if lock is not None else None,
        pins=pins,
        builds=builds,
        scores=scores,
        results_max=len(plan.runs) * RUN_ENTRY_KB * 1024,
        results_origin=results_origin,
        plan=plan_input(plan, task),
    )


def size_problems(facts: TaskFacts, request: Mapping[str, Any]) -> list[Problem]:
    """Each value the task's calls pass over `VALUE_MAX`, such as a column
    of too many runs: the task's own, at its input or the axis it repeats
    over, then each check's in its place."""
    axes = {
        name: index
        for index, axis in enumerate(request.get("repeat", []))
        for name in axis["inputs"]
    }
    problems = [
        Problem(
            path=("repeat", axes[name]) if name in axes else ("inputs", name),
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

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from forge.domain.definitions import (
    DEFAULT_MAX_SIZE,
    PUBLIC_FOLDER,
    Part,
    Scoring,
    TaskDefinition,
)
from forge.domain.grading import WALL_CEILING, Machine, wall_of
from forge.domain.plan_basics import ReportEntry, StepLimits
from forge.domain.port_values import scalar_to_text
from forge.domain.primitives import (
    BATCH_SCALED,
    LIMIT_NAMES,
    PROGRAM,
    PROGRAMS,
    FromInput,
    FromMax,
    FromSum,
    Given,
    Port,
    PrimitiveDeclaration,
    exec_room_mb,
)
from forge.domain.run_plan.environment_plan import PACKAGES, save_build
from forge.domain.run_plan.models import (
    EntrantEntry,
    FileFact,
    Item,
    PartDetails,
    PipelineStep,
    RunStep,
)
from forge.domain.run_plan.plan_helpers import (
    _declared,
    _number,
    _outcome_words,
    _pages,
    _references_in,
    _words,
    step_class,
)
from forge.domain.run_plan.records import (
    _READS,
    _UNSHOWN,
    BOX_MEMORY,
    BUILT,
    EXEC_USE,
    ONCE,
    PIPELINE_WORDS,
    PROGRAM_MB,
    RUNS_FILE,
    SHOWN_DURING,
    PipelineKind,
    StepClass,
)
from forge.domain.run_task import (
    SHOWN_WORDS,
    RunTask,
    listed,
    once_problems,
    picks,
    results,
)
from forge.domain.run_workflow import COLUMN_TYPES, ResolvedStep, RunWorkflowCheck
from forge.domain.types import FILES, Type
from forge.domain.workflow_definition import RunWorkflow, whole_reference
from forge.domain.yaml_models import Path, Problem, is_number


@dataclass(frozen=True, slots=True)
class _Copy:
    """A file exec copies into a box's tmpfs, which is charged to the
    container and not the box: the kilobytes it takes there, whole pages,
    and what it is in words.
    """

    kb: int
    words: str


@dataclass
class _Bound:
    """One run of a step, or its one run when done once: its inputs, every
    hidden file its outputs carry, why it is tainted, its limits, and its
    memory by the option of each entrant enum input a limit follows.
    """

    inputs: dict[str, Any]
    hidden: list[dict[str, Any]]
    tainted: dict[str, Any] | None
    limits: dict[str, int] = field(default_factory=dict)
    copies: list[_Copy] = field(default_factory=list)
    memory_by: dict[str, dict[str, int]] = field(default_factory=dict)


_ABSENT = object()
_GRADED: dict[StepClass, StepClass] = {
    "save_once": "grading_once",
    "save_per_run": "grading_per_run",
}
"""Where a workflow step that reads nothing of the entrant's runs: in each
grading, as every workflow step does (#640). Only the planner's own steps
run at the save: its builds and each check's copies (#655)."""


class _Planner:
    def __init__(
        self,
        definition: TaskDefinition,
        scoring: Scoring,
        workflow: RunWorkflow,
        checked: RunWorkflowCheck,
        task: RunTask,
        task_files: Mapping[str, FileFact],
        machine: Machine,
    ) -> None:
        self.definition = definition
        self.scoring = scoring
        self.workflow = workflow
        self.checked = checked
        self.task = task
        self.task_files = task_files
        self.machine = machine
        self.entrant = frozenset(task.entrant)
        self.repeated = frozenset(task.runs[0].key) if task.runs else frozenset()
        """The inputs whose value differs per run: each set for each run, the
        entrant's given in parts among them."""
        self.classes: dict[str, StepClass] = {}
        """How often, and in which pipeline, each workflow step runs: once
        or once per run, in each grading."""
        self.reading: dict[str, StepClass] = {}
        """What each workflow step reads, as `step_class` classes it:
        whether the entrant's inputs and an input set for each run, directly or
        through a step before it. A step reading nothing of the entrant's
        is classed as if done at the save, though it runs in each grading
        (`_GRADED`)."""
        self.reads: dict[str, list[str]] = {}
        """The steps each step reads directly, in the order it names them."""
        self.raising: dict[str, list[str]] = {}
        """The task's inputs each step raises its time from."""
        self.bound: dict[tuple[str, str | None], _Bound] = {}
        self.once_ms: dict[str, int] = {}
        """The time each step's container takes once before its items, as
        its declaration gives it (`once_time_ms`)."""
        self.compiling: set[str] = set()
        """The steps that compile the entrant's code, whose compile error,
        the same for every item, `compiled` reads."""
        self.program_steps: dict[str, RunStep] = {}
        """The steps the planner adds to the workflow's, by id: the build
        of each source of the task's own at the save (`builds`), and each
        value's `exec` program (`programs`)."""

    # Binding

    def bind(self, step_id: str, given: Mapping[str, Any]) -> None:
        resolved = self.checked.steps[step_id]
        reading, read = step_class(given, self.entrant, self.repeated, self.reading)
        self.reading[step_id] = reading
        kind = _GRADED.get(reading, reading)
        self.classes[step_id] = kind
        self.reads[step_id] = read
        self.raising[step_id] = self._raising(resolved, given)
        runs_entrant = any(
            program.controlled_by & self.entrant
            for program in (resolved.program, *resolved.programs.values())
        )
        declaration = resolved.declaration
        assert declaration.limits is not None
        self.once_ms[step_id] = declaration.limits.once_time_ms or 0
        for run in self.task.runs if kind not in ONCE else [None]:
            values: dict[str, Any] = {}
            hidden: list[dict[str, Any]] = []
            beside: dict[str, Any] | None = None
            for name, raw in given.items():
                port = declaration.inputs[name]
                value, carried = self._bind(raw, port, run)
                if value is _ABSENT:
                    continue
                values[name] = value
                hidden.extend(each for each in carried if each not in hidden)
                beside = beside or (carried[0] if carried else None)
            tainted: dict[str, Any] | None = None
            if runs_entrant and beside is not None:
                tainted = {"beside": beside}
            else:
                tainted = next(
                    ({"reads": each} for each in read if self._of(each, run).tainted), None
                )
            bound = _Bound(values, hidden, tainted)
            bound.limits, bound.copies = self._item_limits(resolved, values, {})
            bound.memory_by = {
                name: {
                    option: self._item_limits(resolved, values, {name: option})[0]["memory_mb"]
                    for option in self.task.entrant[name].offered
                }
                for name in self._choosing(resolved, values)
            }
            self.bound[(step_id, run.id if run is not None else None)] = bound
        if self._entrant_source(given):
            self.compiling.add(step_id)

    def _of(self, step_id: str, run: Any) -> _Bound:
        """The run of `step_id` that `run` reads: its own, or the one run of a
        step done once.
        """
        if self.classes[step_id] in ONCE or run is None:
            return self.bound[(step_id, None)]
        return self.bound[(step_id, run.id)]

    def _bind(self, raw: object, port: Port, run: Any) -> tuple[object, list[dict[str, Any]]]:
        """A port's value in `run`, `_ABSENT` for an optional input the task
        leaves out, and the hidden files it carries.
        """
        if port.type is Type.PROGRAMS:
            assert isinstance(raw, dict)
            programs: dict[str, dict[str, Any]] = {}
            hidden: list[dict[str, Any]] = []
            inner = port.inputs or {}
            for name, values in raw.items():
                assert isinstance(values, dict)
                bound: dict[str, Any] = {}
                for key, each in values.items():
                    value, carried = self._bind(each, inner[key], run)
                    if value is _ABSENT:
                        continue
                    bound[key] = value
                    hidden += carried
                programs[str(name)] = bound
            return {"programs": programs}, hidden
        if port.type is Type.LINKS:
            assert isinstance(raw, list)
            return {"links": list(raw)}, []
        if port.type is Type.NAMED_FILES:
            assert isinstance(raw, dict)
            files: dict[str, Any] = {}
            hidden = []
            for name, each in raw.items():
                value, carried = self._plain(each, port, run)
                files[str(name)] = value
                hidden += carried
            return {"files": files}, hidden
        if isinstance(raw, list):
            items: list[Any] = []
            hidden = []
            for each in raw:
                value, carried = self._plain(each, port, run)
                if value is not _ABSENT:
                    items.append(value)
                hidden += carried
            if not items:
                return _ABSENT, []
            return {"items": items}, hidden
        return self._plain(raw, port, run)

    def _plain(self, raw: object, port: Port, run: Any) -> tuple[object, list[dict[str, Any]]]:
        if isinstance(raw, bool) or is_number(raw):
            return {"value": scalar_to_text(raw) if port.type is Type.TEXT else raw}, []
        assert isinstance(raw, str)
        found = whole_reference(raw, flat=True)
        if found is None:
            return {"value": raw}, []
        if found.kind == "workflow":
            value: dict[str, Any] = {"workflow": found.name}
            if found.pin:
                value["pin"] = found.pin
            return value, [value]
        if found.kind == "steps":
            assert found.port is not None
            return {"step": found.name, "output": found.port}, list(
                self._of(found.name, run).hidden
            )
        name = found.name
        declared = self.workflow.inputs[name]
        if name in self.entrant:
            return self._entrant(name, run), []
        given = self._given(name, run)
        if given is _ABSENT:
            return _ABSENT, []
        if declared.type in FILES:
            assert isinstance(given, str)
            value = {"task": given}
            return value, [value] if self._hidden(given, name, run) else []
        return {"value": scalar_to_text(given) if port.type is Type.TEXT else given}, []

    def _entrant(self, name: str, run: Any) -> dict[str, Any]:
        part = run.key.get(name) if run is not None else None
        if isinstance(part, Part):
            return {"entrant": name, "part": part.number}
        return {"entrant": name}

    def _given(self, name: str, run: Any) -> object:
        """What the task fills an input with in `run`: its value in the run
        or its setting, or `_ABSENT` for an optional input left out.
        """
        if run is not None and name in run.key:
            return run.key[name]
        if name in self.task.settings:
            given = self.task.settings[name]
            assert isinstance(given, str | bool) or is_number(given), (
                "the save refuses a setting that is not text, a number or true/false"
            )
            return given
        return _ABSENT

    def _hidden(self, path: str, name: str, run: Any) -> bool:
        """Whether entrants are not shown a task file during the contest: one
        under `public/` is served with the statement, and one the input
        `name` gives in `run` is shown when `show` shows that input then, as
        a setting or as a field of a run entry holding `run`.
        """
        if path.startswith(PUBLIC_FOLDER):
            return False
        if name in listed(self.scoring.show, "inputs", SHOWN_DURING):
            return False
        if run is None:
            return True
        for of, fields in picks(self.scoring.show, SHOWN_DURING).items():
            if name in fields and run.id in self.task.groups.get(of, ()):
                return False
        return True

    def _raising(self, resolved: ResolvedStep, given: Mapping[str, Any]) -> list[str]:
        """The task's inputs a step's time is raised from."""
        found: list[str] = []
        programs = given.get(PROGRAMS)
        for name, sources in resolved.declaration.limits_from.items():
            if name not in BATCH_SCALED:
                continue
            for source in sources:
                if isinstance(source, FromInput):
                    raws = [given.get(source.input)]
                elif isinstance(source, FromSum | FromMax) and isinstance(programs, dict):
                    key = source.program_input
                    raws = [each.get(key) for each in programs.values() if isinstance(each, dict)]
                else:
                    raws = []
                for each in _references_in(raws):
                    if each.kind == "inputs" and each.name not in self.entrant:
                        found.append(each.name)
        return list(dict.fromkeys(found))

    # Limits

    def _words_of(self, step: str) -> dict[str, tuple[str, ...]] | None:
        """The words each outcome output of `step` may be, as the plan lists
        them."""
        outputs = {**self.checked.steps[step].outputs, **self.task.manifest_outputs.get(step, {})}
        return _outcome_words(outputs)

    def _choosing(self, resolved: ResolvedStep, inputs: Mapping[str, Any]) -> list[str]:
        """The entrant's enum inputs a limit of this run follows, through a
        source's `values`, such as the language its compile needs memory
        for."""
        held = inputs.get(PROGRAMS)
        programs = held["programs"].values() if isinstance(held, dict) else ()
        found: list[str] = []
        for sources in resolved.declaration.limits_from.values():
            for source in sources:
                if source.values is None:
                    continue
                if isinstance(source, FromInput):
                    raws = [inputs.get(source.input)]
                else:
                    raws = [each.get(source.program_input) for each in programs]
                found += [
                    raw["entrant"] for raw in raws if isinstance(raw, dict) and "entrant" in raw
                ]
        return list(dict.fromkeys(found))

    def _limit_value(self, port: Port, value: object, chosen: Mapping[str, str]) -> Given | None:
        """What a limit source reads of a port's bound value: its number, or
        for an enum the words it may be, its own, the entrant's choice in
        `chosen` or else any option the entrant has, or the words the step
        that gives it lists."""
        if not isinstance(value, dict):
            return None
        if port.type is Type.ENUM:
            if set(value) == {"value"}:
                return frozenset({value["value"]})
            if "step" in value:
                return frozenset((self._words_of(value["step"]) or {})[value["output"]])
            name = value["entrant"]
            if name in chosen:
                return frozenset({chosen[name]})
            return frozenset(self.task.entrant[name].offered)
        if set(value) == {"value"} and _number(value["value"]):
            given: Given = value["value"]
            return given
        return None

    def _limit_values(
        self,
        declaration: PrimitiveDeclaration,
        inputs: Mapping[str, Any],
        chosen: Mapping[str, str],
    ) -> tuple[dict[str, Given], dict[str, dict[str, Given]]]:
        """What the limit sources read of a run's inputs (`_limit_value`):
        its own, and each program's of its programs port."""
        numbers = {
            name: found
            for name, value in inputs.items()
            if name in declaration.inputs
            and (found := self._limit_value(declaration.inputs[name], value, chosen)) is not None
        }
        held = inputs.get(PROGRAMS)
        given: dict[str, dict[str, Any]] = held["programs"] if isinstance(held, dict) else {}
        inner = declaration.inputs[PROGRAMS].inputs or {} if given else {}
        programs = {
            name: {
                key: found
                for key, value in values.items()
                if (found := self._limit_value(inner[key], value, chosen)) is not None
            }
            for name, values in given.items()
        }
        return numbers, programs

    def _item_limits(
        self, resolved: ResolvedStep, inputs: Mapping[str, Any], chosen: Mapping[str, str]
    ) -> tuple[dict[str, int], list[_Copy]]:
        """One run's limits, raised from its values, each entrant enum
        input in `chosen` taken as that option, and the files exec
        copies into its boxes, its memory what its
        declaration gives, its boxes' memory limits and the room it adds,
        with those files on top, and at least its boxes' memory limits,
        those files and exec's room (`exec_room_mb`). A program is compiled in a box
        of its own, before any run, and what it makes is what a run box
        takes, at most `PROGRAM_MB`. The primitive caps its step at
        this figure, handed to it in the step's job, and does not work it
        out again.
        """
        declaration = resolved.declaration
        numbers, programs = self._limit_values(declaration, inputs, chosen)
        limits = declaration.item_limits(numbers, programs)
        held = inputs.get(PROGRAMS)
        given: dict[str, dict[str, Any]] = held["programs"] if isinstance(held, dict) else {}
        copies = [
            _Copy(PROGRAM_MB * 1024, "the compiled program")
            for values in (inputs, *given.values())
            if PROGRAM in values
        ]
        kb = sum(copy.kb for copy in copies)
        boxes_mb = sum(
            box
            for each in (numbers, *programs.values())
            if not isinstance(box := each.get(BOX_MEMORY, 0), frozenset)
        )
        least = math.ceil(boxes_mb + Decimal(kb) / 1024) + exec_room_mb()
        limits["memory_mb"] = max(limits["memory_mb"] + math.ceil(kb / 1024), least)
        return limits, copies

    def _largest(self, name: str) -> int:
        """The most any part of the input may hold, which is what an old
        reader of `max_size` still sees.
        """
        entrant = self.task.entrant[name]
        if entrant.type not in FILES:
            return 0
        if entrant.part_details:
            return max(size for _, size in entrant.part_details)
        return entrant.form.max_size or DEFAULT_MAX_SIZE

    def _part_details(self, name: str) -> tuple[PartDetails, ...] | None:
        entrant = self.task.entrant[name]
        if not entrant.part_details:
            return None
        return tuple(
            PartDetails(title=title, max_size=size) for title, size in entrant.part_details
        )

    # The steps the planner adds

    def reserved(self) -> list[Problem]:
        """A workflow step named like the steps that build packages at the
        save (`environment_plan.PACKAGES`)."""
        return [
            Problem(
                path=("workflow",),
                message=f"The workflow has a step called {step.id}, and a name starting "
                f"{PACKAGES}- is for the steps that build packages at the save. Rename that step.",
            )
            for step in self.workflow.steps
            if step.id.startswith(f"{PACKAGES}-")
        ]

    def builds(self, exec_: PrimitiveDeclaration) -> list[Problem]:
        """A `build-<step>` step at the save for each step whose
        source is the task's own: given only the workflow's files, the
        task's settings and words written in, never the entrant's nor an
        input set for each run, so the same for every grading. It compiles that
        source with the `build` form of `exec_` and runs nothing, so a
        source that does not compile refuses the publication before it
        takes over. A programs-form step's own program of the task's
        is `build-<step>-<program>`. A workflow step of that name is refused.
        """
        problems: list[Problem] = []
        for step in self.workflow.steps:
            given = step.with_.get(PROGRAMS)
            sources = (
                {f"build-{step.id}-{name}": values for name, values in given.items()}
                if isinstance(given, dict)
                else {f"build-{step.id}": step.with_}
            )
            for build, values in sources.items():
                if not self._own_source(values):
                    continue
                if build in self.classes or build in self.program_steps:
                    taken = (
                        f"The workflow has a step called {build}"
                        if build in self.classes
                        else f"Another source of the workflow's is checked as {build}"
                    )
                    problems.append(
                        Problem(
                            path=("workflow",),
                            message=f"{taken}, the name the check that {step.id}'s source "
                            "compiles takes. Rename that step.",
                        )
                    )
                    continue
                ports = self.checked.steps[step.id].declaration.inputs
                if isinstance(given, dict):
                    ports = ports[PROGRAMS].inputs or {}
                inputs: dict[str, Any] = {}
                for key in BUILT:
                    if key in values:
                        value, _ = self._bind(values[key], ports[key], None)
                        if value is not _ABSENT:
                            inputs[key] = value
                if PROGRAM in inputs:
                    self._build(build, exec_, inputs, None)
        return problems

    def _entrant_source(self, given: Mapping[str, Any]) -> bool:
        """Whether a `program` the step gives, its own or a program's of its
        programs port, reads an entrant input, directly or through an
        earlier step that does: the code a compile error of the step is the
        entrant's.
        """
        programs = given.get(PROGRAMS)
        held = programs.values() if isinstance(programs, dict) else ()
        sources = [
            given.get(PROGRAM),
            *(each.get(PROGRAM) for each in held if isinstance(each, dict)),
        ]
        return any(
            (each.kind == "inputs" and each.name in self.entrant)
            or (each.kind == "steps" and _READS[self.reading[each.name]][0])
            for each in _references_in(sources)
        )

    def once_problems(self) -> list[Problem]:
        """A step given a `program`, `language` or `entry`, its own or a
        program's, that differs by run: it compiles once for every item of a
        batch, so its batch would build programs that differ, and tell the
        first one's for all of them.
        """
        problems: list[Problem] = []
        for step in self.workflow.steps:
            programs = step.with_.get(PROGRAMS)
            held = (
                [each for each in programs.values() if isinstance(each, dict)]
                if isinstance(programs, dict)
                else []
            )
            built = [given.get(key) for given in (step.with_, *held) for key in BUILT]
            if any(
                (each.kind == "inputs" and each.name in self.repeated)
                or (each.kind == "steps" and _READS[self.classes[each.name]][1])
                for each in _references_in(built)
            ):
                problems.append(
                    Problem(
                        path=("workflow",),
                        message=f"{step.id} is given a program, language or entry that differs by "
                        "run, but tells its compile once for every run. Give it one the same for "
                        "every run.",
                    )
                )
        return problems

    def _own_source(self, given: Mapping[str, Any]) -> bool:
        """Whether a program's `program`, `language` and `entry`, as the
        workflow gives them, are the task's own: they read no step, no
        entrant input and no input set for each run."""
        found = _references_in([given.get(key) for key in BUILT])
        return PROGRAM in given and all(
            each.kind == "workflow"
            or (each.kind == "inputs" and each.name not in self.entrant | self.repeated)
            for each in found
        )

    def _build(
        self, step: str, exec_: PrimitiveDeclaration, inputs: dict[str, Any], value: str | None
    ) -> None:
        """The step `step`, done once at the save, compiling `inputs` with
        the `build` form of `exec_`, for the value `value` when it is that
        value's program's."""
        named = {"value": {"name": value}} if value is not None else {}
        stepped, self.program_steps[step] = save_build(exec_, inputs, folders=(PROGRAM,), **named)
        assert stepped.limits is not None
        numbers, _ = self._limit_values(stepped, inputs, {})
        self.bound[(step, None)] = _Bound(inputs, [], None, stepped.item_limits(numbers))
        self.raising[step] = []
        self.once_ms[step] = stepped.limits.once_time_ms or 0

    def programs(self, exec_: PrimitiveDeclaration) -> list[Problem]:
        """The two steps of each value's `exec` program: `build-<value>`,
        compiling the folder at the save, and `exec-<value>`, compiling it
        again, from the machine's cache when it can, and running it on the
        JSON file of its group's runs the forge builds (`RUNS_FILE`), its
        manifest the folder's `program.yaml`, under its limits, with room
        for what it copies into its box. A workflow step of either name is
        refused.
        """
        problems: list[Problem] = []
        for name, program in self.task.programs.items():
            ids = self.task.groups[program.group]
            taken = [
                step
                for step in (f"build-{name}", f"exec-{name}")
                if step in self.classes or step in self.program_steps
            ]
            if taken:
                has = (
                    f"The workflow has a step called {taken[0]}"
                    if taken[0] in self.classes
                    else f"The check that a workflow step's source compiles is called {taken[0]}"
                )
                problems.append(
                    Problem(
                        path=("scoring", "values", name),
                        message=f"{has}, the name {name}'s program step takes. Rename the value "
                        "or the step.",
                    )
                )
                continue
            source = {
                PROGRAM: {"items": [{"task": program.folder}]},
                "language": {"value": program.language},
            }
            self._build(f"build-{name}", exec_, source, name)
            limited: dict[str, int | Decimal] = {"memory_limit": program.memory_limit}
            if program.time_limit is not None:
                limited["cpu_time_limit"] = program.time_limit
            inputs: dict[str, Any] = {
                **source,
                "data": {"files": {RUNS_FILE: {"runs": list(ids)}}},
                "manifest": {"task": program.manifest},
                **{name: {"value": limit} for name, limit in limited.items()},
            }
            run = exec_.for_step(tuple(inputs), EXEC_USE)
            assert isinstance(run, PrimitiveDeclaration) and run.limits is not None
            copies = [
                _Copy(PROGRAM_MB * 1024, f"the program of {name}"),
                _Copy(_pages(self.task_files[program.manifest].size), program.manifest),
            ]
            limits = run.item_limits(self._limit_values(run, inputs, {})[0])
            kb = sum(copy.kb for copy in copies)
            least = math.ceil(Decimal(program.memory_limit) + Decimal(kb) / 1024) + exec_room_mb()
            limits["memory_mb"] = max(limits["memory_mb"] + math.ceil(kb / 1024), least)
            self.bound[(f"exec-{name}", None)] = _Bound(inputs, [], None, limits, copies)
            self.raising[f"exec-{name}"] = []
            self.once_ms[f"exec-{name}"] = run.limits.once_time_ms or 0
            self.program_steps[f"exec-{name}"] = RunStep.model_validate(
                {
                    "class": "grading_once",
                    "cache": run.cache,
                    "boxes": 1,
                    "outputs": {**_declared(run), program.report: Type.NUMBER.value},
                    "words": _outcome_words(run.outputs),
                    "folders": (PROGRAM,),
                    "value": {"name": name, "report": program.report},
                    "inputs": inputs,
                }
            )
        return problems

    # Pipelines

    def pipelines(self) -> dict[PipelineKind, tuple[PipelineStep, ...]]:
        """The pipelines: the save's, each build of a source of the task's
        own (`builds`), the grading's, one line over every run in the task's
        order (#647), and the score run's, each value's program, which reads
        the runs a grading gave (Open question 27).
        """
        runs = tuple(run.id for run in self.task.runs)
        builds = tuple(
            PipelineStep(step=step, limits=self._limits(step, None))
            for step, made in self.program_steps.items()
            if made.value is None or made.value.report is None
        )
        scores = tuple(
            PipelineStep(step=step, limits=self._limits(step, None))
            for step, made in self.program_steps.items()
            if made.value is not None and made.value.report is not None
        )
        return {
            **({"save": builds} if builds else {}),
            "grading": self._grading(runs),
            **({"score": scores} if scores else {}),
        }

    def whole(self) -> tuple[PipelineStep, ...]:
        """Every step graded per submission laid out as one pipeline over
        every run in the task's order: a check's grading, done in the save's
        pipeline (`_check_copies`)."""
        return self._grading(tuple(run.id for run in self.task.runs))

    def _grading(self, runs: tuple[str, ...]) -> tuple[PipelineStep, ...]:
        """The grading's pipeline over `runs`, in that order: each workflow
        step."""
        return self._pipeline(
            [
                (step.id, None if self.classes[step.id] == "grading_once" else runs)
                for step in self.workflow.steps
            ]
        )

    def _once_outcomes(self, step_id: str) -> tuple[str, ...]:
        """The outcomes the step's declaration says it gives the same for
        every item of a batch."""
        outcome = self.checked.steps[step_id].declaration.outputs.get("outcome")
        return outcome.once_outcomes if outcome is not None else ()

    def _pipeline(self, held: list[tuple[str, tuple[str, ...] | None]]) -> tuple[PipelineStep, ...]:
        """The steps of one pipeline from the workflow steps it
        holds, each with the runs it holds of it, in the workflow's order,
        which they run in: a step reads only the steps before it.
        """
        return tuple(
            PipelineStep(
                step=step_id,
                runs=runs,
                limits=self._limits(step_id, runs),
                memory_by=self._memory_by(step_id, runs),
            )
            for step_id, runs in held
        )

    def _limits(self, step_id: str, runs: tuple[str, ...] | None) -> StepLimits:
        """A container's limits over the runs it holds: time summed, with
        what the step takes once before them added once, the rest the most
        of any run.
        """
        items = [self.bound[(step_id, run)].limits for run in (runs or (None,))]
        limits = {
            name: sum(item[name] for item in items)
            if name in BATCH_SCALED
            else max(item[name] for item in items)
            for name in LIMIT_NAMES
        }
        limits["time_ms"] += self.once_ms.get(step_id, 0)
        return StepLimits(**limits)

    def _memory_by(self, step_id: str, runs: tuple[str, ...] | None) -> dict[str, dict[str, int]]:
        """A container's memory over the runs it holds, the most of any, by
        the option of each entrant enum input a limit follows."""
        items = [self.bound[(step_id, run)] for run in (runs or (None,))]
        names = dict.fromkeys(name for item in items for name in item.memory_by)
        return {
            name: {
                option: max(
                    item.memory_by[name][option]
                    if name in item.memory_by
                    else item.limits["memory_mb"]
                    for item in items
                )
                for option in self.task.entrant[name].offered
            }
            for name in names
        }

    def fit(self, pipelines: Mapping[PipelineKind, Sequence[PipelineStep]]) -> list[Problem]:
        """Each pipeline within the run ceiling, refused at what raises its
        longest step's time, and each step's memory, with the files it
        copies, on the machine.
        """
        problems: list[Problem] = []
        ceiling = WALL_CEILING.total_seconds()
        for kind, steps in pipelines.items():
            total = wall_of([step.limits.time_ms for step in steps])
            if total <= ceiling:
                continue
            longest = max(steps, key=lambda step: step.limits.time_ms)
            raised = [name for step in (longest, *steps) for name in self.raising[step.step]]
            problems.append(
                Problem(
                    path=self._where(raised[0]) if raised else ("workflow",),
                    message=f"{PIPELINE_WORDS[kind]} take {math.ceil(total / 60)} minutes, but a "
                    f"pipeline may take at most {int(ceiling // 60)}. The longest, "
                    f"{longest.step}, takes {math.ceil(longest.limits.time_ms / 60_000)}.",
                )
            )
        told: set[str] = set()
        for steps in pipelines.values():
            for step in steps:
                wanted = step.limits.memory_mb
                if wanted <= self.machine.memory_mb or step.step in told:
                    continue
                told.add(step.step)
                chosen = self._chosen_problem(step)
                if chosen is not None:
                    problems.append(chosen)
                    continue
                copies = [
                    copy
                    for run in step.runs or (None,)
                    for copy in self.bound[(step.step, run)].copies
                ]
                largest = max(copies, key=lambda copy: copy.kb, default=None)
                such = (
                    f", the largest {largest.words} at {math.ceil(largest.kb / 1024)} MB,"
                    if largest is not None
                    else ""
                )
                problems.append(
                    Problem(
                        path=("workflow",),
                        message=f"The step {step.step} needs {wanted} MB of memory, with the "
                        f"files it copies in beside its programs{such} but no machine this task "
                        f"may run on has more than {self.machine.memory_mb}.",
                    )
                )
        return problems

    def _chosen_problem(self, step: PipelineStep) -> Problem | None:
        """A step too big only for some options the entrant may choose, such
        as a language whose compile needs more than any machine has,
        refused at the input that offers them."""
        for name, by in step.memory_by.items():
            over = [option for option, mb in by.items() if mb > self.machine.memory_mb]
            if over and len(over) < len(by):
                return Problem(
                    path=self._where(name),
                    message=f"The step {step.step} needs {max(by[each] for each in over)} MB of "
                    f"memory when {name} is {' or '.join(over)}, but no machine this task may "
                    f"run on has more than {self.machine.memory_mb}. Offer only the options "
                    "it holds.",
                )
        return None

    def _where(self, name: str) -> Path:
        """Where in the request the task fills an input."""
        if name in self.definition.inputs:
            return ("inputs", name)
        if name in self.definition.columns:
            return ("runs",)
        return ("inputs",)

    # What the save refuses and notes

    def refusals(self) -> list[Problem]:
        """A value or group shown during the contest that reads runs behind
        a tainted step done once per grading, which every run reads (11.4).
        `compiled` shown then is refused nothing (#656).
        """
        tainted = next(
            (
                step.id
                for step in self.workflow.steps
                if self.classes[step.id] == "grading_once"
                and self.bound[(step.id, None)].tainted is not None
            ),
            None,
        )
        if tainted is None:
            return []
        problems: list[Problem] = []
        for time, at, entry, runs in self._shown():
            if not runs:
                continue
            chain, beside = self._chain(tainted, None)
            why = "every run reads " + ", which reads ".join(f"`{step}`" for step in chain)
            why += f", which runs the entrant's code beside {_words(beside)}"
            why += _UNSHOWN.format(entry=entry)
            problems.append(
                Problem(
                    path=("scoring", "show", time, *at),
                    message=f"{entry} cannot be shown {SHOWN_WORDS[time]}: {why}. Show "
                    f"{entry} after_deadline instead.",
                )
            )
        return problems

    def notes(self) -> list[str]:
        """For each value or group shown during the contest reading runs
        whose own steps are tainted, that the entrant's code can signal a
        little about the hidden input through it (15.4).
        """
        found: list[str] = []
        for _, _, entry, runs in self._shown():
            example = next(
                (
                    (run.id, step.id)
                    for run in self.task.runs
                    if run.id in runs
                    for step in self.workflow.steps
                    if self.classes[step.id] == "grading_per_run"
                    and self.bound[(step.id, run.id)].tainted is not None
                ),
                None,
            )
            if example is None:
                continue
            run_id, step_id = example
            chain, beside = self._chain(step_id, run_id)
            found.append(
                f"{entry} reads runs whose own steps run the entrant's code beside what entrants "
                f"are not shown during the contest, such as `{chain[-1]}` beside "
                f"{_words(beside)} in the run {run_id}, so the entrant's code can signal a "
                f"little about it through what {entry} shows."
            )
        return found

    def _chain(self, step_id: str, run: str | None) -> tuple[list[str], dict[str, Any]]:
        """The steps from a tainted one to the one that runs the entrant's
        code beside a hidden file, and that file.
        """
        chain = [step_id]
        key = run if self.classes[step_id] not in ONCE else None
        tainted = self.bound[(step_id, key)].tainted
        assert tainted is not None
        while "reads" in tainted:
            step_id = tainted["reads"]
            chain.append(step_id)
            key = run if self.classes[step_id] not in ONCE else None
            tainted = self.bound[(step_id, key)].tainted
            assert tainted is not None
        return chain, tainted["beside"]

    def shown_outputs(self) -> list[Problem]:
        """An output `show` lists under `outputs` that a step gives for each
        run, and a field of a run entry that is an output given once, by a
        step done once or as the same for every item (`once_problems`):
        whether an output is either is known from the steps' classes.
        """
        once = {
            name
            for name, report in self.checked.reports.items()
            if self.classes[report.step] in ONCE
            or (report.port is not None and report.port.once is True)
        }
        return [
            Problem(path=("scoring", "show", *at), message=message)
            for at, message in once_problems(self.scoring.show, self.checked.reports, once)
        ]

    def _shown(self) -> Iterable[tuple[str, Path, str, set[str]]]:
        """Each value and run entry showing results that `show` lists during
        the contest, with its moment, where in that moment's lists it is,
        its name and the runs it reads: a run entry's own.
        """
        columns = self.task.columns
        for time in SHOWN_DURING:
            shown = self.scoring.show.moments()[time]
            for index, entry in enumerate(shown.values):
                yield time, ("values", index), entry, self._runs_read(entry)
            for index, each in enumerate(shown.runs):
                if results(each.of, each.fields, columns):
                    yield time, ("runs", index), each.of, set(self.task.groups.get(each.of, ()))

    def _runs_read(self, entry: str) -> set[str]:
        if entry in self.task.values.reads:
            groups = self.task.values.through(entry).groups
            return {run for group in groups for run in self.task.groups.get(group, ())}
        return set()

    # The plan's parts

    def run_steps(self) -> dict[str, RunStep]:
        steps: dict[str, RunStep] = {}
        for step in self.workflow.steps:
            resolved = self.checked.steps[step.id]
            declaration = resolved.declaration
            kind = self.classes[step.id]
            outputs = {**resolved.outputs, **self.task.manifest_outputs.get(step.id, {})}
            common: dict[str, Any] = {
                "class": kind,
                "cache": declaration.cache,
                "boxes": len(resolved.programs) or 1,
                "outputs": {
                    f"{name}?" if port.optional else name: port.type.value
                    for name, port in outputs.items()
                },
                "words": self._words_of(step.id),
                "folders": tuple(
                    sorted(
                        name
                        for name, port in declaration.inputs.items()
                        if port.type is Type.FOLDER and name in step.with_
                    )
                )
                or None,
                "compiled": True if step.id in self.compiling else None,
            }
            if kind in ONCE:
                bound = self.bound[(step.id, None)]
                steps[step.id] = RunStep.model_validate(
                    {**common, "inputs": bound.inputs, "tainted": bound.tainted}
                )
            else:
                common["once_outputs"] = (
                    tuple(name for name, port in resolved.outputs.items() if port.once is True)
                    or None
                )
                common["once_outcomes"] = self._once_outcomes(step.id) or None
                items = {
                    run.id: Item.model_validate(
                        {
                            "inputs": self.bound[(step.id, run.id)].inputs,
                            "tainted": self.bound[(step.id, run.id)].tainted,
                        }
                    )
                    for run in self.task.runs
                }
                steps[step.id] = RunStep.model_validate({**common, "items": items})
        return {**steps, **self.program_steps}

    def entrant_entries(self) -> dict[str, EntrantEntry]:
        return {
            name: EntrantEntry(
                type=each.type,
                options=each.options,
                parts=each.parts,
                max_size=self._largest(name) or None,
                part_details=self._part_details(name),
            )
            for name, each in sorted(self.task.entrant.items())
        }

    def reports(self) -> dict[str, ReportEntry]:
        found: dict[str, ReportEntry] = {}
        for name, report in self.checked.reports.items():
            port = report.port
            resolved = port
            if resolved is None:
                key = f"{report.program}.{report.output}" if report.program else report.output
                resolved = self.task.manifest_outputs.get(report.step, {}).get(key)
            if resolved is not None and resolved.type not in COLUMN_TYPES:
                continue
            number = resolved is not None and resolved.type is Type.NUMBER
            found[name] = ReportEntry(
                step=report.step,
                output=f"{report.program}.{report.output}" if report.program else report.output,
                better=resolved.better if number and resolved is not None else None,
                at_least=resolved.at_least if number and resolved is not None else None,
                at_most=resolved.at_most if number and resolved is not None else None,
                outcomes=resolved.outcomes if resolved is not None else None,
            )
        return found

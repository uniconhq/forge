from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from forge.domain.content import named_by
from forge.domain.definitions import VALUE_NAME
from forge.domain.environment import Environment
from forge.domain.plan_basics import ReportEntry, StepLimits
from forge.domain.run_plan.plan_helpers import _leaves
from forge.domain.run_plan.records import (
    BLOB_ID,
    COMMIT,
    ONCE,
    PIPELINES,
    SCHEMA_VERSION,
    Inputs,
    PipelineKind,
    RunId,
    StepClass,
    StepId,
    Taint,
)
from forge.domain.types import Type
from forge.domain.yaml_models import Model, Problem


class FileFact(Model):
    """A file a step is given: its size in bytes, an upload's own from its
    pointer, and its git blob id, which changes with what it holds.
    """

    size: Annotated[int, Field(ge=0)]
    blob: Annotated[str, Field(pattern=BLOB_ID)]


class PinnedWorkflow(Model):
    """The run workflow the task names: the reference it wrote, the forge's
    id for it, the commit its version stood at when the task was saved,
    each of its files a step is given, and the packages its own programs use.
    """

    ref: str
    id: Annotated[str, Field(min_length=1)]
    commit: Annotated[str, Field(pattern=COMMIT)]
    files: dict[str, FileFact] = Field(default_factory=dict)
    environment: Environment | None = None


class PartDetails(Model):
    """One part of an entrant input: the title on its form, and the most that
    part may hold, in bytes.
    """

    title: str | None = None
    max_size: Annotated[int, Field(ge=1)]


class EntrantEntry(Model):
    """An input the entrant gives: its type, an enum's options, the parts it
    is given in, and on a file or folder the most it may hold, in bytes.
    `max_size` is the largest part's when the input is given in parts.
    `part_details` is one per part, in order, when a part has a title or
    its own size.
    """

    type: Type
    options: tuple[str, ...] | None = None
    parts: Annotated[int, Field(ge=1)] | None = None
    max_size: Annotated[int, Field(ge=1)] | None = None
    part_details: tuple[PartDetails, ...] | None = None


class RunEntry(Model):
    """A run: its id, its key with a part as `{part: <n>}`, and whether it
    is early, its results shown during the contest.
    """

    id: RunId
    key: dict[str, Any]
    early: bool


class Item(Model):
    """One run of a step done per run: its inputs, and why it is tainted."""

    inputs: Inputs
    tainted: Taint | None = None


class ValueStep(Model):
    """The value a step serves the `exec` program of, never a workflow
    step's: its name, and for the program's run, the report it gives the
    value's number under."""

    name: Annotated[str, Field(pattern=VALUE_NAME.pattern)]
    report: str | None = None


class CheckStep(Model):
    """The check a step is a copy for: its place in the task's `checks`,
    from 1, and the step it copies."""

    index: Annotated[int, Field(ge=1)]
    of: StepId


class RunStep(Model):
    """One workflow step bound to the task's values: its class, whether it
    takes the cache, the boxes one item uses at once, its outputs, the
    words each outcome among them may be (`words`), its folder ports, and
    its inputs once or an item per run, by run id, each with why it is
    tainted. A step graded per run says what exec gives the same for every
    item (`once_outputs`, `once_outcomes`), and a step that compiles the
    entrant's code says `compiled` reads it. A value's program is two steps
    of its own (`value`): compiled once at the save, and run once per
    grading after the runs it reads. A check's copy of a step graded per
    submission says which (`check`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    class_: StepClass = Field(alias="class")
    cache: bool
    boxes: Annotated[int, Field(ge=1)]
    outputs: dict[str, str]
    words: dict[str, tuple[str, ...]] | None = None
    folders: tuple[str, ...] | None = None
    once_outputs: tuple[str, ...] | None = None
    once_outcomes: tuple[str, ...] | None = None
    compiled: Literal[True] | None = None
    tainted: Taint | None = None
    value: ValueStep | None = None
    check: CheckStep | None = None
    inputs: Inputs | None = None
    items: dict[RunId, Item] | None = None

    @property
    def once(self) -> bool:
        return self.class_ in ONCE

    def gives_once(self, output: str) -> bool:
        """Whether the step gives its output `output`, a port of its own, once:
        it is done once, or gives the output the same for every item. A report
        is given once when its step gives its `output` once."""
        return self.once or output in (self.once_outputs or ())


class PipelineStep(Model):
    """One step of a pipeline: the workflow step it runs, the runs it
    holds, none for a step done once, and its container's limits, its
    memory the most any option the entrant may choose needs.
    `memory_by` gives, for each entrant enum input a limit follows, such
    as the language, the memory each of its options needs, which a grading
    reserves for the submission's own (`RunPlan.chosen`). A pipeline's steps
    run one after another in its order (#630).
    """

    step: StepId
    runs: tuple[RunId, ...] | None = Field(default=None, min_length=1)
    limits: StepLimits
    memory_by: dict[str, dict[str, int]] = Field(default_factory=dict)

    def chosen(self, inputs: Mapping[str, Any]) -> PipelineStep:
        """The step as a submission's `inputs` runs it: its memory the
        least that each entrant enum input it follows allows, by the option
        chosen. When any input it follows is not given, or is an option the
        plan no longer offers, as on a regrade, it keeps the plan's most."""
        allowed: list[int] = []
        for name, by in self.memory_by.items():
            value = inputs.get(name, {}).get("value")
            if value not in by:
                return self
            allowed.append(by[value])
        if not allowed:
            return self
        limits = self.limits.model_copy(update={"memory_mb": min(allowed)})
        return self.model_copy(update={"limits": limits})


class ReleasedSplit(Model):
    """The split a grading takes when it is made while the task's results
    are released (9.4): the ids of the runs shown then.
    """

    early: tuple[RunId, ...]


class Confirmation(Model):
    """A column the entrant could set, with the entrant inputs that let
    them. The plan lists every one, whether or not its save asked the
    organiser to confirm it (#504), which it does only when they change.
    """

    column: str
    inputs: tuple[str, ...] = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class FilesRead:
    """What one pipeline step reads: task files and workflow files by path,
    a folder's files each by itself, entrant inputs with their part, and
    earlier steps' outputs.
    """

    task: frozenset[str] = frozenset()
    workflow: frozenset[str] = frozenset()
    entrant: frozenset[tuple[str, int | None]] = frozenset()
    outputs: frozenset[tuple[str, str]] = frozenset()


class RunPlan(Model):
    """A task's plan, worked out at its save and again from a publication's
    files whenever one is read."""

    schema_version: Literal[6] = SCHEMA_VERSION
    workflow: PinnedWorkflow
    inner_workflows: tuple[PinnedWorkflow, ...] = ()
    task_files: dict[str, FileFact]
    entrant: dict[str, EntrantEntry]
    runs: tuple[RunEntry, ...]
    steps: dict[StepId, RunStep]
    pipelines: dict[PipelineKind, tuple[PipelineStep, ...]]
    reports: dict[str, ReportEntry]
    notes: tuple[str, ...] = ()
    confirmations: tuple[Confirmation, ...] = ()
    released: ReleasedSplit | None = None

    def pinned(self, pin: int) -> PinnedWorkflow:
        """The workflow of pin `pin`: the task's own for 0, and inner pin k
        at index k - 1."""
        if pin == 0:
            return self.workflow
        return self.inner_workflows[pin - 1]

    def pipeline(self, kind: PipelineKind) -> tuple[PipelineStep, ...]:
        """The steps of one pipeline, none when it is left out."""
        return self.pipelines.get(kind, ())

    def for_split(self, released: bool) -> RunPlan:
        """The plan as a grading made `released` or not reads it: made
        while the task's results are released, each run early as the
        released split says; otherwise, or when a release moves nothing,
        the plan as it is.
        """
        split = self.released
        if not released or split is None:
            return self
        early = set(split.early)
        return self.model_copy(
            update={
                "runs": tuple(
                    run.model_copy(update={"early": run.id in early}) for run in self.runs
                ),
                "released": None,
            }
        )

    def chosen(self, inputs: Mapping[str, Any]) -> RunPlan:
        """The plan as a submission's `inputs` runs it: each pipeline step
        reserving the memory its options need (`PipelineStep.chosen`)."""
        return self.model_copy(
            update={
                "pipelines": {
                    kind: tuple(step.chosen(inputs) for step in steps)
                    for kind, steps in self.pipelines.items()
                }
            }
        )

    def items_of(self, held: PipelineStep) -> list[tuple[str | None, Inputs]]:
        """The inputs of each run a pipeline step holds, in its order, or of
        the one run of a step done once, with no run.
        """
        step = self.steps[held.step]
        if held.runs is None:
            return [(None, step.inputs or {})]
        items = step.items or {}
        return [(run, items[run].inputs) for run in held.runs]

    def held_runs(self) -> dict[StepId, frozenset[RunId]]:
        """The runs each step done per run is done for, as its pipelines
        hold them."""
        found: dict[StepId, set[RunId]] = {}
        for kind in PIPELINES:
            for held in self.pipeline(kind):
                found.setdefault(held.step, set()).update(held.runs or ())
        return {step: frozenset(runs) for step, runs in found.items()}

    def files_read(self, held: PipelineStep) -> FilesRead:
        """Every file, entrant input and output a pipeline step reads."""
        task: set[str] = set()
        workflow: set[str] = set()
        entrant: set[tuple[str, int | None]] = set()
        outputs: set[tuple[str, str]] = set()
        for _, inputs in self.items_of(held):
            for value in _leaves(inputs.values()):
                if "task" in value:
                    task |= named_by(self.task_files, value["task"])
                elif "workflow" in value:
                    pin = value.get("pin", 0)
                    workflow |= named_by(self.pinned(pin).files, value["workflow"])
                elif "entrant" in value:
                    entrant.add((value["entrant"], value.get("part")))
                elif "step" in value:
                    outputs.add((value["step"], value["output"]))
        return FilesRead(
            frozenset(task), frozenset(workflow), frozenset(entrant), frozenset(outputs)
        )

    def task_paths(self) -> tuple[str, ...]:
        """Every file of the publication a step is given, sorted, but one
        only a check's copies are given, on which no grading depends."""
        copies: set[str] = set()
        graded: set[str] = set()
        for kind in PIPELINES:
            for held in self.pipeline(kind):
                read = self.files_read(held).task
                (copies if self.steps[held.step].check is not None else graded).update(read)
        return tuple(
            sorted(path for path in self.task_files if path in graded or path not in copies)
        )

    def checks(self) -> tuple[int, ...]:
        """The place of each of the task's checks, from 1, in order."""
        return tuple(
            sorted({step.check.index for step in self.steps.values() if step.check is not None})
        )


@dataclass(frozen=True, slots=True)
class RunPlanCheck:
    """Every problem a task's plan is refused for, each at its path in
    the request, and the plan when there is none.
    """

    problems: list[Problem]
    plan: RunPlan | None


@dataclass(frozen=True, slots=True)
class FilesNamed:
    """The task's files and folders, and the workflow's, that a step is
    given in some run, a folder ending in `/`. `inner` is the same for
    each pin from 1.
    """

    task: frozenset[str]
    workflow: frozenset[str]
    inner: dict[int, frozenset[str]] = field(default_factory=dict)

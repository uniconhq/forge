from collections.abc import Mapping
from dataclasses import dataclass, field

from forge.domain.blocks.check import values_given
from forge.domain.declared_inputs import DeclaredInput, declared_inputs
from forge.domain.definitions import DEFAULT_RATE, DEFAULT_SUBMISSIONS
from forge.domain.errors import InvalidName
from forge.domain.ids import TaskId
from forge.domain.roles import Role, task_scope
from forge.domain.workflow_definition import parse_workflow_ref
from forge.domain.workflows import Yanked
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import task_files, workflows
from forge.services.access import Organiser, require
from forge.services.planning import _workflow


@dataclass(frozen=True, slots=True)
class DefaultLimits:
    """The submission limits a task has when its `task.yaml` sets none: at
    most `max` in all, and at most `count` in any `per` seconds."""

    max: int = DEFAULT_SUBMISSIONS
    count: int = DEFAULT_RATE.count
    per: int = DEFAULT_RATE.per


@dataclass(frozen=True, slots=True)
class WorkflowForm:
    """What the task form is built from: the workflow the task's `task.yaml`
    names, as written, and the inputs it declares, in the order the
    workflow gives them, or `problem`, the reason there are none: no
    workflow named, or one that cannot be read or is in an old form; and
    `newer`, the workflow's latest version when it
    comes after the one the task names, which the task keeps until someone
    saves it naming another (Task 10.6.5). `text_values` names the values
    that give text, in the file's order, and `value_words` the words of each
    that gives an outcome as it is, which a check may expect. `limits` are
    what a task allows when its `task.yaml` sets none, for the form to show.
    """

    workflow: str | None
    inputs: tuple[DeclaredInput, ...] = ()
    problem: str | None = None
    newer: str | None = None
    text_values: tuple[str, ...] = ()
    value_words: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    yanked: Yanked | None = None
    limits: DefaultLimits = DefaultLimits()


@action
async def workflow_form(ctx: Context, organiser: Organiser, task: TaskId) -> WorkflowForm:
    """The inputs of the workflow the task's `task.yaml`
    names as it is saved now, a draft included, read at its version as the
    organiser, the way a save reads it. Needs the observer role at the task.
    A task that names no workflow, or one that cannot be read, is answered
    with the reason and nothing else, since the form is how it is mended.
    """
    require(organiser, task_scope(task), Role.OBSERVER)
    head = await ctx.forge.content.list_files(organiser.identity, task)
    document = (await task_files.read_at(ctx, task, head.version)).request
    named = document.get("workflow")
    plain, _ = values_given(document, {}, {})
    if not isinstance(named, str):
        return WorkflowForm(
            None,
            problem="The task does not name a workflow yet. Choose one.",
            text_values=plain,
        )
    try:
        ref = parse_workflow_ref(named.strip())
    except InvalidName as invalid:
        return WorkflowForm(named, problem=invalid.detail, text_values=plain)
    newer = await workflows.newer_version(ctx, organiser.identity, ref)
    opened = await _workflow(ctx, organiser.identity, ref)
    marks = await workflows.yanks_of(ctx, list(opened.pins.values()))
    yanked = marks.get(opened.pins.get(str(ref).rsplit("@", 1)[0], ""), {}).get(ref.version)
    workflow = opened.found.definition if opened.found is not None else None
    problems = opened.problems
    if workflow is None:
        return WorkflowForm(
            str(ref),
            problem=problems[0]["message"] if problems else None,
            newer=newer,
            yanked=yanked,
            text_values=plain,
        )
    types = {name: each.type.value for name, each in workflow.inputs.items()}
    resolved = await workflows.resolved_outputs(ctx, organiser.identity, ref, workflow)
    words = {
        name: tuple(output.port.outcomes)
        for name, output in (resolved[0] if resolved is not None else {}).items()
        if output.port is not None and output.port.outcomes is not None
    }
    texts, value_words = values_given(document, types, words)
    return WorkflowForm(
        str(ref),
        newer=newer,
        yanked=yanked,
        text_values=texts,
        value_words=value_words,
        inputs=declared_inputs(workflow, resolved[1] if resolved is not None else None),
    )

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from forge.domain.content import FileSet, WrittenEdit
from forge.domain.definitions import (
    STATEMENT_FILE,
    State,
    TaskDefinition,
    statement_written,
)
from forge.domain.environment import EnvironmentLock
from forge.domain.errors import ConfirmationRequired
from forge.domain.identity import Identity
from forge.domain.ids import TaskId
from forge.domain.publication_record import Publication
from forge.domain.run_task import RunsFile, RunTask
from forge.domain.save_effect import ReadChanges, as_extra
from forge.domain.yaml_models import Problem
from forge.runtime.context import Context
from forge.services import gradings, names, planning
from forge.services.planning import Checked, _content
from forge.services.task_save import sources
from forge.services.task_save.effect import _programs_again, _save_effect, _scored_again
from forge.services.task_save.guards import _leaderboard_reads, _shown_before_runs
from forge.services.task_save.records import PIN_MOVED
from forge.services.task_save.stored_facts import RUNS_UNREAD
from forge.services.task_save.writing import _contest, _contest_running


def _checked_first(checked: Checked) -> bool:
    """Whether a save is checked by a save row before it takes over, and its
    submissions are graded again only then."""
    return checked.run_plan is not None and bool(checked.run_plan.pipeline("save"))


async def _ask(
    ctx: Context,
    task: TaskId,
    checked: Checked,
    latest: Publication | None,
    question: str | None,
    changed: tuple[str, ...],
    again: tuple[str, ...],
    scores: bool,
    read: ReadChanges,
    basis: str,
    *,
    anew: bool,
    pinned: bool = False,
) -> None:
    """Refuse a save not yet confirmed with `ConfirmationRequired` when it
    asks first: while its contest runs, before it publishes anything new
    (#449); when a column the entrant could set is new or
    set through other inputs than under the latest publication (#504); and
    when it moves the workflow's pin, `pinned`, with submissions to grade
    again (11.8). One question asks all of them, `self_reported` listing
    each such column with the entrant's inputs that let them set it, and
    `asked` being what a confirmation answers it with, `basis`.
    """
    assert checked.definition is not None
    regrades, rescores = (
        await gradings.to_regrade(
            ctx, task, limit=checked.definition.submissions.max, scores=scores
        )
        if changed
        else (0, 0)
    )
    asks: list[str] = []
    if anew and await _contest_running(ctx, task):
        asks.append("The contest is running, so this save asks before it publishes.")
    if pinned and regrades + rescores:
        asks.append(PIN_MOVED)
    if question is not None:
        asks.append(question)
    if checked.hiding:
        asks.append("This save hides things entrants may have seen or kept.")
    if not asks:
        return
    effect = await _save_effect(
        ctx,
        task,
        checked.definition,
        latest,
        changed,
        regrades,
        read,
        rescores=rescores,
        steps=again,
        scored_steps=_scored_again(checked) if scores else (),
        checked_first=_checked_first(checked),
        programs=_programs_again(checked, again),
    )
    marks = checked.run_task.self_reported if question and checked.run_task else {}
    raise ConfirmationRequired(
        " ".join([*asks, "Publish it, or keep it as a draft."]),
        hiding=checked.hiding,
        changes=[*changed],
        regrades=regrades + rescores,
        **as_extra(effect),
        **(
            {"self_reported": {name: sorted(inputs) for name, inputs in sorted(marks.items())}}
            if marks
            else {}
        ),
        asked=basis,
    )


async def _statement_ready(
    ctx: Context, as_: Identity, task: TaskId, head: FileSet, written: Mapping[str, WrittenEdit]
) -> list[Problem]:
    contest = await _contest(ctx, task)
    if contest is None or contest.state is State.DRAFT:
        return []
    name = (await names.names_of(ctx, [task])).get(task)
    entry = contest.entry(name) if name is not None else None
    if entry is None or entry.withdrawn or contest.release_of(entry) >= contest.end:
        return []
    if statement_written(await _content(ctx, as_, task, STATEMENT_FILE, head, written)):
        return []
    return [
        Problem(
            path=(STATEMENT_FILE,),
            message=f"{contest.label_of(entry.id)} · {entry.id}: its statement is not written yet.",
        )
    ]


@dataclass(frozen=True, slots=True)
class _SaveRefusals:
    """What a save of the state refuses beside its plan."""

    ctx: Context
    as_: Identity
    task: TaskId
    head: FileSet
    written: Mapping[str, WrittenEdit]

    async def moved(self, definition: TaskDefinition, pins: Mapping[str, str]) -> list[Problem]:
        return await sources._moved_workflows(self.ctx, self.task, definition, pins)

    async def withdrawn(self, pinned: Mapping[str, str]) -> list[Problem]:
        return await sources._yanked_workflows(self.ctx, self.task, pinned)

    async def previous(self) -> RunsFile | Problem | None:
        # What the entrant may give is kept from the latest publication.
        publications = await self.ctx.forge.workspaces.list_publications(self.task)
        if not publications:
            return None
        found = await sources._runs_file_of(self.ctx, self.task, publications[-1])
        return found if found is not None else Problem(path=(), message=RUNS_UNREAD)

    async def submitted(self) -> bool:
        return await sources._submitted(self.ctx, self.task)

    async def asks(self, definition: TaskDefinition) -> list[Problem]:
        return [
            *await _statement_ready(self.ctx, self.as_, self.task, self.head, self.written),
            *await _leaderboard_reads(self.ctx, self.task, definition),
        ]

    async def hiding(self, definition: TaskDefinition, run_task: RunTask) -> list[str]:
        return await _shown_before_runs(self.ctx, self.task, definition, run_task)


async def check(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    request: Mapping[str, Any],
    *,
    lock: EnvironmentLock | None = None,
) -> Checked:
    """Check a save of the task `request` over the files at `head` with
    `written` over them, as `as_`: its plan (`planning.plan`) with every
    refusal a save makes. `lock` is one just prepared.
    """
    refusals = _SaveRefusals(ctx, as_, task, head, written)
    return await planning.plan(ctx, as_, task, head, written, request, refusals=refusals, lock=lock)

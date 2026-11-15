from collections.abc import Mapping, Sequence

from forge.domain.content import FileSet, WrittenEdit
from forge.domain.definitions import TaskDefinition
from forge.domain.identity import Identity
from forge.domain.ids import TaskId
from forge.domain.publication_record import Publication
from forge.domain.release import in_words, reveal_of
from forge.domain.roles import contest_id_of, task_scope
from forge.domain.save_effect import ReadChanges, SaveEffect, effect_of
from forge.runtime.context import Context
from forge.services import names, timelines
from forge.services.planning import Checked, _present
from forge.services.task_save import sources
from forge.services.task_save.writing import _contest


async def _report(
    ctx: Context, task: TaskId, definition: TaskDefinition, checked: Checked
) -> list[str]:
    """The note beside what the save's effect says: the task's reveal in words
    when it hides anything (something its `show` lists under `after_deadline`).
    The scoring changes, and the leaderboards the save moves, are the effect's.
    """
    contest = await _contest(ctx, task)
    name = (await names.names_of(ctx, [task])).get(task)
    if contest is None or name is None:
        return []
    entry = contest.entry(name)
    found: list[str] = []
    hides = checked.run_task is not None and not checked.run_task.show.after_deadline.empty
    if entry is not None and hides:
        extensions = await timelines.every_extension(ctx, contest_id_of(task_scope(task)))
        found.append(
            f"{name} shows its hidden results on {in_words(reveal_of(contest, entry, extensions))}."
        )
    return found


async def _save_effect(
    ctx: Context,
    task: TaskId,
    definition: TaskDefinition,
    latest: Publication | None,
    changed: tuple[str, ...],
    regrades: int,
    read: ReadChanges,
    *,
    rescores: int = 0,
    steps: Sequence[str] = (),
    scored_steps: Sequence[str] = (),
    checked_first: bool = False,
    programs: tuple[str, ...] = (),
) -> SaveEffect:
    """What saving `definition` over the latest publication does, in the
    words a running contest asks with before a save and a save that
    published answers with: how many submissions it grades again and how
    many it only scores again, the steps each runs again, whether that
    waits for the save's check, and the values whose program runs again.
    """
    name = (await names.names_of(ctx, [task])).get(task)
    before = await sources._definition_of(ctx, task, latest) if latest is not None else None
    return effect_of(
        name or definition.name,
        before,
        definition,
        await _contest(ctx, task),
        changes=changed,
        regrades=regrades,
        rescores=rescores,
        graded=bool(await sources._graded_under(ctx, task)),
        read=read,
        submitted=await sources._submitted(ctx, task),
        unread=latest is not None and before is None,
        steps=steps,
        scored_steps=scored_steps,
        checked_first=checked_first,
        programs=programs,
    )


def _programs_again(checked: Checked, steps: Sequence[str]) -> tuple[str, ...]:
    """The values whose `exec` program a submission runs again, each in a
    container of its own, of the steps that run again."""
    plan = checked.run_plan
    if plan is None or not steps:
        return ()
    return tuple(
        value.name
        for step in steps
        if step in plan.steps
        and (value := plan.steps[step].value) is not None
        and value.report is not None
    )


def _scored_again(checked: Checked) -> tuple[str, ...]:
    """The steps a submission only scored again runs: its score run's."""
    plan = checked.run_plan
    if plan is None:
        return ()
    return tuple(dict.fromkeys(each.step for each in plan.pipeline("score")))


async def _differing(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    published: FileSet,
) -> set[str]:
    """Every file that differs between the state a save leaves, forge's
    files built for it among them, and the latest publication: one only in either, and one in both
    with other content. A file the save writes is compared by its content,
    any other by its token, which is the same for the same content.
    """
    state = _present(head, written)
    then = set(published.tokens)
    differ = state ^ then
    for path in state & then:
        if path in written:
            content = written[path].content
            before = await ctx.forge.content.read_file(as_, task, path, at=published.version)
            if before.content != content:
                differ.add(path)
        elif head.tokens[path] != published.tokens[path]:
            differ.add(path)
    return differ

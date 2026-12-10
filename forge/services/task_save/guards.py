import builtins
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from forge.domain.ci_files.task_file import forge_writes
from forge.domain.content import (
    UNTOKENED_FILE,
    UNTOKENED_REMOVAL,
    Edit,
    FileSet,
    WrittenEdit,
    check_written_path,
)
from forge.domain.definitions import (
    ADMIN_ONLY_FILES,
    State,
    TaskDefinition,
    admin_only_changes,
    admin_only_refusal,
)
from forge.domain.errors import AdminOnly, InvalidInputs, ReservedPath
from forge.domain.ids import TaskId
from forge.domain.leaderboard_task_check import Scored, across, leaderboards_of
from forge.domain.publication_record import Publication
from forge.domain.release import in_words
from forge.domain.roles import contest_id_of, task_scope
from forge.domain.run_task import (
    RunTask,
    ShownUnder,
    fewer_runs,
    hidden_again,
    openness,
    shown_under,
    unreleased,
)
from forge.domain.yaml_models import Path, Problem
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import entrant_view, names, timelines
from forge.services.access import Organiser
from forge.services.planning import _content
from forge.services.task_save import sources
from forge.services.task_save.writing import _contest

log = get_logger(__name__)


async def _shown_before_runs(
    ctx: Context,
    task: TaskId,
    definition: TaskDefinition,
    run_task: RunTask | None,
) -> list[str]:
    """Warnings for T7 and T10: what entrants are shown now (`shown_now`)
    that the save hides again or shows later, and each value shown during
    the contest that would read fewer runs. A take-back does not undo an
    earlier exposure.
    """
    now = await shown_now(ctx, task)
    if now is None:
        return []
    keys = {run.id: run.key for run in run_task.runs} if run_task is not None else {}
    problems = hidden_again(now.shown, definition.scoring, keys, now.rank)
    if run_task is not None and now.reads is not None:
        problems += fewer_runs([(now.shown, now.reads)], run_task)
    return [
        f"Under the publication entrants are on, saved {in_words(now.live.at)}: "
        f"{problem['message']}"
        for problem in problems
    ]


@dataclass(frozen=True, slots=True)
class ShownNow:
    """What entrants are shown now: the live publication, what its `show`
    shows of its runs with the moments, the runs each value read, and how
    soon each moment shows (`openness`)."""

    live: Publication
    shown: ShownUnder
    reads: Mapping[str, frozenset[str]] | None
    rank: Mapping[str, int]


async def shown_now(ctx: Context, task: TaskId) -> ShownNow | None:
    """What entrants are shown now, under the live publication, the one they
    are on, not a newer one not yet taken over; none while nothing was
    shown, no submission graded and the task never served, or while the
    live publication does not read. What `after_release` lists counts only
    if the live publication was the task's own during a release.
    """
    publications = await ctx.forge.workspaces.list_publications(task)
    own = await entrant_view.live(ctx, task, publications)
    if not own:
        return None
    if not (await sources._graded_under(ctx, task) or await _served(ctx, task, publications)):
        return None
    live = own[-1]
    definition = await sources._definition_of(ctx, task, live)
    if definition is None:
        return None
    runs = await sources._runs_file_of(ctx, task, live)
    shown = shown_under(
        definition.scoring, {run.id: run.key for run in runs.runs} if runs is not None else {}
    )
    periods = await timelines.released_periods(ctx, task)
    if not any(end is None or live.at <= end for _, end in periods):
        shown = unreleased(shown)
    rank = openness(released=bool(periods), revealed=await _task_revealed(ctx, task))
    return ShownNow(live, shown, runs.reads if runs is not None else None, rank)


async def _task_revealed(ctx: Context, task: TaskId) -> bool:
    """Whether the task has closed for every row of its contest, so what
    `after_deadline` lists is shown; a contest or task that does not read has
    not.
    """
    contest = await _contest(ctx, task)
    name = (await names.names_of(ctx, [task])).get(task)
    if contest is None or name is None:
        return False
    reveal = await timelines.reveal(ctx, contest_id_of(task_scope(task)), contest, name)
    return reveal is not None and reveal <= ctx.now


async def _served(
    ctx: Context, task: TaskId, publications: Sequence[Publication]
) -> builtins.set[str]:
    """The publications whose files entrants may have been served: each
    that was the task's own (`published.live`) at some time since its
    timeline first released it, as the contest's settings read now.
    """
    contest = await _contest(ctx, task)
    name = (await names.names_of(ctx, [task])).get(task)
    entry = contest.entry(name) if contest is not None and name is not None else None
    if contest is None or entry is None or contest.state is State.DRAFT:
        return set()
    opened = max(contest.start, contest.release_of(entry))
    if opened > ctx.now:
        return set()
    return _own_since(await entrant_view.live(ctx, task, publications), opened)


def _own_since(own: Sequence[Publication], since: datetime) -> builtins.set[str]:
    """Each of the task's own publications, `own` in order, that was its
    own at some time since `since`. A publication's time is from when it
    was made to when the next one was, which a save row passing later than
    that only shortens.
    """
    return {
        each.id
        for index, each in enumerate(own)
        if index + 1 == len(own) or own[index + 1].at > since
    }


async def _leaderboard_reads(
    ctx: Context, task: TaskId, definition: TaskDefinition
) -> list[Problem]:
    """What the contest's leaderboards ask of the task (stage 5, phase 5.7),
    against the values the save would give it: every value a column reads
    of it is kept, by its name, and no column would be refused across files
    for what the task's values now read (`leaderboard_checks.across`). Each
    problem names the leaderboard and the column, at the value it is about when
    the task still gives it, else at `scoring.values`. A leaderboard whose own
    check finds anything is the contest's to mend, and asks nothing here.
    """
    contest = await _contest(ctx, task)
    name = (await names.names_of(ctx, [task])).get(task)
    if contest is None or name is None or not contest.leaderboards:
        return []
    values = definition.scoring.values
    problems: list[Problem] = []
    for each in across(contest, leaderboards_of(contest), {name: Scored(values)}):
        path: Path = (
            ("scoring", "values", each.value) if each.value in values else ("scoring", "values")
        )
        problem = Problem(path=path, message=each.saved)
        if problem not in problems:
            problems.append(problem)
    return problems


async def _refuse_admin_only(
    ctx: Context,
    organiser: Organiser,
    task: TaskId,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> None:
    as_ = organiser.identity
    keys = admin_only_changes("task", before, after)
    for path in ADMIN_ONLY_FILES:
        if path in written and written[path].content != await _content(
            ctx, as_, task, path, head, {}
        ):
            keys.append(path)
    if keys:
        log.info("publications.refused", task=task, keys=keys, user_id=organiser.user.id)
        scope = await names.labelled(ctx, task_scope(task))
        raise AdminOnly(admin_only_refusal(scope.name, keys), keys=keys)


def _refuse_reserved(written: Mapping[str, Edit]) -> None:
    for path in written:
        check_written_path(path)
    reserved = sorted(path for path in written if forge_writes(path))
    if reserved:
        raise ReservedPath(
            f"Unicon writes {', '.join(reserved)} itself, not from the files a save sends.",
            paths=reserved,
        )


def _refuse_untokened_removals(changes: Mapping[str, Edit]) -> None:
    """A removal names the file as it was read, so one with no token, which
    would remove whatever is there now, is refused naming each.
    """
    untokened = sorted(
        path for path, edit in changes.items() if edit.content is None and edit.token is None
    )
    if untokened:
        raise InvalidInputs(
            UNTOKENED_REMOVAL,
            errors=[{"input": path, "message": UNTOKENED_FILE} for path in untokened],
        )

"""A task's save rows, and what follows a row that has just ended.

A task's grading is one row and one run (`forge.services.gradings`, #647).
A publication whose plan holds steps done at the save is checked by a
`save` row of its own before it takes over (`queue_save`): until that row
ends `done` and passed, its steps done once finished and every check of
the task given what it expects, the task's publication is the one before (`published.task`), so
entrants keep being graded on it.

`concluded` follows a row's run, once read: a `system_error` is tried again once by
itself as any row is (`gradings.notice`); and a save row that ends `done`
and passed lets its publication take over (`published.live`).
Grading the task's submissions again, when that publication changed how the
task grades, runs in the background too (`take_over`); until it has, the
row's `taken_over_at` is empty, and the next save of the task or
organiser's read of it finishes it, so a take-over whose work failed or
never ran is not lost.

`checks` reads a task's save rows for its organisers: where each
publication not yet taken over stands (`Check`), and `failed` each check
that refused one (`FailedCheck`, SIMPLER-CORE.md 9.6); a take-over still
waiting is finished in the background. A save of the same files as a
publication whose checking was refused, or that is `unchecked` since the
save that made it failed after publishing, checks it again
(`check_again`). Nothing refuses that save.
"""

from collections.abc import Collection, Sequence
from dataclasses import replace

from sqlalchemy import func, select

from forge.db.tables import Grading
from forge.db.tables.gradings import PASSED, SAVE
from forge.domain.grading import UNFINISHED, GradingStatus
from forge.domain.ids import PublicationId, TaskId
from forge.domain.publication_record import Check, Publication, failed_checks
from forge.domain.regrades import RegradeCause
from forge.domain.run_plan import RunPlan
from forge.domain.step_data import all_passed
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import entrant_view, gradings, places, timelines

log = get_logger(__name__)


async def concluded(ctx: Context, row: Grading) -> None:
    """What follows a row that has just been concluded, in the unit of work
    that concluded it: its retry by itself for a `system_error`, and the
    publication taking over for a save row `done` that passed.
    """
    status = GradingStatus(row.status)
    if status is GradingStatus.SYSTEM_ERROR:
        await gradings.notice(ctx, [row])
    elif row.pipeline == SAVE and passed(row):
        _take_over_later(ctx, TaskId(row.task_id))


def passed(row: Grading) -> bool:
    """Whether a save row ended `done` and passed (`step_data.all_passed`),
    so its publication takes over."""
    return row.status == GradingStatus.DONE and all_passed(row.result)


async def queue_save(
    ctx: Context, task: TaskId, publication: PublicationId, plan: RunPlan, by: int | None
) -> Grading | None:
    """The save row that checks a task's new `publication` before it
    takes over, none when its plan holds no step done at the save. Every
    save row of the task still unfinished is cancelled first, since a later
    save replaces what it checked. Called under the task's hold.
    """
    checking = (
        await ctx.db.scalars(
            select(Grading)
            .where(
                Grading.task_id == task,
                Grading.pipeline == SAVE,
                Grading.status.in_([status.value for status in UNFINISHED]),
            )
            .with_for_update()
        )
    ).all()
    for row in checking:
        await gradings.stop(ctx, row)
    if not plan.pipeline("save"):
        return None
    attempts = await ctx.db.scalar(
        select(func.max(Grading.attempt)).where(
            Grading.pipeline == SAVE, Grading.publication_id == publication
        )
    )
    return gradings.new_row(
        ctx,
        task=task,
        workspace=None,
        submission=None,
        number=None,
        version=None,
        submitted_at=None,
        publication=publication,
        attempt=(attempts or 0) + 1,
        key=None,
        submitted_by=by,
        pipeline=SAVE,
    )


async def checks(ctx: Context, task: TaskId, made: Sequence[Publication]) -> dict[str, Check]:
    """Where each of the task's publications, `made`, that has not taken
    over stands, by its id, for its organisers, from its latest save row: a
    `system_error` still `checking` while its retry by itself may come; and
    `unchecked` for one checked first that has no row, its save having failed
    after it was made. A take-over still waiting is finished in the
    background.
    """
    rows = (
        (
            await ctx.db.execute(
                select(Grading)
                .where(Grading.task_id == task, Grading.pipeline == SAVE)
                .order_by(Grading.publication_id, Grading.attempt.desc())
                .distinct(Grading.publication_id)
            )
        )
        .scalars()
        .all()
    )
    if any(passed(row) and row.taken_over_at is None for row in rows):
        _take_over_later(ctx, task)
    found: dict[str, Check] = {each.id: "unchecked" for each in made if each.checked_first}
    for row in rows:
        check = _check_of(ctx, row)
        if check is None:
            found.pop(row.publication_id, None)
        else:
            found[row.publication_id] = check
    return found


async def failed(
    ctx: Context, task: TaskId, refused: Collection[Publication]
) -> dict[str, Publication]:
    """Each publication of the task in `refused` with what refused it, from
    its latest save row, for its organisers: each check that failed, each
    outcome with the colour its plan lists, and the log of each build of
    its packages that failed; one whose row graded nothing is left out."""
    if not refused:
        return {}
    given = {each.id: each for each in refused}
    rows = (
        (
            await ctx.db.execute(
                select(Grading)
                .where(
                    Grading.task_id == task,
                    Grading.pipeline == SAVE,
                    Grading.publication_id.in_(sorted(given)),
                )
                .order_by(Grading.publication_id, Grading.attempt.desc())
                .distinct(Grading.publication_id)
            )
        )
        .scalars()
        .all()
    )
    found: dict[str, Publication] = {}
    for row in rows:
        publication = given[PublicationId(row.publication_id)]
        plan = await entrant_view.plan_at(ctx, task, publication.version)
        colours = {
            name: entry.outcomes
            for name, entry in plan.reports.items()
            if entry.outcomes is not None
        }
        found[row.publication_id] = replace(
            publication,
            failed_checks=failed_checks(row.result, colours),
            failed_packages=tuple((row.result or {}).get("packages", ())),
        )
    return found


async def check_again(
    ctx: Context, task: TaskId, publication: PublicationId, plan: RunPlan, by: int | None
) -> Check | None:
    """Where a save of the same files as `publication` leaves it: checked
    again, by a new save row, when its checking was refused, replaced or
    `unchecked`, the last when its plan holds steps done at the save and
    it has no row, since the save that made it failed after publishing.
    Called under the task's hold. An `unchecked` publication refuses no
    save.
    """
    latest = await ctx.db.scalar(
        select(Grading)
        .where(Grading.pipeline == SAVE, Grading.publication_id == publication)
        .order_by(Grading.attempt.desc())
        .limit(1)
    )
    if latest is None:
        check: Check | None = "unchecked" if plan.pipeline("save") else None
    else:
        check = _check_of(ctx, latest)
    if check in ("refused", "replaced", "unchecked"):
        await queue_save(ctx, task, publication, plan, by)
        log.info("pipelines.checked_again", task=task, publication=publication)
        return "checking"
    return check


async def checking(ctx: Context, publication: PublicationId) -> bool:
    """Whether a save row still checks `publication` before it takes over,
    as `checks` tells its organisers: its latest row not finished, or a
    system error its retry by itself may still follow. One refused,
    replaced or with no row never takes over by itself."""
    latest = await ctx.db.scalar(
        select(Grading)
        .where(Grading.pipeline == SAVE, Grading.publication_id == publication)
        .order_by(Grading.attempt.desc())
        .limit(1)
    )
    return latest is not None and _check_of(ctx, latest) == "checking"


def _check_of(ctx: Context, row: Grading) -> Check | None:
    status = GradingStatus(row.status)
    if status in UNFINISHED:
        return "checking"
    if passed(row):
        return None
    if status is GradingStatus.CANCELLED:
        return "replaced"
    if status is GradingStatus.SYSTEM_ERROR and not row.automatic and ctx.settings.retry_failed:
        return "checking"
    return "refused"


async def take_over(ctx: Context, task: TaskId) -> None:
    """Finish each take-over of the task still waiting: a save row that
    passed and is not marked taken over. The task is graded again against
    its publication when that is still the task's and changed how it
    grades, then the row is marked, in one unit of work under the task's
    hold, so a take-over is done once. A take-over that makes the task's
    first live publication starts making its places ahead, as a save does
    that makes one live at once (`places.ahead_at`); one after a
    publication live already, such as one that needed no check while an
    earlier one waited for its own, makes none again.
    """
    await timelines.hold_task(ctx, task)
    waiting = (
        (
            await ctx.db.execute(
                select(Grading)
                .where(
                    Grading.task_id == task,
                    Grading.pipeline == SAVE,
                    Grading.taken_over_at.is_(None),
                    PASSED,
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not waiting:
        return
    current = await entrant_view.task(ctx, task)
    taking = {row.publication_id for row in waiting}
    if current is not None and all(each.id in taking for each in current.publications):
        # No publication was live before this take-over.
        places.ahead_at(ctx, task)
    for row in waiting:
        row.taken_over_at = ctx.now
        if current is None or current.publication.id != row.publication_id:
            continue
        log.info("pipelines.took_over", task=task, publication=row.publication_id)
        if current.publication.grading_changed:
            await gradings.regrade(
                ctx,
                task,
                current.publication.id,
                cause=RegradeCause.SAVE,
                by=row.submitted_by,
                limit=current.definition.submissions.max,
                scores=current.publication.scores_only,
            )


def _take_over_later(ctx: Context, task: TaskId) -> None:
    async def finish(later: Context) -> None:
        await take_over(later, task)

    ctx.in_background(finish)

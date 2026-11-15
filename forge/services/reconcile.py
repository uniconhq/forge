"""Mending the platform's records after a restore. A database restored
from a backup lacks the gradings of every submission made since
the backup, and the forge is where submissions are kept, so `unicon-forge
reconcile` reads them there, once, when the operator runs it.

For each contest of every org the platform made and each task
with a publication, for each entrant of the contest, whatever became of it,
it lists its submissions of the task and inserts, for any that has no
grading at all, one queued grading against the task's current publication,
attempt 1, with the idempotency key its protected version's note carries
and nobody named as its submitter, which the forge's list does not say; its
run starts once it commits. A submit of the same submission sent again
meanwhile cannot make a second row: the key is unique for a workspace and
task. A grading whose run cannot start
ends as a system error, which the sweep retries once by itself and staff
after that.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from forge.db.tables import Grading
from forge.db.tables.gradings import FRONT
from forge.domain.errors import NotFound, PortError
from forge.domain.ids import WorkspaceId
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import entrant_view, entrants, gradings
from forge.services.entrant_view import PublishedTask

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Reconciled:
    """What a run did: how many contests it read, how many submissions it
    found at the forge, and how many gradings it inserted for the ones that
    had none.
    """

    contests: int
    submissions: int
    inserted: int


async def reconcile(ctx: Context) -> Reconciled:
    """Give every submission without gradings its gradings, over every
    contest.
    """
    contests = seen = inserted = 0
    for contest, settings in await entrant_view.every_contest(ctx):
        contests += 1
        try:
            tasks = await entrant_view.tasks(ctx, contest, settings)
        except PortError as exc:
            log.warning("reconcile.contest_unreadable", contest=contest, error=type(exc).__name__)
            continue
        workspaces = await entrants.workspaces_of(ctx, contest)
        for task in tasks:
            found, made = await _task(ctx, task, workspaces)
            seen += found
            inserted += made
    log.info("reconcile.done", contests=contests, submissions=seen, inserted=inserted)
    return Reconciled(contests, seen, inserted)


async def _task(
    ctx: Context, task: PublishedTask, workspaces: list[WorkspaceId]
) -> tuple[int, int]:
    graded = set(
        (
            await ctx.db.execute(
                select(Grading.submission_id).where(Grading.task_id == task.id, FRONT).distinct()
            )
        ).scalars()
    )
    seen = inserted = 0
    # Read without the task's hold, which would keep a save or a release
    # waiting on the forge calls below: a row made as a release or a
    # take-back lands takes either split, and either is safe, since what is
    # shown is decided when served (stage 5 section 6 item 32).
    released = await entrant_view.results_released(ctx, task.id)
    for workspace in workspaces:
        try:
            submissions = await ctx.forge.workspaces.list_submissions(workspace, task.id)
        except NotFound:
            continue
        except PortError as exc:
            log.warning(
                "reconcile.place_unreadable",
                workspace=workspace,
                task=task.id,
                error=type(exc).__name__,
            )
            continue
        seen += len(submissions)
        for made in submissions:
            if made.id in graded:
                continue
            try:
                async with ctx.db.begin_nested():
                    gradings.queue_submission(
                        ctx,
                        task=task.id,
                        workspace=workspace,
                        submission=made,
                        publication=task.publication,
                        key=made.key,
                        at=made.at,
                        submitted_by=None,
                        released_split=released,
                    )
                    await ctx.db.flush()
            except IntegrityError:
                log.warning(
                    "reconcile.key_taken", task=task.id, workspace=workspace, number=made.number
                )
                continue
            inserted += 1
            log.info("reconcile.graded", task=task.id, workspace=workspace, number=made.number)
    return seen, inserted

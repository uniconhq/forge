from sqlalchemy import select

from forge.db.tables import Grading, Regrade
from forge.db.tables.gradings import FRONT, SCORE
from forge.domain.grading import UNFINISHED, GradingStatus
from forge.domain.ids import PublicationId, TaskId
from forge.runtime.context import Context
from forge.services.gradings.lookups import finish
from forge.services.gradings.row_steps import _regraded


async def stop(ctx: Context, row: Grading) -> None:
    """Cancel an unfinished grading a rejudge or a later save replaces, and
    its unfinished score rows. A run at the CI goes on, and is never read.
    """
    finish(ctx, row, GradingStatus.CANCELLED)
    await stop_scores(ctx, row)


async def stop_scores(ctx: Context, row: Grading) -> None:
    """Cancel `row`'s unfinished score rows that no one else holds. One
    held is left to end: what it scores no longer takes it."""
    unfinished = [status.value for status in UNFINISHED]
    for each in (
        await ctx.db.scalars(
            select(Grading)
            .where(
                Grading.pipeline == SCORE,
                Grading.scored_id == row.id,
                Grading.status.in_(unfinished),
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).all():
        finish(ctx, each, GradingStatus.CANCELLED)


async def behind(ctx: Context, task: TaskId, publication: PublicationId) -> bool:
    """Whether the task's submissions were never graded again against
    `publication`: it has no regrade recorded, and a submission's latest
    attempt that `regrade` would grade again grades against another. So a
    save that published a change to how the task grades and stopped before
    its regrade is told apart from one whose regrade found nothing to do,
    and from submissions made since, already graded against it.
    """
    recorded = await ctx.db.scalar(
        select(Regrade.id)
        .where(Regrade.task_id == task, Regrade.publication_id == publication)
        .limit(1)
    )
    if recorded is not None:
        return False
    rows = (
        (
            await ctx.db.execute(
                select(Grading)
                .where(Grading.task_id == task, FRONT)
                .order_by(Grading.submission_id, Grading.attempt)
            )
        )
        .scalars()
        .all()
    )
    return any(row.publication_id != publication for row in _regraded(rows).values())

import uuid

from sqlalchemy import select

from forge.db.tables import Grading
from forge.db.tables.gradings import GRADING, SAVE, SCORE
from forge.domain.errors import NotFound
from forge.domain.grading import GradingStatus
from forge.domain.ids import OrgId, TaskId, WorkspaceId
from forge.domain.live import Nudge, NudgeKind
from forge.domain.publication_record import Publication
from forge.domain.roles import task_scope
from forge.domain.run_plan import PipelineKind
from forge.runtime.context import Context

KINDS: dict[str, PipelineKind] = {GRADING: "grading", SAVE: "save", SCORE: "score"}


async def find(ctx: Context, grading: uuid.UUID, *, lock: bool = False) -> Grading | None:
    """The grading by its id, held until the unit of work ends when `lock`,
    and then read afresh.
    """
    query = select(Grading).where(Grading.id == grading)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await ctx.db.execute(query)).scalar_one_or_none()


async def publication_of(ctx: Context, row: Grading) -> Publication:
    """The publication the grading grades against. `NotFound` when the task
    no longer has it.
    """
    for found in await ctx.forge.workspaces.list_publications(TaskId(row.task_id)):
        if found.id == row.publication_id:
            return found
    raise NotFound(f"{row.task_id} has no publication {row.publication_id}")


def org_of(row: Grading) -> OrgId:
    return OrgId(task_scope(TaskId(row.task_id)).org)


def kind_of(row: Grading) -> PipelineKind:
    """The plan's pipeline the row runs."""
    return KINDS[row.pipeline]


def finish(ctx: Context, row: Grading, status: GradingStatus, *, error: str | None = None) -> None:
    """End the grading with `status`, waiting for nothing more. A save row
    also tells the task's organisers that its checks ended, naming the
    publication, with no entrant and no contest.
    """
    row.status = status
    row.finished_at = ctx.now
    row.error = error
    changed(ctx, row)
    if row.pipeline == SAVE:
        ctx.nudge(
            Nudge(
                NudgeKind.CHECKS,
                row.publication_id,
                scope=task_scope(TaskId(row.task_id)),
            )
        )


def changed(ctx: Context, row: Grading) -> None:
    """Nudge whoever may hear of the grading that it moved, once the unit of
    work commits: the members of the entrant whose workspace it grades, and the
    organisers who observe its task. Every write of a grading's status
    calls this, which is what moves a contestant's submissions while they
    watch; a grading is the platform's own and no push from the forge will
    ever name one. Every move of a save row goes to the organisers alone,
    since it grades no entrant's submission; a score row's to no one, since
    the grading it scores is nudged once it ends (`scored_ended`).
    """
    if row.pipeline == SCORE:
        return
    owner = (
        None
        if row.pipeline == SAVE
        else ctx.forge.workspaces.owner_of(WorkspaceId(row.workspace_id))
    )
    ctx.nudge(
        Nudge(
            NudgeKind.GRADING,
            str(row.id),
            entrant=str(owner.entrant_id) if owner is not None else None,
            scope=task_scope(TaskId(row.task_id)),
        )
    )


async def scored_ended(ctx: Context, row: Grading) -> None:
    """Nudge whoever may hear of the grading an ended score row of its own
    scores, since its values moved."""
    if row.scored_id is None or row.scored_check is not None:
        return
    scored = await find(ctx, row.scored_id)
    assert scored is not None
    changed(ctx, scored)


async def scored_cancelled(ctx: Context, row: Grading) -> bool:
    """Whether `row` is a score row whose scored row was cancelled, so it
    is neither started nor retried."""
    if row.scored_id is None:
        return False
    status = await ctx.db.scalar(select(Grading.status).where(Grading.id == row.scored_id))
    return status == GradingStatus.CANCELLED


def staff_cancelled(row: Grading) -> bool:
    """Whether staff ended the grading's submission by cancelling it, which,
    while it is the latest attempt, is final: a retry, a rejudge and a
    save's regrade grade it no more, and, unless an earlier attempt of it
    finished with a result, it is left out of what a task's
    `submissions.max` counts.
    """
    return row.status == GradingStatus.CANCELLED and row.cancel_reason is not None

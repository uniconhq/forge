import uuid

from sqlalchemy import select

from forge.db.tables import Grading
from forge.db.tables.gradings import SCORE
from forge.domain.errors import Conflict, NotFound, WrongStatus
from forge.domain.grading import (
    FINISHED,
    STATUS_WORDS,
    UNFINISHED,
    GradingStatus,
    cancel_reason,
)
from forge.domain.ids import PublicationId, TaskId
from forge.domain.regrades import RegradeCause
from forge.domain.roles import Role, task_scope
from forge.log import get_logger
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import entrant_view, timelines
from forge.services.access import Organiser, require
from forge.services.gradings import attempt_history, regrading
from forge.services.gradings.attempt_history import record
from forge.services.gradings.following import stop_scores
from forge.services.gradings.lookups import finish, staff_cancelled
from forge.services.gradings.records import GradingRecord, Rejudged
from forge.services.gradings.room import _over_limit
from forge.services.gradings.row_state import latest_with_result, previous_with_result
from forge.services.gradings.row_steps import _line, _managed

log = get_logger(__name__)


@action
async def cancel(
    ctx: Context, organiser: Organiser, grading: uuid.UUID, reason: str
) -> GradingRecord:
    """End a submission whose latest grading reads as a system error by
    cancelling that grading, with `reason`, a sentence its contestant reads.
    A submission an earlier attempt of which finished with a result keeps
    counting as that result; one with no such attempt is void.
    `InvalidReason` for an empty sentence or one over `CANCEL_REASON_MAX`
    characters, `WrongStatus` for a grading that is not a system error, and
    `Conflict` for one with a later attempt, which is the one to cancel. The
    task is held alone, as by a retry, so a retry by itself under way lands
    its attempt first and the cancel finds it.
    """
    sentence = cancel_reason(reason)
    found = await _managed(ctx, organiser, grading, lock=False)
    await timelines.hold_task(ctx, TaskId(found.task_id))
    attempts = await _line(ctx, found)
    row = next(attempt for attempt in attempts if attempt.id == grading)
    status = GradingStatus(row.status)
    if status is not GradingStatus.SYSTEM_ERROR:
        raise WrongStatus(
            "Only a grading that failed with a system error can be cancelled, and this one "
            f"{STATUS_WORDS[status]}.",
            current=status.value,
        )
    if any(other.attempt > row.attempt for other in attempts):
        raise Conflict("This submission has a later attempt. Cancel that one instead.")
    finish(ctx, row, GradingStatus.CANCELLED, error=row.error)
    row.cancel_reason = sentence
    await ctx.db.flush()
    log.info("gradings.cancelled", grading=str(row.id), user_id=organiser.user.id)
    good = previous_with_result(attempts, row)
    return record(ctx, row, latest=True, last_good=good.attempt if good else None)


@action
async def retry(ctx: Context, organiser: Organiser, grading: uuid.UUID) -> GradingRecord:
    """A new attempt of a submission's latest grading once it is finished,
    against the publication it graded against, the old attempt kept as it
    is. `WrongStatus` for one that is not finished and for a submission
    staff cancelled, which that ends, and `Conflict` for one with a later
    attempt, which is the one to retry, or while another attempt of it is
    graded. The task is held alone, as by a save and a rejudge, so no
    regrade numbers an attempt from rows read before this one landed. A
    submission with no result, delayed or over the limit, is graded again
    only while its entrant has room under the task's `submissions.max`, and
    otherwise the new attempt ends `over_limit` at once, as the grading's
    `retry_limit` said it would; no one grades one past the most. The new
    attempt belongs to the regrade the old one belonged to.
    """
    found = await _managed(ctx, organiser, grading, lock=False)
    await timelines.hold_task(ctx, TaskId(found.task_id))
    attempts = await _line(ctx, found)
    row = next(attempt for attempt in attempts if attempt.id == grading)
    status = GradingStatus(row.status)
    if status not in FINISHED:
        raise WrongStatus(
            f"This grading {STATUS_WORDS[status]} and has not finished, so it cannot be "
            "retried yet.",
            current=status.value,
        )
    if staff_cancelled(row):
        raise WrongStatus(
            "The organisers cancelled this submission, which ends it, so it is not graded again.",
            current=status.value,
        )
    if any(other.attempt > row.attempt for other in attempts):
        raise Conflict("This submission has a later attempt. Retry that one instead.")
    if any(GradingStatus(other.status) in UNFINISHED for other in attempts):
        raise Conflict(
            "Another attempt of this submission is still being graded. Wait for it to finish."
        )
    over = await _over_limit(ctx, row, attempts)
    made = await attempt_history._next_attempt(
        ctx,
        row,
        PublicationId(row.publication_id),
        attempts,
        over_limit=over,
    )
    await ctx.db.flush()
    log.info(
        "gradings.retried", grading=str(row.id), attempt=made.attempt, over_limit=over is not None
    )
    good = latest_with_result(attempts)
    return record(ctx, made, latest=True, last_good=good.attempt if good else None)


@action
async def score_again(ctx: Context, organiser: Organiser, grading: uuid.UUID) -> GradingRecord:
    """Run a submission's scoring again, its grading kept: its open score
    rows are stopped and a new one queued at the publication its last one
    scored against, in the regrade that one belonged to, as a retry is.
    `WrongStatus` for a grading that is not done, and `Conflict` for one
    with a later attempt, or with no scoring to run. The task is held
    alone, as by a retry.
    """
    found = await _managed(ctx, organiser, grading, lock=False)
    await timelines.hold_task(ctx, TaskId(found.task_id))
    attempts = await _line(ctx, found)
    row = next(attempt for attempt in attempts if attempt.id == grading)
    status = GradingStatus(row.status)
    if status is not GradingStatus.DONE:
        raise WrongStatus(
            f"Only a done grading can be scored again, and this one {STATUS_WORDS[status]}.",
            current=status.value,
        )
    if any(other.attempt > row.attempt for other in attempts):
        raise Conflict("This submission has a later attempt. Score that one instead.")
    last = await ctx.db.scalar(
        select(Grading)
        .where(
            Grading.pipeline == SCORE, Grading.scored_id == row.id, Grading.scored_check.is_(None)
        )
        .order_by(Grading.attempt.desc())
        .limit(1)
    )
    if last is None:
        raise Conflict("This grading has no scoring to run again.")
    await stop_scores(ctx, row)
    made = await attempt_history.queue_score(ctx, row, PublicationId(last.publication_id))
    await ctx.db.flush()
    log.info("gradings.scored_again", grading=str(row.id), attempt=made.attempt)
    return record(ctx, row, latest=True, scored=True)


@action
async def rejudge(ctx: Context, organiser: Organiser, task: TaskId) -> Rejudged:
    """A new attempt of every submission's latest attempt, against the
    task's current publication. `NotFound` for a task with no publication.
    The task is held alone, as a save holds it, so a save's regrade and
    this one each start from every attempt the other made. It is recorded
    as a regrade of many, a `rejudge` by the organiser.
    """
    require(organiser, task_scope(task), Role.MANAGER)
    await timelines.hold_task(ctx, task)
    current = await entrant_view.task(ctx, task)
    if current is None:
        raise NotFound(
            "The task has no publication to grade against yet. Save it so that it publishes."
        )
    return await regrading.regrade(
        ctx,
        task,
        current.publication.id,
        cause=RegradeCause.REJUDGE,
        by=organiser.user.id,
        limit=current.definition.submissions.max,
    )

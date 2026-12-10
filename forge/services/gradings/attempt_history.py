import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import func, select

from forge.db.tables import Grading
from forge.db.tables.gradings import SCORE
from forge.domain.grading import GradingStatus
from forge.domain.ids import PublicationId, TaskId, WorkspaceId
from forge.runtime.context import Context
from forge.services.gradings.following import stop_scores
from forge.services.gradings.records import GradingRecord
from forge.services.gradings.row_state import HAS_RESULT, has_result
from forge.services.gradings.starting import new_row


def record(
    ctx: Context,
    row: Grading,
    *,
    latest: bool,
    last_good: int | None = None,
    retry_limit: int | None = None,
    scored: bool = False,
) -> GradingRecord:
    """The grading as an organiser reads it, `latest` saying whether it is
    its submission's latest attempt and `last_good` the latest earlier one
    that finished with a result, kept only on a latest attempt that has not
    finished with one itself, since that is when it counts; and
    `retry_limit` the `submissions.max` a retry of it now would end over;
    `scored` whether it has a score row.
    """
    status = GradingStatus(row.status)
    return GradingRecord(
        id=row.id,
        task=TaskId(row.task_id),
        workspace=WorkspaceId(row.workspace_id),
        submission_number=row.submission_number,
        submitted_at=row.submitted_at,
        publication=PublicationId(row.publication_id),
        attempt=row.attempt,
        latest=latest,
        submitted_by=row.submitted_by,
        status=status,
        error=row.error,
        result=row.result,
        queued_at=row.queued_at,
        dispatched_at=row.dispatched_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        cancel_reason=row.cancel_reason,
        automatic=row.automatic,
        last_good=last_good if latest and not has_result(row) else None,
        limit=row.submission_limit if status is GradingStatus.OVER_LIMIT else None,
        retry_limit=retry_limit if latest else None,
        regrade=row.regrade_id,
        scored=scored,
    )


async def latest_of(ctx: Context, rows: Iterable[Grading]) -> frozenset[uuid.UUID]:
    """The gradings among `rows`, none a save row, that are the latest
    attempt on their line, worked out over every attempt of it, read or not.
    """
    listed = list(rows)
    submissions = sorted({row.submission_id for row in listed})
    if not submissions:
        return frozenset()
    found = await ctx.db.execute(
        select(Grading.submission_id, Grading.pipeline, func.max(Grading.attempt))
        .where(Grading.submission_id.in_(submissions))
        .group_by(Grading.submission_id, Grading.pipeline)
    )
    last = {(submission, pipeline): attempt for submission, pipeline, attempt in found.all()}
    return frozenset(
        row.id for row in listed if row.attempt == last.get((row.submission_id, row.pipeline))
    )


async def scored_of(ctx: Context, rows: Iterable[Grading]) -> frozenset[uuid.UUID]:
    """The gradings among `rows` that have a score row."""
    ids = [row.id for row in rows]
    if not ids:
        return frozenset()
    return frozenset(
        await ctx.db.scalars(
            select(Grading.scored_id)
            .where(Grading.pipeline == SCORE, Grading.scored_id.in_(ids))
            .distinct()
        )
    )


async def last_goods(ctx: Context, rows: Iterable[Grading]) -> dict[uuid.UUID, int]:
    """For each grading among `rows`, none a save row, the latest earlier
    attempt on its line that finished with a result, worked out over every
    attempt of it, read or not; a grading with none is left out.
    """
    listed = list(rows)
    submissions = sorted({row.submission_id for row in listed})
    if not submissions:
        return {}
    found = await ctx.db.execute(
        select(Grading.submission_id, Grading.pipeline, Grading.attempt).where(
            Grading.submission_id.in_(submissions), HAS_RESULT
        )
    )
    done: dict[tuple[str, str], list[int]] = {}
    for submission, pipeline, attempt in found.all():
        done.setdefault((submission, pipeline), []).append(attempt)
    goods: dict[uuid.UUID, int] = {}
    for row in listed:
        line = (row.submission_id, row.pipeline)
        earlier = [attempt for attempt in done.get(line, ()) if attempt < row.attempt]
        if earlier:
            goods[row.id] = max(earlier)
    return goods


async def _next_attempt(
    ctx: Context,
    row: Grading,
    publication: PublicationId,
    attempts: Sequence[Grading],
    *,
    automatic: bool = False,
    regrade: uuid.UUID | None = None,
    over_limit: int | None = None,
    released_split: bool | None = None,
) -> Grading:
    """The next attempt on `row`'s line against `publication`, in the
    regrade `regrade` when given and otherwise in the one `row` belongs to,
    ended at once over the limit with `over_limit`, taking the split
    `released_split` says, and with none, the one `row` took, as a retry
    does. What `row` scores no longer counts, so its unfinished score rows
    are cancelled.
    """
    await stop_scores(ctx, row)
    return new_row(
        ctx,
        task=TaskId(row.task_id),
        workspace=row.workspace_id,
        submission=row.submission_id,
        number=row.submission_number,
        version=row.submission_version,
        submitted_at=row.submitted_at,
        publication=publication,
        attempt=max(other.attempt for other in attempts) + 1,
        key=None,
        submitted_by=row.submitted_by,
        automatic=automatic,
        regrade=regrade or row.regrade_id,
        over_limit=over_limit,
        pipeline=row.pipeline,
        released_split=row.released_split if released_split is None else released_split,
        scored=row.scored_id,
        scored_check=row.scored_check,
    )


async def queue_score(
    ctx: Context,
    row: Grading,
    publication: PublicationId,
    *,
    check: int | None = None,
    regrade: uuid.UUID | None = None,
) -> Grading:
    """A score row for `row`, or for its check `check`, at `publication`, in
    the regrade `regrade`: the first on its line, or the next attempt."""
    line = list(
        await ctx.db.scalars(
            select(Grading)
            .where(
                Grading.pipeline == SCORE,
                Grading.scored_id == row.id,
                Grading.scored_check.is_not_distinct_from(check),
            )
            .order_by(Grading.attempt)
        )
    )
    if line:
        return await _next_attempt(ctx, line[-1], publication, line, regrade=regrade)
    return new_row(
        ctx,
        task=TaskId(row.task_id),
        workspace=None,
        submission=None,
        number=None,
        version=None,
        submitted_at=None,
        publication=publication,
        attempt=1,
        key=None,
        submitted_by=row.submitted_by,
        regrade=regrade,
        pipeline=SCORE,
        released_split=row.released_split,
        scored=row.id,
        scored_check=check,
    )

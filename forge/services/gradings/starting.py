import uuid
from datetime import datetime

from sqlalchemy import ColumnElement, and_, select

from forge.db.tables import Grading
from forge.db.tables.gradings import GRADING, SAVE, SCORE
from forge.domain.ci_files.facts import held_steps, memory_of, minutes_of, step_path
from forge.domain.errors import Forbidden, Misconfigured, NotFound, PortError, Rejected
from forge.domain.grading import WORKFLOW_FILES, Dispatch, GradingStatus, RunInput
from forge.domain.identity import AsOrgAccount
from forge.domain.ids import PublicationId, SubmissionId, TaskId, VersionId, WorkspaceId, new_id
from forge.domain.publication_record import Publication
from forge.domain.run_plan import slot_of
from forge.domain.submissions import Submitted
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import org_accounts, pipelines, run_read
from forge.services.credentials import CannotDecrypt
from forge.services.gradings.lookups import (
    changed,
    find,
    finish,
    kind_of,
    org_of,
    scored_cancelled,
    scored_ended,
)
from forge.services.gradings.records import (
    ACCOUNT_NOT_READY,
    NO_ANSWER,
    NO_RUN,
    NO_SLOT,
    PUBLICATION_GONE,
    REFUSED,
    WITHDRAWN,
)

log = get_logger(__name__)


def new_row(
    ctx: Context,
    *,
    task: TaskId,
    workspace: str | None,
    submission: str | None,
    number: int | None,
    version: str | None,
    submitted_at: datetime | None,
    publication: PublicationId,
    attempt: int,
    key: str | None,
    submitted_by: int | None,
    automatic: bool = False,
    regrade: uuid.UUID | None = None,
    over_limit: int | None = None,
    pipeline: str = GRADING,
    released_split: bool = False,
    scored: uuid.UUID | None = None,
    scored_check: int | None = None,
) -> Grading:
    """A new `queued` grading, added to the unit of work, whose run starts once the unit of work
    commits; a start that never runs leaves the row `queued`, which the
    sweep ends and retries. `automatic` when the platform
    makes it by itself, retrying the attempt before it, and `regrade` naming
    the regrade of many it belongs to. With `over_limit`, the task's
    `submissions.max` its entrant has no room left under, it is ended
    `over_limit` at once instead, and nothing runs. A save row has no
    submission. `released_split` when the grading takes its plan's released
    split, fixed for the row (`RunPlan.for_split`). A score row names the
    row it scores, `scored`, and the check, `scored_check`, none for a
    grading's own.
    """
    row = Grading(
        id=new_id(),
        task_id=task,
        workspace_id=workspace,
        submitted_by=submitted_by,
        submission_id=submission,
        submission_number=number,
        submission_version=version,
        submitted_at=submitted_at,
        publication_id=publication,
        attempt=attempt,
        idempotency_key=key,
        status=GradingStatus.QUEUED,
        queued_at=ctx.now,
        automatic=automatic,
        regrade_id=regrade,
        pipeline=pipeline,
        released_split=released_split,
        scored_id=scored,
        scored_check=scored_check,
    )
    ctx.db.add(row)
    if over_limit is not None:
        row.submission_limit = over_limit
        finish(ctx, row, GradingStatus.OVER_LIMIT)
        return row
    changed(ctx, row)
    grading = row.id

    async def start_it(later: Context) -> None:
        await start(later, grading)

    ctx.after_commit(start_it)
    return row


async def start(ctx: Context, grading: uuid.UUID) -> None:
    """Start the run of a grading that is still `queued`, as its org's
    account, and record it: the grading is then `dispatched`, waiting for a
    machine, with its run's id and number. A start that fails ends the
    grading in `system_error`, saying why in the platform's words; what the
    CI said goes to the log. A grading with nothing left to run is not
    started: it is concluded at once.

    The call to the CI holds neither a connection nor a lock: what the
    start needs is read and that much committed, the run is started, and
    only then is the row taken and the run recorded. A grading that moved
    on meanwhile keeps as it is, and its run is never read. The work
    after a commit owns its unit of work, which is what lets it commit
    partway.
    """
    row = await find(ctx, grading)
    if row is None or row.status != GradingStatus.QUEUED:
        return
    if await _superseded(ctx, row):
        log.info("gradings.start_superseded", grading=str(grading))
        return
    if await scored_cancelled(ctx, row):
        held = await find(ctx, grading, lock=True)
        if held is not None and held.status == GradingStatus.QUEUED:
            finish(ctx, held, GradingStatus.CANCELLED)
        return
    try:
        account = await org_accounts.identity(ctx, org_of(row))
    except (NotFound, CannotDecrypt) as exc:
        await _not_started(ctx, grading, exc, ACCOUNT_NOT_READY)
        return
    await _start_run(ctx, grading, row, account)


async def _superseded(ctx: Context, row: Grading) -> bool:
    """Whether a later attempt on the row's line exists."""
    later = await ctx.db.scalar(
        select(Grading.id).where(_on_line(row), Grading.attempt > row.attempt).limit(1)
    )
    return later is not None


async def newest_on_line(ctx: Context, row: Grading) -> Grading:
    newest = await ctx.db.scalar(
        select(Grading).where(_on_line(row)).order_by(Grading.attempt.desc()).limit(1)
    )
    return newest if newest is not None else row


def _on_line(row: Grading) -> ColumnElement[bool]:
    """The rows on `row`'s line: its submission's of its pipeline, a save
    row's publication's, or a score row's row's and check's."""
    if row.pipeline == SAVE:
        return and_(Grading.pipeline == SAVE, Grading.publication_id == row.publication_id)
    if row.pipeline == SCORE:
        return and_(
            Grading.pipeline == SCORE,
            Grading.scored_id == row.scored_id,
            Grading.scored_check.is_not_distinct_from(row.scored_check),
        )
    return and_(Grading.pipeline == row.pipeline, Grading.submission_id == row.submission_id)


async def _start_run(ctx: Context, grading: uuid.UUID, row: Grading, account: AsOrgAccount) -> None:
    """`start` once the org's account is read: the steps the run would do
    read from the publication's plan, then the run started on the smallest
    machine that holds them, unless one of them runs an image the platform
    has withdrawn.
    """
    try:
        plan, _ = await run_read.plan_of(ctx, row)
        skipped = await run_read.skipped_of(ctx, row, plan)
    except Misconfigured as exc:
        await _not_started(ctx, grading, exc, NO_RUN)
        return
    except PortError as exc:
        await _not_started(ctx, grading, exc, NO_ANSWER)
        return
    left = [
        held
        for held in plan.pipeline(kind_of(row))
        if held.runs is None or not set(held.runs) <= skipped
    ]
    if not left:
        await _nothing_to_run(ctx, grading)
        return
    for held in left:
        image = plan.steps[held.step].image
        if ctx.settings.withdraws(image):
            await _not_started(ctx, grading, None, WITHDRAWN.format(image=image))
            return
    slot = slot_of(left, ctx.settings.slot_sizes)
    if slot is None:
        await _not_started(ctx, grading, None, NO_SLOT)
        return
    results = None
    if row.pipeline == SCORE:
        try:
            results = await run_read.results_link(ctx, row)
        except PortError as exc:
            await _not_started(ctx, grading, exc, NO_ANSWER)
            return
    dispatch = Dispatch(
        grading=row.id,
        org=org_of(row),
        publication=PublicationId(row.publication_id),
        workflow=WORKFLOW_FILES[row.pipeline],
        submission=SubmissionId(row.submission_id) if row.submission_id else None,
        submission_version=VersionId(row.submission_version) if row.submission_id else None,
        results=results,
    )
    by_step = held_steps(plan, kind_of(row))
    given = RunInput(
        runs=[run.id for run in plan.runs],
        early=[run.id for run in plan.runs if run.early],
        exec_slot=slot.name,
        minutes={step_path(step): minutes_of(each) for step, each in by_step.items()},
        memory={step_path(step): memory_of(each) for step, each in by_step.items()},
    )
    await ctx.db.commit()
    try:
        run = await ctx.forge.grading.start(account, dispatch, given)
    except PortError as exc:
        await _not_started(ctx, grading, exc, _start_failure(exc))
        return
    held_row = await find(ctx, grading, lock=True)
    if (
        held_row is None
        or held_row.status != GradingStatus.QUEUED
        or await _superseded(ctx, held_row)
    ):
        log.info("gradings.start_overtaken", grading=str(grading), run=run.id)
        return
    held_row.status = GradingStatus.DISPATCHED
    held_row.run_id = run.id
    held_row.run_number = run.number
    held_row.dispatched_at = ctx.now
    changed(ctx, held_row)
    log.info("gradings.dispatched", grading=str(held_row.id), run=run.id, pipeline=row.pipeline)


async def _nothing_to_run(ctx: Context, grading: uuid.UUID) -> None:
    """Conclude at once a grading whose every run is left out, its part not
    given."""
    held = await find(ctx, grading, lock=True)
    if held is not None and held.status == GradingStatus.QUEUED:
        await run_read.conclude(ctx, held, {})
        await pipelines.concluded(ctx, held)
        log.info("gradings.nothing_to_run", grading=str(grading))


async def _not_started(
    ctx: Context, grading: uuid.UUID, exc: Exception | None, reason: str
) -> None:
    """End the grading in `system_error` with `reason`, unless it moved on
    meanwhile. Its retry by itself is left to the sweep, `START_RETRY_WAIT`
    after.
    """
    log.warning(
        "gradings.start_failed",
        grading=str(grading),
        error=type(exc).__name__ if exc else None,
        detail=str(exc) if exc else reason,
    )
    row = await find(ctx, grading, lock=True)
    if row is not None and row.status == GradingStatus.QUEUED:
        finish(ctx, row, GradingStatus.SYSTEM_ERROR, error=reason)
        await scored_ended(ctx, row)


def _start_failure(exc: PortError) -> str:
    match exc:
        case Forbidden():
            return REFUSED
        case Rejected():
            return NO_RUN
        case NotFound():
            return PUBLICATION_GONE
    return NO_ANSWER


def queue_submission(
    ctx: Context,
    *,
    task: TaskId,
    workspace: WorkspaceId,
    submission: Submitted,
    publication: Publication,
    key: str | None,
    at: datetime,
    submitted_by: int | None,
    released_split: bool,
) -> Grading:
    """The submission's queued grading, attempt 1, against `publication`,
    made by the member `submitted_by`, none when that is not known, taking
    the released split when the task's results are released now
    (`released_split`).
    """
    return new_row(
        ctx,
        task=task,
        workspace=workspace,
        submission=submission.id,
        number=submission.number,
        version=submission.version,
        submitted_at=at,
        publication=publication.id,
        attempt=1,
        key=key,
        submitted_by=submitted_by,
        released_split=released_split,
    )

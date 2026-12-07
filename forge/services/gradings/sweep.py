"""The sweep: the one place a grading's run is read and the grading ended.

Every `SWEEP_EVERY`, `sweep` asks the CI where each dispatched or running
row's run is, holding no lock or connection meanwhile. A row whose run a
machine began becomes `running`, from the run's start. Once the run has
ended (`RunState.ended`), the sweep reads it (`run_read.read`), still with
no lock; then, in a short unit of work per row, it takes the row unless
someone else holds it (`FOR UPDATE SKIP LOCKED`) and records what it read
if the row has not moved meanwhile, so two passes never settle one row
twice and one row that fails undoes no other's. A row ends in
`system_error` when it was `queued` past `START_WAIT`, when its run ended
never begun (`NEVER_BEGAN`), when the CI no longer has it (`GONE`), or
when the CI or the store refuses it.
The CI times each job; the sweep times none. While the CI or the store
does not answer, a row waits (Open question 35).

Then each latest attempt that ended in `system_error` within
`RETRY_CATCH_UP` and was not itself the platform's retry is noticed
(`notice`), so its retry by itself starts; and each save row that waits
for its checks' score rows is finished once they have ended
(`run_read.scored`). Last, the token of every grading that has ended is
deleted, so one whose grading ended while forge was down goes too.
"""

import asyncio
import uuid
from collections.abc import Sequence
from datetime import timedelta

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.orm import aliased

from forge.db.tables import Grading
from forge.db.tables.gradings import GRADING, SAVE, SCORE
from forge.domain.errors import Forbidden, NotFound, PortError, Unavailable
from forge.domain.grading import (
    GONE,
    NEVER_BEGAN,
    NEVER_STARTED,
    START_WAIT,
    GradingStatus,
    RunState,
)
from forge.domain.ids import RunId, TaskId
from forge.log import get_logger
from forge.runtime.actions import action
from forge.runtime.context import ActionSetup, Context
from forge.runtime.held import setup_or_held
from forge.services import run_read
from forge.services.gradings.lookups import changed, find, finish, scored_ended
from forge.services.gradings.records import (
    REFUSED,
    RETRY_CATCH_UP,
    UNREAD_RUN,
)
from forge.services.gradings.watchdog import notice

log = get_logger(__name__)

SWEEP_EVERY = timedelta(minutes=1)
ASKED_STATUSES = (GradingStatus.DISPATCHED, GradingStatus.RUNNING)
LIVE_STATUSES = (GradingStatus.QUEUED, *ASKED_STATUSES)
"""The statuses of a grading whose token is kept."""
ASKED = and_(Grading.status.in_(ASKED_STATUSES), Grading.result.is_(None))
"""The rows whose runs the CI is asked about: not a save row whose run was
read and that waits for its checks' scores."""
SCORING = and_(
    Grading.pipeline == SAVE,
    Grading.status == GradingStatus.RUNNING,
    Grading.result.is_not(None),
)
"""The save rows that wait for their checks' scores."""


async def sweep(setup: ActionSetup | None = None) -> None:
    """One pass of the sweep. Each part is a unit of work of its own, so a
    row that fails undoes only its own settle."""
    setup = setup_or_held(setup)
    await _settle_queued(setup)
    for grading in await _asked(setup):
        try:
            await _sweep_row(setup, grading)
        except Exception:
            log.exception("gradings.sweep_row_failed", grading=str(grading))
    await _retry_failed(setup)
    for grading in await _scoring(setup):
        try:
            await _finish_scored(setup, grading)
        except Exception:
            log.exception("gradings.sweep_row_failed", grading=str(grading))
    await _drop_tokens(setup)


async def sweeping() -> None:
    """Sweep every `SWEEP_EVERY` until cancelled. A pass that fails is
    logged, and the next one runs all the same."""
    while True:
        try:
            await sweep()
        except Exception:
            log.exception("gradings.sweep_failed")
        await asyncio.sleep(SWEEP_EVERY.total_seconds())


@action
async def _settle_queued(ctx: Context) -> None:
    for row in await _held(
        ctx, Grading.status == GradingStatus.QUEUED, Grading.queued_at <= ctx.now - START_WAIT
    ):
        await _settle(ctx, row, NEVER_STARTED)


@action
async def _asked(ctx: Context) -> list[uuid.UUID]:
    return list(await ctx.db.scalars(select(Grading.id).where(ASKED).order_by(Grading.queued_at)))


@action
async def _scoring(ctx: Context) -> list[uuid.UUID]:
    return list(await ctx.db.scalars(select(Grading.id).where(SCORING)))


@action
async def _finish_scored(ctx: Context, grading: uuid.UUID) -> None:
    held = await _held(ctx, Grading.id == grading, SCORING)
    if held:
        await run_read.scored(ctx, held[0])


@action
async def _retry_failed(ctx: Context) -> None:
    if ctx.settings.retry_failed:
        await notice(ctx, await _failed(ctx))


@action
async def _drop_tokens(ctx: Context) -> None:
    """Delete the token of each grading that is no longer queued,
    dispatched or running, with no connection held while the CI is asked."""
    try:
        holders = await ctx.forge.grading.token_holders()
    except PortError as exc:
        log.warning("gradings.tokens_unread", error=type(exc).__name__)
        return
    live = set(
        await ctx.db.scalars(
            select(Grading.id).where(Grading.id.in_(holders), Grading.status.in_(LIVE_STATUSES))
        )
    )
    await ctx.let_go()
    for grading in holders:
        if grading in live:
            continue
        try:
            await ctx.forge.grading.drop_token(grading)
        except PortError as exc:
            log.warning("gradings.token_kept", grading=str(grading), error=type(exc).__name__)
            return
        log.info("gradings.token_dropped", grading=str(grading))


@action
async def _sweep_row(ctx: Context, grading: uuid.UUID) -> None:
    """One dispatched or running row: its run asked about, and read once it
    has ended, with no lock or connection held; then the row, unless
    someone else holds it or it moved meanwhile, settled and committed."""
    row = await find(ctx, grading)
    if (
        row is None
        or row.run_id is None
        or row.status not in ASKED_STATUSES
        or row.result is not None
    ):
        return
    seen = row.status
    try:
        state, found = await _ask(ctx, row, RunId(row.run_id))
    except Unavailable as exc:
        log.warning("gradings.sweep_unanswered", grading=str(grading), error=type(exc).__name__)
        return
    except PortError as exc:
        log.warning("gradings.sweep_refused", grading=str(grading), error=type(exc).__name__)
        state, found = None, _refusal(exc)
    if found is None and (
        state is None or state.started is None or seen != GradingStatus.DISPATCHED
    ):
        return
    held = await _held(ctx, Grading.id == grading, ASKED)
    if not held or held[0].status != seen:
        return
    row = held[0]
    if state is not None and state.started is not None and row.status == GradingStatus.DISPATCHED:
        row.status = GradingStatus.RUNNING
        row.started_at = state.started
        changed(ctx, row)
    if isinstance(found, str):
        await _settle(ctx, row, found)
    elif found is not None:
        await run_read.record(ctx, row, found)


async def _ask(
    ctx: Context, row: Grading, run: RunId
) -> tuple[RunState | None, run_read.Read | str | None]:
    """Where the row's run is, and once it has ended what it gave, or why
    the row ends: its run gone or never begun. Holds no lock or connection
    while the CI is asked."""
    await ctx.let_go()
    try:
        state = await ctx.forge.grading.run_state(TaskId(row.task_id), run)
    except NotFound:
        return None, GONE
    if not state.ended(ctx.now):
        return state, None
    if state.started is None:
        return state, NEVER_BEGAN
    return state, await run_read.read(ctx, row)


def _refusal(exc: PortError) -> str:
    """Why a row ends whose run the CI refused to give."""
    match exc:
        case Forbidden():
            return REFUSED
        case NotFound():
            return GONE
    return UNREAD_RUN


async def _held(ctx: Context, *where: ColumnElement[bool]) -> Sequence[Grading]:
    """The rows `where` picks that no one else holds, held and read afresh."""
    query = (
        select(Grading)
        .where(*where)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return (await ctx.db.scalars(query)).all()


async def _settle(ctx: Context, row: Grading, reason: str) -> None:
    finish(ctx, row, GradingStatus.SYSTEM_ERROR, error=reason)
    await scored_ended(ctx, row)
    log.warning("gradings.settled", grading=str(row.id), reason=reason)


async def _failed(ctx: Context) -> Sequence[Grading]:
    """Each latest attempt that ended in `system_error` within
    `RETRY_CATCH_UP`, was not the platform's own retry, and is not a score
    row whose scored row was cancelled: those whose retry by itself is
    still to come."""
    later = aliased(Grading)
    scored = aliased(Grading)
    newer = exists().where(
        later.pipeline == Grading.pipeline,
        later.attempt > Grading.attempt,
        or_(
            and_(Grading.pipeline == SAVE, later.publication_id == Grading.publication_id),
            and_(
                Grading.pipeline == SCORE,
                later.scored_id == Grading.scored_id,
                later.scored_check.is_not_distinct_from(Grading.scored_check),
            ),
            and_(Grading.pipeline == GRADING, later.submission_id == Grading.submission_id),
        ),
    )
    cancelled = exists().where(
        scored.id == Grading.scored_id, scored.status == GradingStatus.CANCELLED
    )
    return (
        (
            await ctx.db.execute(
                select(Grading).where(
                    Grading.status == GradingStatus.SYSTEM_ERROR,
                    Grading.finished_at >= ctx.now - RETRY_CATCH_UP,
                    Grading.automatic.is_(False),
                    ~newer,
                    ~cancelled,
                )
            )
        )
        .scalars()
        .all()
    )

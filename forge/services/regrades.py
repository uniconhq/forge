"""What a regrade of many changed, for the organisers (TASK-FORMAT.md section
3.5, #448).

A rejudge and the regrade a save that changes how a task grades starts are
each kept as one `Regrade` (`gradings.regrade`), and every attempt one
makes, and each retry of those, points at it. A regrade is read per
submission by its latest attempt of it, set beside the result that counted
for the submission when the regrade began: the latest earlier attempt that
finished with one; and `forge.domain.regrades.change_of` says where it
stands. A submission it only scored again (`gradings.regrade`'s `scores`)
is read by the grading it scored, its latest score row of the regrade
saying where it stands, set beside that grading's own scores from before.

- `latest` gives, for each task of the contest the organiser observes, its
  latest regrade with its counts by change, how many it graded, and whether
  it is still running, until a newer regrade of the task replaces it or an
  organiser dismisses it: a summary that went on a timer would hide a
  broken checker from an organiser who was away;
- `dismiss` takes a task's regrade off the contest's page, for a manager of
  the task;
- `gradings_of` gives a regrade's gradings, one per submission, its latest
  attempt of the regrade, as the feed gives gradings, each with what the
  regrade did to it (`GradingRecord.change`), narrowed to one change and
  to a member's or an entrant's submissions when asked;
- `run_summary` gives a regrade by what it changed: each
  submission whose values or verdicts it changed, old to new, worked out
  on read as every value is, the earlier attempt under the publication
  it counted under then, a bounded few and the rest counted; how many
  are still running, and how many it cannot compare; and, for a
  manager or admin of the contest alone, each leaderboard that reads the task
  before and after (`LeaderboardDiff`, from phase 5.5).
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy import and_, or_, select

from forge.db.tables import Grading, Regrade
from forge.db.tables.gradings import FRONT, GRADING, SCORE
from forge.domain.definitions import ContestDefinition
from forge.domain.errors import NotFound, PortError
from forge.domain.grading import UNFINISHED, GradingStatus
from forge.domain.ids import ContestId, PublicationId, TaskId, WorkspaceId
from forge.domain.leaderboard_task_check import leaderboards_of
from forge.domain.leaderboards import Counted
from forge.domain.names import WorkspaceOwner
from forge.domain.regrades import (
    GRADED,
    ChangeKind,
    Compared,
    LeaderboardDiff,
    RegradeCause,
    ValueChange,
    VerdictChange,
    change_of,
    counted,
    counted_under,
    leaderboard_diff,
    run_changes,
)
from forge.domain.roles import Role, contest_id_of, contest_scope, holds, task_scope
from forge.log import get_logger
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import (
    entrant_view,
    entrants,
    entries,
    gradings,
    leaderboards,
    names,
    scores,
    task_files,
    timelines,
)
from forge.services.access import Organiser, require
from forge.services.gradings import FeedEntry, GradingRecord

log = get_logger(__name__)

NO_SUCH_REGRADE = "There is no such regrade."
UNREAD_TASK = "The task or its contest no longer reads, so its regrade cannot be summed up."


@dataclass(frozen=True, slots=True)
class Summary:
    """A task's latest regrade of many as the contest's page shows it: its
    id, its task by id, name and letter, the name none for a task the
    platform has no name for and the letter none once the contest no longer
    lists it, what started it, the publication it grades against, when and
    by whom, the organiser's username none when the forge does not say;
    how many submissions it took, how many of them it graded, finishing with
    a result, whether any is still running, how many each change counts,
    and whether the reader manages its task, who may dismiss it.
    """

    id: uuid.UUID
    task: TaskId
    task_name: str | None
    label: str | None
    cause: RegradeCause
    publication: PublicationId
    started_at: datetime
    started_by: int | None
    started_by_name: str | None
    total: int
    graded: int
    running: bool
    counts: Mapping[ChangeKind, int]
    may_manage: bool


@dataclass(frozen=True, slots=True)
class SubmissionChange:
    """One submission a task's regrade changed: its latest attempt of
    the regrade, the submission by id and number, its workspace, and each
    value and verdict the regrade changed."""

    grading: uuid.UUID
    submission: str
    number: int
    workspace: WorkspaceId
    values: tuple[ValueChange, ...]
    verdicts: tuple[VerdictChange, ...]
    more_verdicts: int = 0


@dataclass(frozen=True, slots=True)
class RunSummary:
    """A task's regrade by what it changed: its id, task, cause and the
    publication it grades against; how many submissions it took, how many
    are still running, how many ended with no result, and how many it
    cannot compare since the publication their result counted under no
    longer reads; the first `CHANGED_SHOWN` submissions it changed, and
    how many more it did; and each leaderboard that reads the task before and
    after, none for an organiser who does not manage the contest."""

    id: uuid.UUID
    task: TaskId
    cause: RegradeCause
    publication: PublicationId
    total: int
    running: int
    failed: int
    unread: int
    changed: tuple[SubmissionChange, ...]
    more_changed: int
    leaderboards: tuple[LeaderboardDiff, ...] | None


CHANGED_SHOWN = 100
"""The most submissions a task's regrade summary lists; the rest it
changed are counted."""


@dataclass(frozen=True, slots=True)
class _Taken:
    """One submission a regrade took: its own latest row of it, an attempt
    or a score row of the grading it scored again; the grading read after
    it, that attempt or that grading; and the attempt that counted when the
    regrade began, the latest earlier one that finished with a result, or
    the grading it scored again."""

    own: Grading
    row: Grading
    earlier: Grading | None


@dataclass(frozen=True, slots=True)
class _Read:
    """One submission of a regrade: its latest attempt of it, and what the
    regrade did to it.
    """

    row: Grading
    compared: Compared


@action
async def latest(ctx: Context, organiser: Organiser, contest: ContestId) -> tuple[Summary, ...]:
    """The latest regrade of each of the contest's tasks the organiser
    observes, newest first, but one an organiser dismissed. `Forbidden` for
    someone holding no role in the contest.
    """
    observed = gradings.observed_tasks(organiser, contest)
    query = select(Regrade).where(
        Regrade.task_id.startswith(f"{contest}/", autoescape=True)
        if observed is None
        else Regrade.task_id.in_(sorted(observed))
    )
    newest: dict[str, Regrade] = {}
    for row in await ctx.db.scalars(query.order_by(Regrade.started_at.desc(), Regrade.id.desc())):
        newest.setdefault(row.task_id, row)
    shown = [row for row in newest.values() if row.dismissed_at is None]
    if not shown:
        return ()
    tasks = await names.names_of(ctx, {row.task_id for row in shown})
    settings = await _settings(ctx, contest)
    found: list[Summary] = []
    for row in sorted(shown, key=lambda each: (each.started_at, each.id), reverse=True):
        read = await _read(ctx, row)
        changes = [each.compared.change for each in read]
        name = tasks.get(row.task_id)
        found.append(
            Summary(
                id=row.id,
                task=TaskId(row.task_id),
                task_name=name,
                label=settings.label_of(name) if settings is not None and name else None,
                cause=RegradeCause(row.cause),
                publication=PublicationId(row.publication_id),
                started_at=row.started_at,
                started_by=row.started_by,
                started_by_name=(
                    await entrants.username_of(ctx, row.started_by) or None
                    if row.started_by is not None
                    else None
                ),
                total=len(read),
                graded=sum(1 for change in changes if change in GRADED),
                running=ChangeKind.RUNNING in changes,
                counts=counted(changes),
                may_manage=holds(organiser.grants, task_scope(TaskId(row.task_id)), Role.MANAGER),
            )
        )
    return tuple(found)


@action
async def dismiss(ctx: Context, organiser: Organiser, task: TaskId, regrade: uuid.UUID) -> None:
    """Take the task's regrade off the contest's page, for everyone, for a
    manager of the task; one already dismissed stays as it was. `NotFound`
    for a regrade of another task, or none.
    """
    require(organiser, task_scope(task), Role.MANAGER)
    row = await ctx.db.get(Regrade, regrade, with_for_update=True)
    if row is None or row.task_id != task:
        raise NotFound(NO_SUCH_REGRADE)
    if row.dismissed_at is None:
        row.dismissed_at = ctx.now
        row.dismissed_by = organiser.user.id
        await ctx.db.flush()
        log.info("regrades.dismissed", regrade=str(regrade), user_id=organiser.user.id)


@action
async def gradings_of(
    ctx: Context,
    organiser: Organiser,
    contest: ContestId,
    regrade: uuid.UUID,
    *,
    change: ChangeKind | None = None,
    user: str | None = None,
    entrant: uuid.UUID | None = None,
    limit: int = 100,
) -> tuple[FeedEntry, ...]:
    """The regrade's gradings, one per submission, its latest attempt of the
    regrade, newest first by when each was queued, at most `limit` and never
    more than 500, each with what the regrade did to it; narrowed to one
    `change`, and to the submissions the member `user` made or the entrant
    `entrant`'s, as the feed narrows. A regrade of a task the organiser
    does not observe, of another contest, or none gives none. `Forbidden`
    for someone holding no role in the contest.
    """
    observed = gradings.observed_tasks(organiser, contest)
    row = await ctx.db.get(Regrade, regrade)
    if (
        row is None
        or contest_id_of(task_scope(TaskId(row.task_id))) != contest
        or (observed is not None and row.task_id not in observed)
    ):
        return ()
    whose = await gradings.narrowed(ctx, contest, user=user, entrant=entrant)
    if whose is None:
        return ()
    found = await _read(ctx, row)
    kept: set[uuid.UUID] | None = None
    if whose:
        ids = sorted(each.row.id for each in found)
        kept = set(await ctx.db.scalars(select(Grading.id).where(Grading.id.in_(ids), *whose)))
    read = [
        each
        for each in found
        if (kept is None or each.row.id in kept)
        and (change is None or each.compared.change is change)
    ]
    read.sort(key=lambda each: (each.row.queued_at, each.row.id), reverse=True)
    read = read[: max(1, min(limit, gradings.LIST_LIMIT))]
    rows = [each.row for each in read]
    last = await gradings.latest_of(ctx, rows)
    goods = await gradings.last_goods(ctx, rows)
    limits = await gradings.retry_limits(ctx, [found for found in rows if found.id in last])
    records: list[GradingRecord] = [
        replace(
            gradings.record(
                ctx,
                each.row,
                latest=each.row.id in last,
                last_good=goods.get(each.row.id),
                retry_limit=limits.get(each.row.id),
            ),
            change=each.compared,
        )
        for each in read
    ]
    return await gradings.entries(ctx, organiser, contest, records)


@action
async def run_summary(
    ctx: Context, organiser: Organiser, task: TaskId, regrade: uuid.UUID
) -> RunSummary:
    """What a task's regrade changed (SIMPLER-CORE.md 11.8), for a
    manager of the task: each submission whose values or verdicts its
    latest attempt changed against the attempt that counted when the
    regrade began, the latest earlier one that finished with a result,
    worked out under the publication the task's latest then
    (`counted_under`), and the new one under the regrade's, each with the
    score rows its side reads (`leaderboards.regrade_picks`), so one only
    scored again shows its old and new numbers; a submission
    still running, or whose attempt ended with no result, is counted, not
    compared, and so is one whose earlier result counted under a
    publication that no longer reads, never listed as changing everything.
    Submissions come in the order they were made, at most `CHANGED_SHOWN`
    of those changed. Both are worked out on read, every value as
    organisers read it, the extensions and marks as they stand now on both
    sides, so nothing is stored (stage 5 section 6 items 1 and 67). The
    marks of every submission are read in one go. The leaderboards that
    read the task are a contest manager's or admin's alone, since a
    leaderboard diff shows every cell. `Forbidden` below a manager of the task,
    `NotFound` for a regrade of another task, or none, and for a task whose
    publication does not read.
    """
    require(organiser, task_scope(task), Role.MANAGER)
    row = await ctx.db.get(Regrade, regrade)
    if row is None or row.task_id != task:
        raise NotFound(NO_SUCH_REGRADE)
    contest = contest_id_of(task_scope(task))
    settings = await _settings(ctx, contest)
    current = await entrant_view.task(ctx, task, settings) if settings is not None else None
    if settings is None or current is None:
        raise NotFound(UNREAD_TASK)
    cause, against = RegradeCause(row.cause), PublicationId(row.publication_id)
    then = await _as_of(ctx, current, counted_under(cause, against, current.publications))
    now = await _as_of(ctx, current, against) or current
    taken = await _taken(ctx, row.id)
    owners = {
        each.row.workspace_id: ctx.forge.workspaces.owner_of(WorkspaceId(each.row.workspace_id))
        for each in taken.values()
    }
    extensions = await timelines.of_owners(ctx, contest, set(owners.values()))
    marks = await entries.entered_for(ctx, task, taken)
    read_scores = await scores.score_rows(
        ctx,
        [
            *(each.row for each in taken.values()),
            *(each.earlier for each in taken.values() if each.earlier is not None),
        ],
    )
    before_pick, after_pick = leaderboards.regrade_picks(row.id, row.started_at)
    running = failed = unread = more = 0
    regrading: dict[WorkspaceOwner, list[Counted]] = {}
    changed: list[SubmissionChange] = []
    for submission, each in sorted(
        taken.items(), key=lambda item: (item[1].row.submitted_at, item[0])
    ):
        latest_row, earlier = each.row, each.earlier
        if GradingStatus(each.own.status) in UNFINISHED:
            running += 1
            regrading.setdefault(owners[latest_row.workspace_id], []).append(
                Counted(current.name, latest_row.submission_number)
            )
            continue
        if not gradings.has_result(each.own):
            failed += 1
            continue
        if earlier is not None and then is None:
            # Its result counted under a publication that no longer reads,
            # so there is nothing to compare it with.
            unread += 1
            continue
        extension = extensions[owners[latest_row.workspace_id]]
        held = marks[submission]
        after = await scores.run_scored(
            ctx,
            now,
            settings,
            extension,
            latest_row,
            after_pick(read_scores.get(latest_row.id, [])),
            held,
        )
        before = None
        if earlier is not None and then is not None:
            stood = await scores.run_scored(
                ctx,
                then,
                settings,
                extension,
                earlier,
                before_pick(read_scores.get(earlier.id, [])),
                held,
            )
            before = stood.whole
        found = run_changes(before, after.whole)
        if not found:
            continue
        if len(changed) >= CHANGED_SHOWN:
            more += 1
            continue
        changed.append(
            SubmissionChange(
                grading=latest_row.id,
                submission=submission,
                number=latest_row.submission_number,
                workspace=WorkspaceId(latest_row.workspace_id),
                values=found.values,
                verdicts=found.verdicts,
                more_verdicts=found.more_verdicts,
            )
        )
    diffs = (
        await _leaderboard_diffs(
            ctx,
            contest,
            settings,
            row,
            then,
            now,
            {owner: tuple(each) for owner, each in regrading.items()},
        )
        if holds(organiser.grants, contest_scope(contest), Role.MANAGER)
        else None
    )
    return RunSummary(
        id=row.id,
        task=task,
        cause=cause,
        publication=against,
        total=len(taken),
        running=running,
        failed=failed,
        unread=unread,
        changed=tuple(changed),
        more_changed=more,
        leaderboards=diffs,
    )


async def _as_of(
    ctx: Context, current: entrant_view.PublishedTask, publication: PublicationId
) -> entrant_view.PublishedTask | None:
    """The task as `publication` froze it, its settings and runs read at
    that version, or none when it is gone or its settings no longer read."""
    found = next((each for each in current.publications if each.id == publication), None)
    if found is None:
        return None
    if found.id == current.publication.id:
        return current
    definition = await task_files.definition_at(ctx, current.id, found.version)
    if definition is None:
        return None
    return replace(current, publication=found, definition=definition)


async def _leaderboard_diffs(
    ctx: Context,
    contest: ContestId,
    settings: ContestDefinition,
    regrade: Regrade,
    then: entrant_view.PublishedTask | None,
    now: entrant_view.PublishedTask,
    regrading: Mapping[WorkspaceOwner, tuple[Counted, ...]],
) -> tuple[LeaderboardDiff, ...]:
    """Each leaderboard that reads the regrade's task, directly or through
    another leaderboard's column, worked out for staff before the regrade and
    after (`leaderboards.regrade_sides`), in the file's order: `then` the task as
    it scored before, `now` as the regrade grades it, and `regrading` each
    row's submissions the regrade is still grading. When `then` no longer
    reads, each leaderboard is given `unread`, with no rows, as the summary
    counts its submissions (stage 5 section 6, item 71)."""
    checked = leaderboards_of(settings)
    keys = [key for key in checked.reading(now.name) if key in checked.readable]
    if not keys:
        return ()
    if then is None:
        return tuple(
            LeaderboardDiff(key, leaderboard.title_or(key), (), leaderboard.sort, (), unread=True)
            for key, leaderboard in settings.leaderboards.items()
            if key in keys
        )
    before_side, after_side = leaderboards.regrade_sides(
        regrade.id, regrade.started_at, now.id, then, now
    )
    before = await leaderboards.worked_out(ctx, contest, settings, keys, before_side)
    after = await leaderboards.worked_out(ctx, contest, settings, keys, after_side)
    return tuple(
        leaderboard_diff(was, now_, regrading) for was, now_ in zip(before, after, strict=True)
    )


async def _settings(ctx: Context, contest: ContestId) -> ContestDefinition | None:
    """The contest's settings, or none when they do not read or the forge
    does not answer.
    """
    try:
        return await entrant_view.contest(ctx, contest)
    except PortError:
        return None


async def _read(ctx: Context, regrade: Regrade) -> list[_Read]:
    """Each submission the regrade took, by the grading read after it, and
    what the regrade did to it."""
    found: list[_Read] = []
    for each in (await _taken(ctx, regrade.id)).values():
        status = GradingStatus(each.own.status)
        before = each.earlier.attempt if each.earlier is not None else None
        if status in UNFINISHED:
            compared = Compared(ChangeKind.RUNNING, before, None)
        elif status is GradingStatus.OVER_LIMIT:
            compared = Compared(ChangeKind.OVER_LIMIT, before, None)
        elif not gradings.has_result(each.own):
            compared = Compared(ChangeKind.FAILED, before, None)
        else:
            compared = Compared(change_of(before), before, each.row.attempt)
        found.append(_Read(each.row, compared))
    return found


async def _taken(ctx: Context, regrade: uuid.UUID) -> dict[str, _Taken]:
    """Each submission the regrade took, by id: one it graded again by its
    latest attempt of it, and one it only scored again by its latest score
    row of the grading it scored."""
    mine = list(
        await ctx.db.scalars(
            select(Grading).where(
                Grading.regrade_id == regrade,
                or_(FRONT, and_(Grading.pipeline == SCORE, Grading.scored_check.is_(None))),
            )
        )
    )
    ours: dict[str, list[Grading]] = {}
    for row in mine:
        if row.pipeline == GRADING:
            ours.setdefault(row.submission_id, []).append(row)
    graded = {row.id for rows in ours.values() for row in rows}
    # A score row of an attempt the regrade made is that attempt's.
    rescored: dict[uuid.UUID, list[Grading]] = {}
    for row in mine:
        if row.pipeline == SCORE and row.scored_id not in graded:
            assert row.scored_id is not None
            rescored.setdefault(row.scored_id, []).append(row)
    taken: dict[str, _Taken] = {}
    if ours:
        attempts: dict[str, list[Grading]] = {}
        for row in await ctx.db.scalars(
            select(Grading).where(Grading.submission_id.in_(sorted(ours)), FRONT)
        ):
            attempts.setdefault(row.submission_id, []).append(row)
        for submission, rows in ours.items():
            first = min(row.attempt for row in rows)
            newest = max(rows, key=lambda row: row.attempt)
            earlier = gradings.latest_with_result(
                each for each in attempts[submission] if each.attempt < first
            )
            taken[submission] = _Taken(newest, newest, earlier)
    if rescored:
        for row in await ctx.db.scalars(select(Grading).where(Grading.id.in_(sorted(rescored)))):
            own = max(rescored[row.id], key=lambda each: each.attempt)
            taken[row.submission_id] = _Taken(own, row, row)
    return taken

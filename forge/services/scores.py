"""Which attempt of a submission counts, the one rule for its row, the
leaderboards and `submissions.max` (`counted`); and a task's values, worked
out on every read from its row and its score rows (`run_scored`).

One rule says which of a submission's attempts counts, on a leaderboard, to its
row and against `submissions.max`: the latest that finished with a result,
until a newer attempt finishes with one, so a regrade under way, a system
error and a staff cancel never take a result away (`counted`). A submission
none of whose attempts finished with a result is still grading while its
latest attempt is queued, running or a system error, and nothing once that
attempt is cancelled or ended over the limit (`forge.domain.grading.room`):
it then counts on no leaderboard.
"""

import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from typing import Any

from sqlalchemy import select

from forge.db.tables import Grading
from forge.db.tables.gradings import SCORE
from forge.domain.definitions import ContestDefinition, Scoring
from forge.domain.grading import GradingStatus
from forge.domain.publication_record import Publication
from forge.domain.release import Extension, due_of
from forge.domain.run_plan import RunPlan
from forge.domain.run_results import (
    Worked,
    facts_of,
    run_grading,
    worked_out,
)
from forge.domain.sample import SECONDS, sample_marks, sample_result
from forge.domain.step_data import unreported
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import entrant_view, entries, gradings
from forge.services.entrant_view import PublishedTask, RunsHeld

log = get_logger(__name__)

FINISHED_WITH_RESULT = (GradingStatus.DONE, GradingStatus.SYSTEM_ERROR)
"""Where a task's row stands when its result is read: done, or failed
with the runs it gave, its faulted ones waiting for staff."""


class State(StrEnum):
    """Where one submission stands by the attempt of it that counts: still
    `grading` to its row, pending (a delayed one, in `system_error`, among
    them); `void`, no attempt, cancelled or ended over the limit; or a
    `candidate`, an attempt that finished with a result.
    """

    GRADING = "grading"
    VOID = "void"
    CANDIDATE = "candidate"


@dataclass(frozen=True, slots=True)
class Usable:
    """The attempt of a submission a leaderboard reads, with where it stands."""

    state: State
    row: Grading | None


def counted(rows: Sequence[Grading]) -> Grading:
    """The attempt of one submission that counts, the one its row reads: the
    latest that finished with a result, or, while none has, the latest.
    """
    return gradings.latest_with_result(rows) or max(rows, key=lambda row: row.attempt)


def usable(rows: Sequence[Grading]) -> Usable:
    """Which of one submission's attempts a leaderboard reads, and where the
    submission stands by it: the latest attempt that finished with a
    result, a candidate; with none, still grading while the latest attempt
    is queued, running or a system error, and nothing once it is cancelled
    or ended over the limit.
    """
    row = counted(rows)
    if gradings.has_result(row):
        return Usable(State.CANDIDATE, row)
    if row.status in (GradingStatus.CANCELLED, GradingStatus.OVER_LIMIT):
        return Usable(State.VOID, None)
    return Usable(State.GRADING, None)


@dataclass(frozen=True, slots=True)
class RunScored:
    """A task's grading worked out on read: the live publication's runs
    and plan, the grading from its row, every value, as organisers read it,
    and from its shown runs alone, which `run_showing.shown` serves an
    entrant from before the reveal (#648), worked out only when called
    (stage 5 section 6, item 129), the values reading a column the entrant
    could set, and the runs the row's plan did not show, which a value shown
    from the shown runs alone may not read (item 134).
    """

    held: RunsHeld
    whole: Worked
    early: Callable[[], Worked]
    self_reported: frozenset[str]
    hidden: frozenset[str] = frozenset()


async def score_rows(ctx: Context, rows: Iterable[Grading]) -> dict[uuid.UUID, list[Grading]]:
    """Each of `rows`' own score rows, by the grading they score."""
    ids = sorted({row.id for row in rows})
    found: dict[uuid.UUID, list[Grading]] = {}
    if not ids:
        return found
    for each in await ctx.db.scalars(
        select(Grading).where(
            Grading.pipeline == SCORE,
            Grading.scored_id.in_(ids),
            Grading.scored_check.is_(None),
        )
    ):
        assert each.scored_id is not None
        found.setdefault(each.scored_id, []).append(each)
    return found


async def run_scored(
    ctx: Context,
    current: PublishedTask,
    settings: ContestDefinition,
    extension: Extension,
    row: Grading,
    scored: Sequence[Grading],
    marks: Mapping[str, Fraction] | None = None,
) -> RunScored:
    """The values of a task's submission (SIMPLER-CORE.md 9.2): the live
    publication's `scoring` over the runs of its row, done or failed with a
    result, matched by run id, with the facts of the row's due, its
    extension included, and the contest's start; and the same from the
    row's shown runs alone, which is all an entrant reads until the reveal
    (`run_showing`). A run the row does not hold waits only when the row's
    own plan holds it and the row failed. Any other, such as one a later
    save added, never ran (`run_results`). The programs' numbers are those
    of the latest of `scored`, the row's score rows read, that ended: a
    program the publication of the latest of them runs waits while that
    one gives no number for it, and every one waits while the row failed.
    The marks entered for the submission's `entered` values are read with
    them (`entries`), unless the caller read them already, as `marks`.
    Every value is worked out, one reading a mark among them: an entrant's
    page gives no marks while what the leaderboards' cells counted holds
    them back (`submissions`). `compiled` waits while its row, whose plan
    holds its compile, failed. Worked out on every read, never stored
    (stage 5 section 6, item 1).
    """
    scoring = current.definition.scoring
    held = await entrant_view.runs_held(ctx, current)
    failed = row.status != GradingStatus.DONE
    latest = max(scored, key=lambda each: each.attempt, default=None)
    ended = max(
        (each for each in scored if each.status in FINISHED_WITH_RESULT),
        key=lambda each: each.attempt,
        default=None,
    )
    numbers = ended.result if ended is not None else None
    scoring_at = latest.publication_id if latest is not None else row.publication_id
    planned, programs, compiles = await _planned(ctx, current, row, held, scoring_at)
    shown = frozenset(run for run, early in planned.items() if early)
    hidden = frozenset(run for run, early in planned.items() if not early)
    programs_waiting = programs if failed else unreported(numbers, programs)
    entry = settings.entry(current.name)
    due = due_of(settings, entry, extension) if entry is not None else None
    if marks is None:
        marks = await entries.entered_of(ctx, current.id, row.submission_id)

    def work(result: Mapping[str, Any] | None, runs: Collection[str]) -> Worked:
        grading = run_grading(
            held.runs,
            result,
            early=shown,
            waiting=runs if failed else (),
            compiling=held.compiling,
            programs_waiting=programs_waiting,
            compiling_waiting=compiles if failed else (),
        )
        facts = facts_of(due, settings.start, row.submitted_at, grading.compiled)
        outcomes = worked_out(scoring, held.runs, grading, facts, held.columns, marks)
        return Worked(grading, outcomes, facts)

    given = _with_values(row.result, numbers)
    whole = work(given, planned)
    if not hidden:
        # Every run is shown, so the shown runs alone work out the same.
        return RunScored(held, whole, lambda: whole, held.self_reported)
    kept: list[Worked] = []

    def alone() -> Worked:
        if not kept:
            kept.append(work(_only(given, shown), shown))
        return kept[0]

    return RunScored(held, whole, alone, held.self_reported, hidden)


def sample_scored(
    scoring: Scoring, held: RunsHeld, plan: RunPlan, programs: Collection[str]
) -> RunScored:
    """A made-up graded submission's values (`forge.domain.sample`), worked
    out as a real one's are, for the staff preview."""
    result = sample_result(held.runs, plan, programs)
    shown = frozenset(run.id for run in held.runs if run.early)
    marks = sample_marks(scoring.values)

    def work(given: Mapping[str, Any] | None) -> Worked:
        grading = run_grading(held.runs, given, early=shown, waiting=(), compiling=held.compiling)
        assert grading.compiled is not None, "nothing of a sample waits"
        facts = {
            "seconds_late": Fraction(0),
            "seconds": SECONDS,
            "compiled": Fraction(grading.compiled),
        }
        return Worked(
            grading, worked_out(scoring, held.runs, grading, facts, held.columns, marks), facts
        )

    whole, alone = work(result), work(_only(result, shown))
    hidden = frozenset(run.id for run in held.runs if not run.early)
    return RunScored(held, whole, lambda: alone, held.self_reported, hidden)


def _with_values(
    result: Mapping[str, Any] | None, score: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """A grading's `result` read with its score row's numbers and why a
    value has none, none while no score row ended."""
    if result is None:
        return None
    return {
        **result,
        "values": (score or {}).get("values") or {},
        "missing": (score or {}).get("missing") or {},
    }


def _only(result: Mapping[str, Any] | None, runs: Collection[str]) -> Mapping[str, Any] | None:
    """`result` with only the runs `runs` names: what the steps done once
    gave and the values' programs' numbers are kept (#648)."""
    if result is None:
        return None
    return {**result, "runs": [run for run in result.get("runs", ()) if run["id"] in runs]}


async def _planned(
    ctx: Context, current: PublishedTask, row: Grading, held: RunsHeld, scoring: str
) -> tuple[dict[str, bool], frozenset[str], frozenset[str]]:
    """Each run of the publication `row` grades against, by id, with whether
    its plan shows it during the contest in the split `row` was made with,
    each value whose program the publication `scoring` runs, and each step
    `row` runs that `compiled` reads; the live publication's runs when that
    one is gone, and no program or step."""
    found = _publication(current, row.publication_id)
    if found is None:
        log.warning("scores.publication_gone", task=current.id, publication=row.publication_id)
        return {run.id: run.early for run in held.runs}, frozenset(), frozenset()
    plan = (await entrant_view.plan_at(ctx, current.id, found.version)).for_split(
        row.released_split
    )
    scored_at = _publication(current, scoring)
    if scored_at is None:
        programs: frozenset[str] = frozenset()
    elif scored_at.id == found.id:
        programs = _programs(plan)
    else:
        programs = _programs(await entrant_view.plan_at(ctx, current.id, scored_at.version))
    compiles = frozenset(
        each.step for each in plan.pipeline("grading") if each.step in held.compiling
    )
    return {run.id: run.early for run in plan.runs}, programs, compiles


def _programs(plan: RunPlan) -> frozenset[str]:
    """Each value whose program the plan's score run runs."""
    return frozenset(
        value.name
        for each in plan.pipeline("score")
        if (value := plan.steps[each.step].value) is not None
    )


def _publication(current: PublishedTask, publication: str) -> Publication | None:
    return next((each for each in current.publications if each.id == publication), None)

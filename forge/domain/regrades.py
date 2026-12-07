"""A regrade of many and what it changed (TASK-FORMAT.md section 3.5).

A rejudge of a task and the regrade every submission to it gets when a save
publishes a change to how it grades are each one regrade, by what started
it (`RegradeCause`). Each submission's latest attempt of it is set beside
the result that counted for that submission when the regrade began, the
latest earlier attempt that finished with one, and where it stands is one
`ChangeKind`:

- `regraded`, it finished with a result and had one before, whatever its
  values did, which `run_changes` says;
- `new`, it finished with a result and had none to compare with;
- `running`, still being graded; `failed`, no result yet, its latest
  attempt a system error or cancelled; and `over_limit`, ended without
  being graded since its entrant had no room left under `submissions.max`.

A regrade's summary counts its submissions by change, `graded` being those
that finished with a result.

What a regrade changed is summed up by what it changed, not by a direction
(SIMPLER-CORE.md 11.8, stage 5 section 6 item 4): each value of a
submission whose number or text changed, old to new (`run_changes`). Its
values have no direction (#490): up and down are a
row's place on a leaderboard, which the leaderboard's sort says, and each leaderboard that
reads the task gives its rows before and after (`LeaderboardDiff`, from phase
5.5).
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction

from forge.domain.ids import PublicationId
from forge.domain.leaderboards import Counted, Header, LeaderboardView
from forge.domain.names import WorkspaceOwner
from forge.domain.publication_record import Publication
from forge.domain.run_results import Worked
from forge.domain.run_showing import value_given


class RegradeCause(StrEnum):
    """What started a regrade of many: staff's `rejudge` of the task, or the
    `save` that published a change to how it grades.
    """

    REJUDGE = "rejudge"
    SAVE = "save"


class ChangeKind(StrEnum):
    """What a regrade did to one submission, as the module says."""

    REGRADED = "regraded"
    NEW = "new"
    RUNNING = "running"
    FAILED = "failed"
    OVER_LIMIT = "over_limit"


GRADED = (ChangeKind.REGRADED, ChangeKind.NEW)
"""The changes of a submission whose regrade finished with a result."""


@dataclass(frozen=True, slots=True)
class Compared:
    """What a regrade did to one submission: the change, the attempt whose
    result it replaced, none when there was none, and its own attempt, none
    while it has no result.
    """

    change: ChangeKind
    earlier: int | None
    now: int | None


def counted_under(
    cause: RegradeCause, against: PublicationId, publications: Sequence[Publication]
) -> PublicationId:
    """The publication that was the task's latest just before a regrade
    against `against` began, of the task's `publications`: `against` itself
    for a rejudge, which publishes nothing; for a save's regrade, the latest
    publication before the one the save made, or `against` when there is
    none.
    """
    if cause is RegradeCause.REJUDGE:
        return against
    own = next((each for each in publications if each.id == against), None)
    before = [each for each in publications if own is not None and each.number < own.number]
    return max(before, key=lambda each: each.number).id if before else against


def change_of(earlier: int | None) -> ChangeKind:
    """Where a regrade's finished result stands beside `earlier`, the
    attempt whose result it replaced: `new` when there is none. Only a
    finished result is asked about here.
    """
    return ChangeKind.NEW if earlier is None else ChangeKind.REGRADED


def counted(changes: Iterable[ChangeKind]) -> dict[ChangeKind, int]:
    """How many submissions each change counts, every change named, 0 where
    none.
    """
    found = Counter(changes)
    return {change: found[change] for change in ChangeKind}


@dataclass(frozen=True, slots=True)
class ValueChange:
    """One value of a task's submission that a regrade changed: its
    name, its number before and after, none where it had none or waits,
    whether it waits after, for a run or for staff, and its text, or its
    outcome's word and colour, on each side."""

    name: str
    before: Fraction | None
    after: Fraction | None
    waiting: bool = False
    text_before: str | None = None
    text_after: str | None = None
    outcome_before: Mapping[str, str] | None = None
    outcome_after: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class CellDiff:
    """One displayed cell of a row, its number before the regrade and
    after, none for missing, and the submissions it left out after as
    still waiting, as the live leaderboard says; its text, or its outcome's
    word and colour, on each side."""

    column: str
    before: Fraction | None
    after: Fraction | None
    waiting: tuple[Counted, ...] = ()
    text_before: str | None = None
    text_after: str | None = None
    outcome_before: Mapping[str, str] | None = None
    outcome_after: Mapping[str, str] | None = None

    @property
    def changed(self) -> bool:
        """Whether its number, text or word changed; a colour alone is no
        change."""
        said = _said(self.text_before, self.outcome_before)
        return self.before != self.after or said != _said(self.text_after, self.outcome_after)


def _said(text: str | None, outcome: Mapping[str, str] | None) -> str | None:
    return outcome["word"] if outcome is not None else text


@dataclass(frozen=True, slots=True)
class RowDiff:
    """One row of a leaderboard before the regrade and after: who, its name, its
    place on each side, none on a leaderboard with no `sort`, its displayed
    cells, and its submissions the regrade is still grading, whose result
    from before it the after side reads meanwhile, so the row may still
    move."""

    owner: WorkspaceOwner
    name: str
    place_before: int | None
    place_after: int | None
    cells: tuple[CellDiff, ...]
    regrading: tuple[Counted, ...] = ()


@dataclass(frozen=True, slots=True)
class LeaderboardDiff:
    """One leaderboard that reads a regraded task, as staff read it, every row
    and cell and no hold (stage 5 section 6, items 4 and 71): its key and
    title, its displayed columns' headers as they stand after, the keys it
    sorts by, and each row in its order after the regrade, with its place
    and cells before and after; or, `unread`, no headers and no rows,
    since the publication the results counted under before no longer
    reads, as the summary counts those submissions `unread`."""

    leaderboard: str
    title: str
    headers: tuple[Header, ...]
    sort: tuple[tuple[str, str], ...]
    rows: tuple[RowDiff, ...]
    unread: bool = False


def leaderboard_diff(
    before: LeaderboardView,
    after: LeaderboardView,
    regrading: Mapping[WorkspaceOwner, tuple[Counted, ...]],
) -> LeaderboardDiff:
    """A leaderboard worked out before a regrade and after, row by row,
    `regrading` each row's submissions the regrade is still grading."""
    was = {row.owner: row for row in before.rows}
    rows: list[RowDiff] = []
    for row in after.rows:
        then = was.get(row.owner)
        cells = tuple(
            CellDiff(
                cell.column,
                old.number if old is not None else None,
                cell.number,
                cell.waiting,
                old.text if old is not None else None,
                cell.text,
                old.outcome if old is not None else None,
                cell.outcome,
            )
            for cell in row.cells
            for old in (then.cell(cell.column) if then is not None else None,)
        )
        rows.append(
            RowDiff(
                row.owner,
                row.name,
                then.place if then is not None else None,
                row.place,
                cells,
                regrading.get(row.owner, ()),
            )
        )
    return LeaderboardDiff(after.key, after.title, after.headers, after.sort, tuple(rows))


def run_changes(
    before: Worked | None,
    after: Worked,
    colours_before: Mapping[str, Mapping[str, str]],
    colours_after: Mapping[str, Mapping[str, str]],
) -> tuple[ValueChange, ...]:
    """What a regrade's grading `after` changed against `before`, the one
    that counted when the regrade began, none when none did, as organisers
    read it: every value whose number, text or outcome's word moved, or
    that now waits or no longer does, in the order the task lists them. A
    value giving an outcome column's word is told as its outcome, in the
    colours of the publication each side counted under (`colours_before`,
    `colours_after`); a colour alone is no change."""
    then = before.outcomes if before is not None else {}
    values: list[ValueChange] = []
    for name in [*after.outcomes, *(each for each in then if each not in after.outcomes)]:
        was, now = then.get(name), after.outcomes.get(name)
        old = was.number if was is not None else None
        new = now.number if now is not None else None
        old_text = was.text if was is not None else None
        new_text = now.text if now is not None else None
        waits = now is not None and now.waiting
        if old != new or old_text != new_text or (was is not None and was.waiting) != waits:
            old_look = value_given(name, old_text, colours_before)
            new_look = value_given(name, new_text, colours_after)
            values.append(
                ValueChange(
                    name,
                    old,
                    new,
                    waits,
                    old_look.get("text"),
                    new_look.get("text"),
                    old_look.get("outcome"),
                    new_look.get("outcome"),
                )
            )
    return tuple(values)

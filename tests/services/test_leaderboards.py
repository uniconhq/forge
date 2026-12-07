"""The contest's leaderboards as each viewer reads them (SIMPLER-CORE.md
10.2, the leaderboards note's 6.3): a visitor and an entrant read a leaderboard
for everyone with each row's values as that row's entrant is shown them,
and only their own row of the gradebook; a withdrawn task's columns are
listed to no entrant, and only staff are told a header's bounds; the hold
keeps every row but the viewer's own as it stood at its `from`, counting
the rest held, until its `until` or a manager of the contest ends it
early, asked first, the end kept with who and when, a hold written again
with a later `from` holding afresh; and the contest home shows an entrant
their own row of each leaderboard they read.
"""

import uuid
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any

import pytest

from forge.domain.grading import GradingStatus
from forge.domain.leaderboards import Counted, LeaderboardCell, LeaderboardView, LeaderboardViewRow
from forge.domain.roles import Scope
from forge.domain.submissions import SubmittedInput
from forge.runtime.setup import Setup
from forge.services import contest_home, leaderboards, submissions
from forge.testing import FakeClock
from tests.services.conftest import SPRING, Acme, signed_in, upload, write_contest
from tests.services.test_examples import BASE, _judged, _task, _workflows
from tests.services.test_pipelines import (
    AFTER_CLOSE,
    ALL_RIGHT,
    BEFORE_CLOSE,
    LIVE,
    _checked,
    _ended,
    _rows,
    _staff,
    _submit,
)
from tests.services.test_run_read import CODE, Islands
from tests.services.test_run_task_saves import TASKS

CONTEST = Scope("acme", "spring")
LEADERBOARDS = """\
leaderboards:
  standings:
    title: Standings
    audience: {who: everyone}
    columns:
      sample:
        block: otherwise
        of: [{value: [{block: latest, from: {results: islands}}, sample_score]}, 0]
      total:
        block: otherwise
        of: [{value: [{block: latest, from: {results: islands}}, total]}, 0]
      tries: {block: count, over: {results: islands}}
    sort: [{sample: desc}, {tries: asc}]
    display: [sample, total, tries]
  gradebook:
    audience: {who: entrants, rows: own}
    columns:
      total:
        block: otherwise
        of: [{value: [{block: latest, from: {results: islands}}, total]}, 0]
    sort: [{total: desc}]
    display: [total]
"""
"""A leaderboard for everyone over islands' sample score, shown at once, and its
total, shown after the close; and a gradebook each entrant reads alone."""

OPEN = LIVE + LEADERBOARDS
HOLD_FROM = datetime(2026, 9, 26, 14, tzinfo=UTC)
HELD = LIVE + "hold: {from: 2026-09-26T14:00:00Z, until: staff}\n" + LEADERBOARDS
"""The leaderboards, held from 14:00 until staff end it."""


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 9, 26, hour, minute, tzinfo=UTC)


async def _graded(setup: Setup) -> None:
    """Every row still running ended with every run accepted."""
    for row in await _rows(setup, "grading"):
        if row.status is not GradingStatus.DONE:
            await _ended(setup, row, ALL_RIGHT)


async def _entrant(setup: Setup, acme: Acme, islands: Islands, user: int) -> Any:
    """A new entrant, signed in as `user`, named for it, with one
    submission of islands graded."""
    acme.fake.add_user(user, f"entrant{user}")
    session = await _submit(setup, acme, islands, user=user)
    await _graded(setup)
    return session


async def _again(setup: Setup, acme: Acme, islands: Islands, session: Any) -> None:
    """Another submission of islands by the entrant, graded."""
    made = await upload(setup, acme.fake, session, islands.task, CODE, input="code")
    await submissions.submit(
        setup,
        session,
        islands.task,
        {"code": SubmittedInput(uploads=(made.id,)), "language": SubmittedInput(value="python")},
        idempotency_key=uuid.uuid4().hex,
    )
    await setup.settle()
    await _graded(setup)


def _cells(row: LeaderboardViewRow) -> list[tuple[str, Fraction | None, bool]]:
    return [(cell.column, cell.number, cell.hidden) for cell in row.cells]


def _rows_of(leaderboard: LeaderboardView) -> list[tuple[str, int | None, int]]:
    return [(row.name, row.place, row.held) for row in leaderboard.rows]


async def _standings(setup: Setup, session: Any) -> LeaderboardView:
    found = await leaderboards.seen(setup, session, SPRING, "standings")
    assert len(found) == 1
    return found[0]


async def test_everyone_reads_each_row_as_its_own_entrant_is_shown_it(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, contest=OPEN)
    first = await _entrant(setup, acme, islands, 20)
    await _entrant(setup, acme, islands, 21)
    clock.set(BEFORE_CLOSE)
    staff = await _staff(setup, acme)

    visitor = await leaderboards.seen(setup, None, SPRING)
    entrant = await leaderboards.seen(setup, first, SPRING)
    [everyone, staffs] = await leaderboards.seen(setup, staff, SPRING)

    # A visitor reads the leaderboard for everyone and no gradebook. The total
    # is shown only after the close, so it has no number on any row, and
    # why, and what each cell counted, is told to nobody but the row's own
    # entrant (item 127).
    assert [leaderboard.key for leaderboard in visitor] == ["standings"]
    [standings] = visitor
    assert _rows_of(standings) == [("entrant20", 1, 0), ("entrant21", 1, 0)]
    for row in standings.rows:
        assert _cells(row) == [
            ("sample", Fraction(1), False),
            ("total", None, False),
            ("tries", Fraction(1), False),
        ]
        assert not row.told and row.cells[0].counted == ()
    # An entrant also reads their own gradebook row, with no place, and is
    # told what their own cells counted.
    assert [leaderboard.key for leaderboard in entrant] == ["standings", "gradebook"]
    mine, other = entrant[0].rows
    assert mine.told and mine.cells[0].counted == (Counted("islands", 1),)
    assert not other.told
    [row] = entrant[1].rows
    assert (row.name, row.place, row.cells) == (
        "entrant20",
        None,
        (LeaderboardCell("total", None, hidden=True),),
    )
    # Staff read every value, of both leaderboards.
    assert [cell.number for cell in everyone.rows[0].cells] == [1, 100, 1]
    assert [len(staffs.rows), staffs.rows[0].cells[0].number] == [2, 100]

    clock.set(AFTER_CLOSE)
    after = await _standings(setup, None)
    assert [cell.number for cell in after.rows[1].cells] == [1, 100, 1]


async def test_a_column_shows_a_value_to_no_entrant_whose_show_lists_it_under_no_values(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    # Every run's score is shown after the deadline, but total is listed
    # under no moment's values, so only staff read it on a leaderboard,
    # even after the close; sample_score, listed always, reads at once.
    unlisted = TASKS["islands"][0].replace("values: [st1, st2, total]", "values: [st1, st2]")
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, unlisted, contest=OPEN)
    first = await _entrant(setup, acme, islands, 20)
    staff = await _staff(setup, acme)
    clock.set(AFTER_CLOSE)

    for viewer in (None, first):
        standings = await _standings(setup, viewer)
        assert [(cell.column, cell.number) for cell in standings.rows[0].cells] == [
            ("sample", Fraction(1)),
            ("total", None),
            ("tries", Fraction(1)),
        ]
    staffs = await _standings(setup, staff)
    assert [cell.number for cell in staffs.rows[0].cells] == [1, 100, 1]


@pytest.mark.parametrize(
    ("word", "colour"),
    # A word the task's outcome does not list is grey.
    [("accepted", "green"), ("teapot", "grey")],
)
async def test_a_column_giving_an_outcomes_word_shows_it_with_its_colour(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock, word: str, colour: str
) -> None:
    first = "    first: {run: [{block: first, from: {runs: all}}, verdict]}\n"
    task = (
        TASKS["islands"][0]
        .replace("  values:\n", "  values:\n" + first, 1)
        .replace(
            "values: [sample_score, sample_time]", "values: [sample_score, sample_time, first]"
        )
    )
    verdict = (
        "      verdict: {value: [{block: latest, from: {results: islands}}, first]}\n    sort:"
    )
    contest = OPEN.replace("    sort:", verdict, 1).replace(
        "display: [sample, total, tries]", "display: [sample, tries, verdict]", 1
    )
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, task, contest=contest)
    acme.fake.add_user(20, "entrant20")
    await _submit(setup, acme, islands, user=20)
    judged = {
        **ALL_RIGHT,
        "runs": [{**run, "outcomes": {"verdict": word}} for run in ALL_RIGHT["runs"]],
    }
    [row] = await _rows(setup, "grading")
    await _ended(setup, row, judged)
    clock.set(BEFORE_CLOSE)
    staff = await _staff(setup, acme)

    # Staff, who read every cell at once, see it as a visitor does.
    for viewer in (None, staff):
        cell = (await _standings(setup, viewer)).rows[0].cells[2]
        assert (cell.number, cell.text, cell.outcome) == (
            None,
            None,
            {"word": word, "colour": colour},
        )


async def test_a_withdrawn_tasks_columns_are_listed_to_no_entrant_and_read_nothing(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, contest=OPEN)
    first = await _entrant(setup, acme, islands, 20)
    await write_contest(
        acme.fake, OPEN.replace("  - id: islands\n", "  - {id: islands, withdrawn: true}\n")
    )
    staff = await _staff(setup, acme)

    entrant = await _standings(setup, first)
    staffs = await _standings(setup, staff)

    assert (entrant.headers, entrant.rows[0].cells, entrant.rows[0].place) == ((), (), None)
    assert entrant.dropped == ("sample", "tries")
    # Staff still read the columns, over no results.
    assert [header.name for header in staffs.headers] == ["sample", "total", "tries"]
    assert [cell.number for cell in staffs.rows[0].cells] == [0, 0, 0]


async def test_only_staff_are_told_a_headers_bounds_and_that_they_are_staff(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, contest=OPEN)
    entrant = await _entrant(setup, acme, islands, 20)
    staff = await _staff(setup, acme)

    def bounds(leaderboard: LeaderboardView) -> list[tuple[str, Fraction | None, Fraction | None]]:
        return [(each.name, each.at_least, each.at_most) for each in leaderboard.headers]

    none = [("sample", None, None), ("total", None, None), ("tries", None, None)]
    for moment in (BEFORE_CLOSE, AFTER_CLOSE):
        clock.set(moment)
        for viewer in (None, entrant):
            seen = await _standings(setup, viewer)
            assert (bounds(seen), seen.staff) == (none, False)
        staffs = await _standings(setup, staff)
        assert bounds(staffs) == [
            ("sample", 0, 1),
            ("total", Fraction(0), Fraction(100)),
            ("tries", 0, 50),
        ]
        assert staffs.staff


MARKED = OPEN.replace(
    "      tries: {block: count, over: {results: islands}}\n",
    "      tries: {block: count, over: {results: islands}}\n"
    "      marked: {block: max, over: {results: islands}, of: {value: [islands, marked]}}\n",
).replace("display: [sample, total, tries]", "display: [sample, total, tries, marked]")
"""The standings with a column that reads a fact, bounded whatever the task's values."""


async def test_only_staff_are_told_the_bounds_of_a_column_over_a_fact(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, contest=MARKED)
    entrant = await _entrant(setup, acme, islands, 20)
    staff = await _staff(setup, acme)

    def marked(leaderboard: LeaderboardView) -> tuple[Fraction | None, Fraction | None]:
        (header,) = [each for each in leaderboard.headers if each.name == "marked"]
        return header.at_least, header.at_most

    for viewer in (None, entrant):
        assert marked(await _standings(setup, viewer)) == (None, None)
    assert marked(await _standings(setup, staff)) == (Fraction(0), Fraction(1))


MIXED = """\
tasks:
  - id: a
  - {id: b, release_at: 2026-09-26T13:00:00Z}
leaderboards:
  both:
    audience: {who: everyone}
    columns:
      tries:
        block: add
        of: [{block: count, over: {results: a}}, {block: count, over: {results: b}}]
      best:
        block: add
        of:
          - {block: max, over: {results: a}, of: {value: [a, score]}}
          - {block: max, over: {results: b}, of: {value: [b, score]}}
    display: [tries, best]
"""
"""A leaderboard whose columns each read a task released at the start and one
released at 13:00."""


async def test_staff_are_told_the_bounds_of_a_task_not_yet_released(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(at(12, 0))
    await _workflows(acme)
    await write_contest(acme.fake, BASE + MIXED)
    shown = _judged(
        "Task",
        "    score: {block: max, over: {runs: all}, of: {run: [all, score]}}\n",
        "    always:\n      values: [score]\n      runs: [{of: all, fields: [verdict, score]}]\n",
    )
    await _task(setup, acme, "a", shown)
    await _task(setup, acme, "b", shown)
    staff = await _staff(setup, acme)

    async def bounds(session: Any) -> list[tuple[str, Fraction | None, Fraction | None]]:
        [leaderboard] = await leaderboards.seen(setup, session, SPRING, "both")
        return [(each.name, each.at_least, each.at_most) for each in leaderboard.headers]

    every = [("tries", Fraction(0), Fraction(100)), ("best", Fraction(0), Fraction(2))]
    assert await bounds(staff) == every
    clock.set(at(13, 0))
    assert await bounds(staff) == every
    assert await bounds(None) == [("tries", None, None), ("best", None, None)]


async def _held_contest(setup: Setup, acme: Acme, clock: FakeClock, contest: str) -> Any:
    """entrant20 submitting at 13:00 and 14:30, entrant21 at 14:45, each
    graded; both sessions, read at 14:50."""
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, contest=contest)
    first = await _entrant(setup, acme, islands, 20)
    clock.set(at(14, 30))
    await _again(setup, acme, islands, first)
    clock.set(at(14, 45))
    second = await _entrant(setup, acme, islands, 21)
    clock.set(BEFORE_CLOSE)
    return first, second


async def test_the_hold_keeps_other_rows_as_they_stood_at_from_and_counts_the_rest(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    first, _ = await _held_contest(setup, acme, clock, HELD)
    staff = await _staff(setup, acme)

    visitor = await _standings(setup, None)
    entrant = await _standings(setup, first)
    staffs = await _standings(setup, staff)

    # Others read entrant20 with only the submission made before 14:00,
    # and entrant21 with none, each told how many are held; a row with
    # nothing left reads no hidden value, so its total is the fallback.
    assert visitor.held_from == HOLD_FROM
    assert _rows_of(visitor) == [("entrant20", 1, 1), ("entrant21", 2, 1)]
    assert [cell.number for cell in visitor.rows[0].cells] == [1, None, 1]
    assert [cell.number for cell in visitor.rows[1].cells] == [0, 0, 0]
    # Their own row is whole to its entrant; the other is held.
    assert _rows_of(entrant) == [("entrant20", 1, 0), ("entrant21", 2, 1)]
    assert entrant.rows[0].cells[2] == LeaderboardCell(
        "tries", Fraction(2), (Counted("islands", 1), Counted("islands", 2))
    )
    # Staff read every row whole.
    assert staffs.held_from is None
    assert [row.held for row in staffs.rows] == [0, 0]
    assert [(row.name, row.cells[2].number) for row in staffs.rows] == [
        ("entrant21", Fraction(1)),
        ("entrant20", Fraction(2)),
    ]


async def test_the_contest_home_shows_an_entrant_their_own_row_of_each_leaderboard(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    first, second = await _held_contest(setup, acme, clock, HELD)

    home = await contest_home.home(setup, first, SPRING)
    staff_home = await contest_home.home(setup, await signed_in(setup, acme.fake, 7), SPRING)

    assert [(leaderboard.key, _rows_of(leaderboard)) for leaderboard in home.standing] == [
        ("standings", [("entrant20", 1, 0)]),
        ("gradebook", [("entrant20", None, 0)]),
    ]
    assert [cell.number for cell in home.standing[0].rows[0].cells] == [1, None, 2]
    assert staff_home.standing == ()
    # The other entrant's own row is whole to them, past the hold.
    other = await contest_home.home(setup, second, SPRING)
    assert [cell.number for cell in other.standing[0].rows[0].cells] == [1, None, 1]


RANKED = OPEN.replace("sort: [{sample: desc}, {tries: asc}]", "sort: [{total: desc}]", 1)
"""The leaderboards, the one for everyone ranked by the total shown after the
close."""


async def test_a_value_whose_row_still_runs_after_the_reveal_waits_for_every_viewer(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(at(13, 0))
    islands = await _checked(setup, acme, contest=RANKED)
    sessions = []
    for user in (20, 21):
        acme.fake.add_user(user, f"entrant{user}")
        sessions.append(await _submit(setup, acme, islands, user=user))
    done, running = await _rows(setup, "grading")
    await _ended(setup, done, ALL_RIGHT)
    clock.set(AFTER_CLOSE)

    visitor = await _standings(setup, None)
    staff = await _standings(setup, await _staff(setup, acme))
    graded, grading = staff.rows
    own = await _standings(setup, sessions[[20, 21].index(int(grading.name[-2:]))])

    # The grading row's total still waits on its runs, so the latest
    # pick passes over its submission and the total falls back to 0, as
    # staff read it; it is hidden from nobody, so the leaderboard keeps its
    # places.
    assert visitor.dropped == ()
    assert _rows_of(visitor) == [(graded.name, 1, 0), (grading.name, 2, 0)]
    assert [_cells(row) for row in visitor.rows] == [_cells(row) for row in staff.rows]
    assert _cells(visitor.rows[1])[1] == ("total", Fraction(0), False)
    # Only its own entrant, and staff, are told it waits.
    waits = (Counted("islands", running.submission_number),)
    assert grading.cells[1].waiting == waits
    assert own.rows[1].cells[1].waiting == waits
    assert not visitor.rows[1].told
    assert [row.grading for row in (own.rows[1], grading, visitor.rows[1])] == [1, 1, 0]

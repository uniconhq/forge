"""What a regrade did to one submission, without a database (#448,
TASK-FORMAT.md section 3.5): a finished result beside an earlier one is
unchanged, and with nothing to compare it is newly graded; what changed is
said by its values.
"""

import uuid
from datetime import UTC, datetime
from fractions import Fraction
from types import SimpleNamespace
from typing import cast

from forge.domain.definitions.leaderboard_settings import LeaderboardAudience
from forge.domain.ids import PublicationId, VersionId
from forge.domain.leaderboards import Header, LeaderboardCell, LeaderboardView, LeaderboardViewRow
from forge.domain.names import EntrantOwner
from forge.domain.publication_record import Publication
from forge.domain.regrades import (
    ChangeKind,
    RegradeCause,
    ValueChange,
    change_of,
    counted,
    counted_under,
    leaderboard_diff,
    run_changes,
)
from forge.domain.run_results import Worked


def test_a_finished_result_is_unchanged_beside_an_earlier_one_and_new_without() -> None:
    assert change_of(1) is ChangeKind.REGRADED
    assert change_of(None) is ChangeKind.NEW


def test_every_change_is_counted_zero_where_none() -> None:
    found = counted([ChangeKind.NEW, ChangeKind.NEW, ChangeKind.FAILED])

    assert found[ChangeKind.NEW] == 2 and found[ChangeKind.FAILED] == 1
    assert set(found) == set(ChangeKind) and found[ChangeKind.REGRADED] == 0


def _publication(number: int) -> Publication:
    return Publication(
        PublicationId(f"acme/spring/sum#{number}"),
        number,
        VersionId(f"v{number}"),
        False,
        (),
        datetime(2026, 10, 13, tzinfo=UTC),
    )


def test_a_result_counted_under_the_latest_publication_before_the_regrade() -> None:
    every = [_publication(1), _publication(2), _publication(3)]
    third = PublicationId("acme/spring/sum#3")

    # A save's regrade grades against the publication the save made; a
    # rejudge against the one that was already the latest.
    assert counted_under(RegradeCause.SAVE, third, every) == "acme/spring/sum#2"
    assert counted_under(RegradeCause.REJUDGE, third, every) == third
    assert counted_under(RegradeCause.SAVE, PublicationId("acme/spring/sum#1"), every) == (
        "acme/spring/sum#1"
    )


def _worked(**values: object) -> Worked:
    """A grading worked out to `values`: a number, a text, or "waiting"."""
    outcomes = {
        name: SimpleNamespace(
            number=Fraction(each) if isinstance(each, int) else None,
            text=each if isinstance(each, str) and each != "waiting" else None,
            waiting=each == "waiting",
        )
        for name, each in values.items()
    }
    return cast(Worked, SimpleNamespace(outcomes=outcomes))


def test_a_regrade_names_each_value_that_moved_in_the_tasks_order() -> None:
    before = _worked(same=1, score=1, verdict="accepted", held=2, gone=3)
    after = _worked(same=1, score=0, verdict="wrong", held="waiting", added=4)

    assert run_changes(before, after, {}, {}) == (
        ValueChange("score", Fraction(1), Fraction(0), False, None, None),
        ValueChange("verdict", None, None, False, "accepted", "wrong"),
        ValueChange("held", Fraction(2), None, True, None, None),
        ValueChange("added", None, Fraction(4), False, None, None),
        ValueChange("gone", Fraction(3), None, False, None, None),
    )
    assert run_changes(None, _worked(score=1), {}, {}) == (
        ValueChange("score", None, Fraction(1), False, None, None),
    )


def test_a_regrade_tells_a_value_giving_an_outcome_columns_word_as_its_outcome() -> None:
    colours = {"verdict": {"accepted": "green", "wrong": "red"}}
    before, after = _worked(verdict="accepted"), _worked(verdict="wrong")

    assert run_changes(before, after, colours, colours) == (
        ValueChange(
            "verdict",
            None,
            None,
            outcome_before={"word": "accepted", "colour": "green"},
            outcome_after={"word": "wrong", "colour": "red"},
        ),
    )
    # A publication that only recolours the word changes nothing.
    recoloured = {"verdict": {"accepted": "blue"}}
    assert run_changes(before, before, colours, recoloured) == ()
    assert run_changes(before, after, colours, recoloured) == (
        ValueChange(
            "verdict",
            None,
            None,
            outcome_before={"word": "accepted", "colour": "green"},
            outcome_after={"word": "wrong", "colour": "grey"},
        ),
    )


def _board(word: str, colour: str | None = None) -> LeaderboardView:
    owner = EntrantOwner(uuid.UUID(int=1))
    colour = colour or {"accepted": "green", "wrong_answer": "red"}[word]
    cell = LeaderboardCell("verdict", None, outcome={"word": word, "colour": colour})
    return LeaderboardView(
        "board",
        "Board",
        cast(LeaderboardAudience, None),
        (Header("verdict"),),
        (),
        (LeaderboardViewRow(owner, "ada", None, (cell,)),),
    )


def test_a_regrade_turning_one_outcome_word_into_another_shows_both_with_their_colours() -> None:
    diff = leaderboard_diff(_board("accepted"), _board("wrong_answer"), {})

    [row] = diff.rows
    [cell] = row.cells
    assert (cell.outcome_before, cell.outcome_after) == (
        {"word": "accepted", "colour": "green"},
        {"word": "wrong_answer", "colour": "red"},
    )
    assert (cell.text_before, cell.text_after) == (None, None)
    assert cell.changed
    [same] = leaderboard_diff(_board("accepted"), _board("accepted"), {}).rows[0].cells
    assert not same.changed


def test_a_regrade_that_only_recolours_a_cells_word_lists_no_change_for_it() -> None:
    [cell] = leaderboard_diff(_board("accepted"), _board("accepted", "blue"), {}).rows[0].cells

    # Each side is still drawn in its own publication's colour.
    assert (cell.outcome_before, cell.outcome_after) == (
        {"word": "accepted", "colour": "green"},
        {"word": "accepted", "colour": "blue"},
    )
    assert not cell.changed

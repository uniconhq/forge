"""A value a program of the task works out (`exec`, SIMPLER-CORE.md 14),
beside one a manager enters (`entered`): the task saves, building the
program in its save pipeline; once a grading's run is read, the grading
is done and its score run (`score.yml`) runs the program from its source
over the grading's runs file, read through a link, its number kept on its
own score row (Open question 27); a rejudge runs it again with every step,
since nothing is reused (#625); a program that faults is retried once by
itself and then waits for staff, never failing the entrant's grading; a change to
its block scores again, the save saying the cost; a folder with no
`program.yaml` is refused; and an entry outlives a regrade.
"""

import json
import uuid
from collections.abc import Callable
from fractions import Fraction
from typing import Any

import pytest
from sqlalchemy import select

from forge.db.tables.entrants import Entrant
from forge.domain.ci_files.task_file import SCORE_PATH
from forge.domain.errors import Conflict
from forge.domain.grading import SCORE_FILE, UNFINISHED, GradingStatus
from forge.domain.ids import PublicationId, RunId
from forge.domain.names import EntrantOwner
from forge.domain.regrades import ValueChange
from forge.domain.roles import Role
from forge.runtime.setup import Setup
from forge.services import entrant_view, entries, gradings, regrades, run_read, submissions
from forge.services.gradings import sweep
from forge.services.task_save import Published
from forge.settings import Settings
from forge.testing import APP_URL, FORGE_URL, FakeClock, job_ports, logged
from tests.services.conftest import SPRING, Acme, organiser
from tests.services.test_entries import REVIEWED
from tests.services.test_pipelines import (
    BEFORE_CLOSE,
    CHECK_FILES,
    CHECKS,
    ISLANDS,
    LIVE,
    _checks_run,
    _grading,
    _rows,
    _submit,
    _values,
)
from tests.services.test_run_read import (
    R1,
    R2,
    R3,
    R4,
    Islands,
    Written,
    _batch,
    _built,
    _fake,
    _islands,
    _outputs,
    _report,
    _row,
    _run_of,
    _save,
    _step,
    _to_run,
)
from tests.services.test_run_task_saves import _errors
from tests.services.test_run_task_saves import _save as _saved_as

MEAN_YAML = b"values:\n  mean: {better: higher, at_least: 0, at_most: 1}\n"
MEAN_FILES = {"programs/mean/mean.py": b"print(0.75)\n", "programs/mean/program.yaml": MEAN_YAML}
TEXT = REVIEWED.replace(
    "    total:\n",
    "    mean: {block: exec, program: programs/mean/, language: python, over: {runs: all}}\n"
    "    total:\n",
).replace("values: [st1, st2, total]", "values: [st1, st2, total, mean]")
"""islands with a reviewer's mark, and the mean score of every run worked
out by a program of the task, shown after the close."""


@pytest.fixture
def settings(migrated_database_url: str) -> Settings:
    return Settings.for_tests(
        database_url=migrated_database_url,
        public_url=APP_URL,
        forge_public_url=FORGE_URL,
        retry_failed=True,
    )


def _reported(mean: object = 0.75, ended: str = "finished") -> Callable[..., Written]:
    """The program's run: finished with `mean` as its value, or ending as
    `ended` says; exec saying the value is missing when `mean` is none."""

    def write(job: Any) -> Written:
        outcome = "finished" if ended == "finished" else "unfinished"
        outputs: dict[str, Any] = {"outcome": outcome, "ended": ended, "log": "built"}
        files: Written = {}
        if outcome == "finished":
            outputs |= {
                "output": {"folder": "out/output"},
                "time_ms": 3,
                "wall_time_ms": 5,
                "memory_kb": 900,
            }
            files["out/output/stdout"] = b"done\n"
            if mean is None:
                outputs["values_error"] = "mean is missing."
            else:
                outputs["mean"] = mean
        return {"outputs.json": _outputs({"schema_version": 6, "outputs": outputs}), **files}

    return write


def _broken(job: Any) -> Written:
    """A program's run whose outputs.json gives no outcome: the platform's
    fault, never the program's."""
    return {"outputs.json": _outputs({"schema_version": 6, "outputs": {"log": "built"}})}


BROKEN = "The step exec-mean faulted: An item's outputs give no outcome."


async def _checked(setup: Setup, acme: Acme, text: str = TEXT, contest: str = LIVE) -> Islands:
    """islands as `text`, published in `contest`, a running one, its checker
    and the program built in its save pipeline."""
    islands = await _islands(setup, acme, text=text, contest=contest, files=MEAN_FILES)
    [save] = await _rows(setup, "save")
    assert await _to_run(setup, save.id, "save") == ["build-compare", "build-mean"]
    await _step(setup, acme, save.id, "save", "build-compare", _built())
    await _step(setup, acme, save.id, "save", "build-mean", _built())
    assert await _report(setup, save.id, "save") is GradingStatus.DONE
    await setup.settle()
    return islands


async def _ran(setup: Setup, acme: Acme, islands: Islands) -> tuple[Any, Any]:
    """A submission whose grading did its runs, every one right but r4,
    leaving the program; the entrant's session and the row."""
    session = await _submit(setup, acme, islands)
    [row] = await _rows(setup, "grading")
    await _runs(setup, acme, row)
    return session, row


async def _runs(setup: Setup, acme: Acme, row: Any) -> None:
    """The row's runs done, every one right but r4."""
    await _step(setup, acme, row.id, "grading", "solution", _batch())
    await _step(setup, acme, row.id, "grading", "compare", _batch(score=True, wrong={R4}))


async def _again(setup: Setup, acme: Acme, row: Any, mean: Callable[..., Written]) -> GradingStatus:
    """Every step of a row run again, as nothing is reused (#625): the runs
    as `_ran` did them, then its score run's program as `mean` writes it;
    where the row then stands."""
    assert await _to_run(setup, row.id, "grading") == ["solution", "compare"]
    await _runs(setup, acme, row)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    return await _scored(setup, acme, row.id, mean)


async def _scored(
    setup: Setup,
    acme: Acme,
    row: uuid.UUID,
    mean: Callable[..., Written],
    check: int | None = None,
) -> GradingStatus:
    """The latest score run of `row`, or of its check `check`: its program
    as `mean` writes it, then the run ended and swept; where `row` then
    stands."""
    [*_, score] = [
        each
        for each in await _rows(setup, "score")
        if each.scored_id == row and each.scored_check == check
    ]
    await _step(setup, acme, score.id, "score", "exec-mean", mean)
    await _report(setup, score.id, "score")
    return GradingStatus((await _row(setup, row)).status)


async def _taken_over(setup: Setup, acme: Acme) -> Any:
    """The latest save row's steps built and its run read, the save then
    taking over; the row."""
    [*_, save] = await _rows(setup, "save")
    for step in await _to_run(setup, save.id, "save"):
        await _step(setup, acme, save.id, "save", step, _built())
    assert await _report(setup, save.id, "save") is GradingStatus.DONE
    await setup.settle()
    return save


async def _owner(setup: Setup) -> EntrantOwner:
    async with setup.unit_of_work() as ctx:
        entrant = await ctx.db.scalar(select(Entrant.id))
    assert entrant is not None
    return EntrantOwner(entrant)


async def _organised(setup: Setup, acme: Acme, islands: Islands) -> dict[str, Any]:
    manager = await organiser(setup, acme.fake, 7, ISLANDS, Role.MANAGER)
    seen = await submissions.organised(setup, manager, islands.task, await _owner(setup), 1)
    assert seen.grading is not None
    return _values(seen.grading)


async def test_a_task_with_a_program_and_an_entered_value_saves_grades_and_scores(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    session, row = await _ran(setup, acme, islands)
    # The program is compiled from its folder in the step, and reads the
    # runs file of every run as its data.
    given = await job_ports(setup, islands.task, SCORE_PATH, "exec-mean")
    assert (given["language"], given["program/0"]) == ("python", {"task": "/programs/mean/"})
    assert "cpu_time_limit" not in given
    assert given["memory_limit"] == "256"
    assert given["data/runs.json"] == {"runs": [R1, R2, R3, R4]}
    # The grading is done, its mean waiting for its score run, which reads
    # its runs file through the link it is started with.
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    assert (await _organised(setup, acme, islands))["mean"] == "waiting"
    [score] = await _rows(setup, "score")
    assert (score.scored_id, score.scored_check) == (row.id, None)
    started = _fake(setup).ci.runs[RunId(str(score.run_id))]
    assert (started.dispatch.workflow, started.dispatch.submission) == (SCORE_FILE, None)
    assert started.dispatch.results is not None
    runs = json.loads(acme.fake.objects.get(started.dispatch.results))["runs"]
    assert [(run["id"], run["reports"]["score"]) for run in runs] == [
        (R1, 1),
        (R2, 1),
        (R3, 1),
        (R4, 0),
    ]
    assert await _scored(setup, acme, row.id, _reported(0.75)) is GradingStatus.DONE

    # The number is the score row's; the grading keeps its own run's result.
    scored = (await _row(setup, score.id)).result
    assert scored is not None and scored["values"] == {"mean": Fraction(3, 4)}
    result = (await _row(setup, row.id)).result
    assert result is not None and "values" not in result
    assert [run["id"] for run in result["runs"]] == [R1, R2, R3, R4]
    organised = await _organised(setup, acme, islands)
    assert (organised["mean"], organised["review"], organised["total"]) == (
        Fraction(3, 4),
        None,
        40,
    )
    # The mean is shown after the close, and an entered mark no cell counted
    # from the reveal, read as no mark before it.
    seen = _values(await _grading(setup, session, islands))
    assert set(seen) == {"sample_score", "sample_time", "review", "reviewed"}
    assert (seen["review"], seen["reviewed"]) == (None, None)

    manager = await organiser(setup, acme.fake, 7, ISLANDS, Role.MANAGER)
    await entries.enter(setup, manager, islands.task, await _owner(setup), 1, "review", "6")
    await gradings.rejudge(setup, manager, islands.task)
    await setup.settle()

    # #625: the rejudge runs every step again, the program included.
    [again] = [each for each in await _rows(setup, "grading") if each.attempt == 2]
    assert await _again(setup, acme, again, _reported(0.75)) is GradingStatus.DONE
    organised = await _organised(setup, acme, islands)
    assert (organised["mean"], organised["review"], organised["reviewed"]) == (
        Fraction(3, 4),
        6,
        7,
    )


async def test_a_program_that_fails_is_retried_once_and_then_waits_for_staff(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    _, row = await _ran(setup, acme, islands)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE

    assert await _scored(setup, acme, row.id, _broken) is GradingStatus.DONE
    await setup.settle()
    [failed, retried] = await _rows(setup, "score")
    assert failed.error == BROKEN
    assert (await _row(setup, row.id)).error is None
    assert (retried.attempt, retried.automatic) == (2, True)
    # The retry runs the program alone. Its fault too leaves the grading
    # done, and only the mean waits.
    assert await _scored(setup, acme, row.id, _broken) is GradingStatus.DONE
    await setup.settle()

    assert len(await _rows(setup, "grading")) == 1
    assert (await _row(setup, retried.id)).error == BROKEN
    ended = await _row(setup, row.id)
    assert ended.result is not None
    assert {run["reports"]["score"] for run in ended.result["runs"]} == {0, 1}
    assert (await _organised(setup, acme, islands))["mean"] == "waiting"


async def test_staff_score_a_grading_again_once_its_program_is_fixed_without_grading_it_again(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    _, row = await _ran(setup, acme, islands)
    manager = await organiser(setup, acme.fake, 7, ISLANDS, Role.MANAGER)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    [listed] = await gradings.list_gradings(setup, manager, islands.task)
    assert listed.grading.scored is True
    for _ in range(2):
        await _scored(setup, acme, row.id, _broken)
        await setup.settle()
    assert (await _organised(setup, acme, islands))["mean"] == "waiting"

    again = await gradings.score_again(setup, manager, row.id)
    assert (again.id, again.attempt, again.scored) == (row.id, 1, True)
    [*_, score] = await _rows(setup, "score")
    assert (score.attempt, score.automatic, score.scored_id) == (3, False, row.id)
    assert await _scored(setup, acme, row.id, _reported(0.75)) is GradingStatus.DONE
    assert len(await _rows(setup, "grading")) == 1
    assert (await _organised(setup, acme, islands))["mean"] == Fraction(3, 4)

    # Asked while a score row is still open, that one is stopped.
    await gradings.score_again(setup, manager, row.id)
    await gradings.score_again(setup, manager, row.id)
    statuses = [each.status for each in await _rows(setup, "score")]
    assert statuses[-2] == GradingStatus.CANCELLED and statuses[-1] in UNFINISHED

    # Once graded again, the earlier attempt is not the one to score.
    await setup.settle()
    await _scored(setup, acme, row.id, _reported(0.75))
    await gradings.retry(setup, manager, row.id)
    with pytest.raises(Conflict, match="later attempt"):
        await gradings.score_again(setup, manager, row.id)


async def test_a_grading_with_no_scoring_is_not_scored_again(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _islands(setup, acme, text=REVIEWED, contest=LIVE)
    [save] = await _rows(setup, "save")
    await _step(setup, acme, save.id, "save", "build-compare", _built())
    assert await _report(setup, save.id, "save") is GradingStatus.DONE
    await setup.settle()
    _, row = await _ran(setup, acme, islands)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    manager = await organiser(setup, acme.fake, 7, ISLANDS, Role.MANAGER)
    [listed] = await gradings.list_gradings(setup, manager, islands.task)
    assert listed.grading.scored is False
    with pytest.raises(Conflict, match="no scoring"):
        await gradings.score_again(setup, manager, row.id)


@pytest.mark.parametrize(
    ("program", "why"),
    [
        (_reported(ended="crashed"), "The program of mean ended crashed."),
        (_reported(None), "The program of mean gave no values: mean is missing."),
    ],
)
async def test_a_program_that_gives_no_number_gives_its_value_nothing_and_is_not_retried(
    setup: Setup,
    acme: Acme,
    spring: str,
    clock: FakeClock,
    program: Callable[..., Written],
    why: str,
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    session, row = await _ran(setup, acme, islands)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE

    assert await _scored(setup, acme, row.id, program) is GradingStatus.DONE
    await setup.settle()

    [score] = await _rows(setup, "score")
    assert (score.status, score.error) == (GradingStatus.DONE, None)
    assert score.result == {"values": {}, "missing": {"mean": why}, "error": None}
    assert (await _organised(setup, acme, islands))["mean"] is None
    # Staff are told why beside the blank value; the entrant never is.
    manager = await organiser(setup, acme.fake, 7, ISLANDS, Role.MANAGER)
    seen = await submissions.organised(setup, manager, islands.task, await _owner(setup), 1)
    assert seen.grading is not None
    assert {value.name: value.error for value in seen.grading.run_values}["mean"] == why
    own = await _grading(setup, session, islands)
    assert all(value.error is None for value in own.run_values)


async def test_a_change_to_a_programs_block_scores_again_saying_the_programs_cost(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    _, row = await _ran(setup, acme, islands)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    assert await _scored(setup, acme, row.id, _reported(0.75)) is GradingStatus.DONE

    changed = TEXT.replace("over: {runs: all}}", "over: {runs: all}, time_limit: 3}")
    saved = await _save(setup, acme, islands.task, {"task.yaml": changed.encode()})

    assert saved.effect.runs_again == (
        "Once the save's check passes, 1 submission is scored again, running exec-mean again: "
        "the inputs of the step exec-mean changed.",
        "The program of mean works out this value again for 1 submission, in a container each.",
    )
    [_, save] = await _rows(setup, "save")
    await _step(setup, acme, save.id, "save", "build-compare", _built())
    await _step(setup, acme, save.id, "save", "build-mean", _built())
    assert await _report(setup, save.id, "save") is GradingStatus.DONE
    await setup.settle()
    # Only the program runs again, in a score row of the same grading.
    assert len(await _rows(setup, "grading")) == 1
    [_, rescore] = await _rows(setup, "score")
    assert (rescore.scored_id, rescore.attempt) == (row.id, 2)
    assert rescore.publication_id == save.publication_id and rescore.regrade_id is not None
    assert (await job_ports(setup, islands.task, SCORE_PATH, "exec-mean"))["cpu_time_limit"] == "3"
    assert await _scored(setup, acme, row.id, _reported(0.5)) is GradingStatus.DONE
    assert (await _organised(setup, acme, islands))["mean"] == Fraction(1, 2)


MEANS = LIVE + (
    "leaderboards:\n"
    "  means:\n"
    "    title: Means\n"
    "    columns:\n"
    "      picked: {block: latest, from: {results: islands}}\n"
    "      mean: {block: otherwise, of: [{value: [{column: picked}, mean]}, 0]}\n"
    "    sort: [{mean: desc}]\n"
    "    display: [mean]\n"
)
"""The running contest with a staff leaderboard of islands' latest mean."""


async def test_a_rescore_is_read_with_its_numbers_before_and_after_wherever_a_regrade_is(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme, contest=MEANS)
    _, row = await _ran(setup, acme, islands)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    assert await _scored(setup, acme, row.id, _reported(0.75)) is GradingStatus.DONE
    changed = TEXT.replace("over: {runs: all}}", "over: {runs: all}, time_limit: 3}")
    await _save(setup, acme, islands.task, {"task.yaml": changed.encode()})
    await _taken_over(setup, acme)
    [_, rescore] = await _rows(setup, "score")
    assert rescore.regrade_id is not None
    [running] = await regrades.latest(setup, acme.ada, SPRING)
    assert (running.id, running.total, running.running) == (rescore.regrade_id, 1, True)

    assert await _scored(setup, acme, row.id, _reported(0.5)) is GradingStatus.DONE

    [ended] = await regrades.latest(setup, acme.ada, SPRING)
    assert (ended.total, ended.graded, ended.running) == (1, 1, False)
    [entry] = await regrades.gradings_of(setup, acme.ada, SPRING, rescore.regrade_id)
    assert entry.grading.id == row.id
    summary = await regrades.run_summary(setup, acme.ada, islands.task, rescore.regrade_id)
    assert (summary.total, summary.running, summary.failed) == (1, 0, 0)
    [submission] = summary.changed
    assert submission.grading == row.id
    assert ValueChange("mean", Fraction(3, 4), Fraction(1, 2)) in submission.values
    assert summary.leaderboards is not None
    [leaderboard] = summary.leaderboards
    [line] = leaderboard.rows
    assert [(cell.column, cell.before, cell.after) for cell in line.cells] == [
        ("mean", Fraction(3, 4), Fraction(1, 2))
    ]


async def test_a_value_a_scores_only_save_adds_waits_for_its_score_row(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    _, row = await _ran(setup, acme, islands)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    assert await _scored(setup, acme, row.id, _reported(0.75)) is GradingStatus.DONE
    added = TEXT.replace(
        "    total:\n",
        "    spread: {block: exec, program: programs/mean/, language: python, over: {runs: all}}\n"
        "    total:\n",
    ).replace("values: [st1, st2, total, mean]", "values: [st1, st2, total, mean, spread]")

    await _save(setup, acme, islands.task, {"task.yaml": added.encode()})
    await _taken_over(setup, acme)

    assert len(await _rows(setup, "grading")) == 1
    organised = await _organised(setup, acme, islands)
    assert (organised["mean"], organised["spread"]) == (Fraction(3, 4), "waiting")
    [_, rescore] = await _rows(setup, "score")
    for step in await _to_run(setup, rescore.id, "score"):
        await _step(setup, acme, rescore.id, "score", step, _reported(0.5))
    await _report(setup, rescore.id, "score")
    organised = await _organised(setup, acme, islands)
    assert (organised["mean"], organised["spread"]) == (Fraction(1, 2), Fraction(1, 2))


async def test_a_programs_change_grades_again_while_the_live_publications_regrade_is_owed(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    _, row = await _ran(setup, acme, islands)
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE
    assert await _scored(setup, acme, row.id, _reported(0.75)) is GradingStatus.DONE
    slower = TEXT.replace("  time_limit: 2\n", "  time_limit: 3\n")

    async def lost(*_: object, **__: object) -> None:
        return None

    # The change to how the task grades takes over, but its regrade is lost.
    monkeypatch.setattr(gradings, "regrade", lost)
    await _save(setup, acme, islands.task, {"task.yaml": slower.encode()})
    await _taken_over(setup, acme)
    monkeypatch.undo()
    changed = slower.replace("over: {runs: all}}", "over: {runs: all}, time_limit: 3}")
    saved = await _save(setup, acme, islands.task, {"task.yaml": changed.encode()})
    await _taken_over(setup, acme)

    # Every step runs again, not the program alone.
    assert [each.attempt for each in await _rows(setup, "grading")] == [1, 2]
    assert [each.attempt for each in await _rows(setup, "score")] == [1]
    assert not any("scored again" in line for line in saved.effect.runs_again)


async def test_a_program_folder_with_no_program_yaml_is_refused_at_the_save(
    setup: Setup, acme: Acme, spring: str
) -> None:
    islands = await _checked(setup, acme)

    found = await _saved_as(
        setup,
        acme,
        islands.task,
        {"task.yaml": TEXT.encode(), "programs/mean/program.yaml": None},
    )

    assert not isinstance(found, Published)
    assert _errors(found) == [
        (
            "scoring.values.mean.program",
            "programs/mean/ holds no program.yaml, which declares the one number the program "
            "writes.",
        )
    ]


async def test_a_programs_fault_with_no_retry_by_itself_holds_only_its_value_at_once(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup.settings, "retry_failed", False)
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme, SHOWN)
    await _submit(setup, acme, islands)
    [row] = await _rows(setup, "grading")
    await _step(setup, acme, row.id, "grading", "solution", _batch())
    await _step(setup, acme, row.id, "grading", "compare", _batch(score=True))
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE

    assert await _scored(setup, acme, row.id, _broken) is GradingStatus.DONE
    await setup.settle()
    assert len(await _rows(setup, "grading")) == 1
    assert len(await _rows(setup, "score")) == 1


SHOWN = (
    TEXT.replace("over: {runs: all}}", "over: {runs: sample_tests}}")
    .replace("values: [st1, st2, total, mean]", "values: [st1, st2, total]")
    .replace("review, reviewed]", "review, reviewed, mean]")
)
"""The mean over the samples alone, shown during the contest."""


async def test_a_shown_programs_fault_is_retried_once_then_holds_only_its_value(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme, SHOWN)
    session = await _submit(setup, acme, islands)
    [row] = await _rows(setup, "grading")
    await _step(setup, acme, row.id, "grading", "solution", _batch())
    await _step(setup, acme, row.id, "grading", "compare", _batch(score=True))
    assert await _report(setup, row.id, "grading") is GradingStatus.DONE

    # The platform tries the program again by itself, in a score run alone.
    failing = _broken
    assert await _scored(setup, acme, row.id, failing) is GradingStatus.DONE
    await setup.settle()
    [_, retried] = await _rows(setup, "score")
    assert (retried.attempt, retried.automatic) == (2, True)
    assert await _to_run(setup, retried.id, "score") == ["exec-mean"]
    assert await _scored(setup, acme, row.id, failing) is GradingStatus.DONE
    await setup.settle()
    # The reason is kept for staff; no retry is made of a row that is done.
    assert (await _row(setup, retried.id)).error == BROKEN
    assert len(await _rows(setup, "grading")) == 1

    organised = await _organised(setup, acme, islands)
    assert (organised["mean"], organised["st1"], organised["total"]) == ("waiting", 1, 100)
    seen = _values(await _grading(setup, session, islands))
    assert (seen["mean"], seen["sample_score"]) == ("waiting", 1)

    # A staff retry runs every step again (#625).
    manager = await organiser(setup, acme.fake, 7, ISLANDS, Role.MANAGER)
    await gradings.retry(setup, manager, row.id)
    await setup.settle()
    [*_, again] = await _rows(setup, "grading")
    await _step(setup, acme, again.id, "grading", "solution", _batch())
    await _step(setup, acme, again.id, "grading", "compare", _batch(score=True))
    assert await _report(setup, again.id, "grading") is GradingStatus.DONE
    assert await _scored(setup, acme, again.id, _reported(0.5)) is GradingStatus.DONE
    await setup.settle()
    assert (await _organised(setup, acme, islands))["mean"] == Fraction(1, 2)


async def test_each_check_of_a_save_is_scored_by_a_score_run_before_it_takes_over(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    good = CHECKS.replace("expect: {total: 100}", "expect: {mean: 0.75}")
    files = {"task.yaml": (TEXT + good).encode(), **CHECK_FILES}
    await _save(setup, acme, islands.task, files)
    _, save = await _rows(setup, "save")
    # A check copies no program: each check's numbers come from a score run.
    assert "c1-exec-mean" not in await _to_run(setup, save.id, "save")
    await _checks_run(setup, acme, save.id)
    await _step(setup, acme, save.id, "save", "build-mean", _built())

    assert await _report(setup, save.id, "save") is GradingStatus.RUNNING
    scores = await _rows(setup, "score")
    assert sorted((each.scored_id, each.scored_check) for each in scores) == [
        (save.id, 1),
        (save.id, 2),
        (save.id, 3),
    ]
    [wrong] = [each for each in scores if each.scored_check == 2]
    link = _fake(setup).ci.runs[RunId(str(wrong.run_id))].dispatch.results
    assert link is not None
    runs = json.loads(acme.fake.objects.get(link))["runs"]
    assert {run["reports"]["score"] for run in runs} == {0}
    assert await _scored(setup, acme, save.id, _reported(0.75), 1) is GradingStatus.RUNNING
    assert await _scored(setup, acme, save.id, _reported(0.0), 2) is GradingStatus.RUNNING
    assert await _scored(setup, acme, save.id, _reported(0.5), 3) is GradingStatus.DONE
    await setup.settle()

    ended = await _row(setup, save.id)
    assert ended.result is not None
    assert [check["values"]["mean"] for check in ended.result["checks"]] == [
        Fraction(3, 4),
        0,
        Fraction(1, 2),
    ]
    assert [check["passed"] for check in ended.result["checks"]] == [True, True, True]
    async with setup.unit_of_work() as ctx:
        current = await entrant_view.task(ctx, islands.task)
    assert current is not None and current.publication.id == save.publication_id


async def test_a_save_row_two_sweeps_read_at_once_is_recorded_once(
    setup: Setup,
    acme: Acme,
    spring: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock.set(BEFORE_CLOSE)
    islands = await _checked(setup, acme)
    good = CHECKS.replace("expect: {total: 100}", "expect: {mean: 0.75}")
    await _save(setup, acme, islands.task, {"task.yaml": (TEXT + good).encode(), **CHECK_FILES})
    _, save = await _rows(setup, "save")
    await _checks_run(setup, acme, save.id)
    await _step(setup, acme, save.id, "save", "build-mean", _built())
    _fake(setup).ci.begin(await _run_of(setup, save.id))
    await sweep(setup)
    reading = run_read.read
    raced: list[bool] = []

    async def read_while_another_sweeps(*args: Any) -> Any:
        found = await reading(*args)
        if not raced:
            raced.append(True)
            await sweep(setup)
        return found

    monkeypatch.setattr(run_read, "read", read_while_another_sweeps)

    # The save row stays `running` once read, waiting for its checks'
    # scores, so only its result tells the second read it moved.
    assert await _report(setup, save.id, "save") is GradingStatus.RUNNING
    assert raced
    assert logged(caplog, "gradings.sweep_row_failed") == []
    assert [each.attempt for each in await _rows(setup, "score")] == [1, 1, 1]


async def _scoring_save(setup: Setup, acme: Acme) -> tuple[Islands, Any]:
    """islands saved again with checks that expect a mean, its save row
    waiting for each check's score row."""
    islands = await _checked(setup, acme)
    good = CHECKS.replace("expect: {total: 100}", "expect: {mean: 0.75}")
    await _save(setup, acme, islands.task, {"task.yaml": (TEXT + good).encode(), **CHECK_FILES})
    _, save = await _rows(setup, "save")
    await _checks_run(setup, acme, save.id)
    await _step(setup, acme, save.id, "save", "build-mean", _built())
    return islands, save


async def test_a_save_with_a_faulted_check_starts_no_score_row(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    _, save = await _scoring_save(setup, acme)
    await _step(setup, acme, save.id, "save", "c2-compare", lambda job: {"outputs.json": b"{"})

    assert await _report(setup, save.id, "save") is not GradingStatus.RUNNING
    assert await _rows(setup, "score") == []


async def test_a_later_save_cancels_the_score_rows_of_the_save_it_replaces(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    islands, save = await _scoring_save(setup, acme)
    assert await _report(setup, save.id, "save") is GradingStatus.RUNNING

    await _save(setup, acme, islands.task, {"task.yaml": TEXT.encode()})

    assert (await _row(setup, save.id)).status == GradingStatus.CANCELLED
    scores = await _rows(setup, "score")
    assert {each.status for each in scores} == {GradingStatus.CANCELLED}


async def test_a_score_row_of_a_cancelled_row_is_neither_started_nor_retried(
    setup: Setup, acme: Acme, spring: str, clock: FakeClock
) -> None:
    clock.set(BEFORE_CLOSE)
    _, save = await _scoring_save(setup, acme)
    assert await _report(setup, save.id, "save") is GradingStatus.RUNNING
    # Cancelled as a stop does that found its score rows held elsewhere.
    async with setup.unit_of_work() as ctx:
        held = await gradings.find(ctx, save.id, lock=True)
        assert held is not None
        gradings.finish(ctx, held, GradingStatus.CANCELLED)
        late = await gradings.queue_score(ctx, held, PublicationId(held.publication_id), check=1)
    await setup.settle()

    await _scored(setup, acme, save.id, _broken, 2)
    await setup.settle()

    assert (await _row(setup, late.id)).status == GradingStatus.CANCELLED
    assert (await _row(setup, late.id)).run_id is None
    assert [each.attempt for each in await _rows(setup, "score") if each.scored_check == 2] == [1]

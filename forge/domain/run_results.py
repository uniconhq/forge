"""A task's grading worked out (SIMPLER-CORE.md 9.2, 9.3 and 11.3):
its runs, read from its row, its facts, and its values.

A submission's grading is one row (#647). Its runs are the task's live
publication's, each read by its id from the row's result. A run the row
does not hold **waits** (`SYSTEM_ERROR`) only when it is one of
`waiting`: the runs the row's own plan holds while the row is still to
give them (`scores.run_scored`), so a run a later save added, which the
row's plan does not hold, **never ran** (`NOT_RUN`): its reports are
missing until the regrade that save started gives it. No value shows a
number built on runs that have not run, and none waits on a row whose
plan never held the run.

A run that faulted keeps its `system_error` state, and waits too. Each
run reads the reports of the steps done once beside its own. A run the
row holds that the live publication dropped is kept apart (`dropped`),
for organisers.

The facts (`facts_of`): `seconds_late` and `seconds`
(`forge.domain.release`), and `compiled`, 0 when a step that compiles the
entrant's code (`compilers`) returned `compile_error`, which the row's
`once` steps say, a step done per run's read from the first item of its
batch, else 1. As a run does, `compiled` **waits** while such a step has
no outcome and the row's own plan holds it while the row is still to give
it (`compiling_waiting`), so nothing reads it as 1 before its compile has
run. Nothing here is stored: a value is worked out on every read.

A check's runs are worked out the same way, from what its copies of the
steps got at the save, with `seconds_late` and `seconds` 0, and read
against what it expects (`check_failing`).

Every value is worked out here, one reading an `entered` mark among them;
what an entrant is served of them is `forge.domain.run_showing`'s.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from typing import Any

from forge.domain.blocks.catalogue import ALL
from forge.domain.blocks.evaluate import (
    SYSTEM_ERROR,
    Column,
    Outcome,
    RunResult,
    evaluate,
)
from forge.domain.blocks.numbers import exact, written
from forge.domain.checks import MOST_FAILING
from forge.domain.definitions import Scoring
from forge.domain.release import seconds, seconds_late
from forge.domain.run_plan import COMPILE_ERROR, RunPlan
from forge.domain.run_task import Run, holds

NOT_RUN = "not_run"
"""The state a run reads with when the grading never ran it."""


@dataclass(frozen=True, slots=True)
class RunGrading:
    """A grading's runs as its values and its readers read them: each run
    of the live publication the row holds, as its result has it, by id;
    the ids of those its plan shows during the contest (`early`); every run
    as a fold reads it; what the steps done once reported and returned; the
    `compiled` fact, none while it waits; each run the row holds that the
    live publication no longer has, by id; the number each value's program
    reported, by the value's name; the values whose program waits; and why
    each value whose program ran has no number.
    """

    results: Mapping[str, Mapping[str, Any]]
    early: frozenset[str]
    read: Mapping[str, RunResult]
    once: Mapping[str, Any]
    compiled: int | None
    dropped: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    programs: Mapping[str, Fraction] = field(default_factory=dict)
    programs_waiting: frozenset[str] = frozenset()
    programs_missing: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Worked:
    """A grading and what it works out to: each value's outcome and the
    facts it read."""

    grading: RunGrading
    outcomes: Mapping[str, Outcome]
    facts: Mapping[str, Fraction]


def compilers(plan: RunPlan) -> frozenset[str]:
    """The steps whose `compile_error` makes `compiled` 0 (stage 4 open
    79): those the plan says compile the entrant's code, a workflow's,
    never a value's program's nor a check's copy. A compile error is the
    same for every item of such a step."""
    return frozenset(
        name
        for name, step in plan.steps.items()
        if step.compiled and step.value is None and step.check is None
    )


def run_grading(
    runs: Sequence[Run],
    result: Mapping[str, Any] | None,
    *,
    early: Collection[str] = (),
    waiting: Collection[str],
    compiling: Collection[str],
    programs_waiting: Collection[str] = (),
    compiling_waiting: Collection[str] = (),
) -> RunGrading:
    """The grading of the live publication's `runs` from its row's result,
    none for a row with none; `early` the runs its plan shows during the
    contest; `waiting` the runs that wait when the row does not hold them;
    `compiling` the steps `compiled` reads; `programs_waiting` the values
    whose program the row does not give while it is still to give it; and
    `compiling_waiting` those of `compiling` that wait, the same way, when
    the row does not give their outcome.
    """
    live = {run.id for run in runs}
    held = {str(run["id"]): run for run in (result or {}).get("runs", ())}
    once = (result or {}).get("once") or {}
    reports_once = {**(once.get("reports") or {}), **(once.get("outcomes") or {})}
    read: dict[str, RunResult] = {}
    for run in runs:
        entry = held.get(run.id)
        if entry is None:
            state = SYSTEM_ERROR if run.id in waiting else NOT_RUN
            read[run.id] = RunResult(run.id, state, run.key)
            continue
        reports = {
            **reports_once,
            **(entry.get("reports") or {}),
            **(entry.get("outcomes") or {}),
        }
        read[run.id] = RunResult(run.id, entry.get("state"), run.key, reports)
    programs: dict[str, Fraction] = {}
    for name, number in ((result or {}).get("values") or {}).items():
        found = exact(number)
        if found is not None:
            programs[str(name)] = found
    steps = once.get("steps") or {}
    stopped = any(steps.get(step) == COMPILE_ERROR for step in compiling)
    coming = any(step not in steps for step in compiling_waiting)
    return RunGrading(
        {name: entry for name, entry in held.items() if name in live},
        frozenset(name for name in held if name in live and name in early),
        read,
        once,
        0 if stopped else None if coming else 1,
        {name: entry for name, entry in held.items() if name not in live},
        programs,
        frozenset(name for name in programs_waiting if name not in programs),
        {str(name): str(why) for name, why in ((result or {}).get("missing") or {}).items()},
    )


def facts_of(
    due: datetime | None, start: datetime, at: datetime, compiled: int | None
) -> dict[str, Fraction]:
    """The facts of a submission made `at`, against the row's `due` and the
    contest's `start`, with `compiled`, left out while it waits."""
    return {
        "seconds_late": seconds_late(due, at),
        "seconds": seconds(start, at),
        **({"compiled": Fraction(compiled)} if compiled is not None else {}),
    }


def worked_out(
    scoring: Scoring,
    runs: Sequence[Run],
    grading: RunGrading,
    facts: Mapping[str, Fraction],
    columns: Mapping[str, Column],
    entered: Mapping[str, Fraction] | None = None,
) -> dict[str, Outcome]:
    """Each of the scoring's values over the grading, its groups' runs in
    the task's order, `all` among them, `columns` each report's bounds as
    the live plan gives them, and `entered` the mark entered for each value
    of the submission; a value reading `compiled` waits while it does.
    """
    groups = {ALL: [grading.read[run.id] for run in runs]}
    for name, picked in scoring.groups.items():
        groups[name] = [grading.read[run.id] for run in runs if holds(picked, run.key)]
    return evaluate(
        scoring.values,
        groups,
        facts,
        columns,
        entered=entered,
        programs=grading.programs,
        programs_waiting=grading.programs_waiting,
        facts_waiting=("compiled",) if grading.compiled is None else (),
    )


def check_failing(
    scoring: Scoring,
    runs: Sequence[Run],
    columns: Mapping[str, Column],
    compiling: Collection[str],
    result: Mapping[str, Any],
    expect: Mapping[str, object],
) -> list[str]:
    """What a check's `result` did not get of what it expects, a sentence
    each, at most `MOST_FAILING` and one saying how many more: a value
    whose number or text is not the one expected, worked out from the
    check's runs as a submission's are, with `seconds_late` and `seconds` 0
    (stage 5 section 6 item 9) and `compiled` from the check's own steps
    done once, with why a value's program gave no number when it gave
    none; none when it got all of it."""
    grading = run_grading(runs, result, waiting=(), compiling=compiling)
    assert grading.compiled is not None, "nothing of a check waits"
    facts = {
        "seconds_late": Fraction(0),
        "seconds": Fraction(0),
        "compiled": Fraction(grading.compiled),
    }
    outcomes = worked_out(scoring, runs, grading, facts, columns)
    found: list[str] = []
    for name, raw in expect.items():
        outcome = outcomes.get(name)
        why = f" {grading.programs_missing[name]}" if name in grading.programs_missing else ""
        if isinstance(raw, str):
            if outcome is None or outcome.text is None:
                found.append(f"{name} has no text, where {raw} is expected.{why}")
            elif outcome.text != raw:
                found.append(f"{name} is {outcome.text}, not {raw}.")
            continue
        number = exact(raw)
        assert number is not None, "the save checked what a check expects"
        if outcome is None or outcome.number is None:
            found.append(f"{name} has no number, where {written(number)} is expected.{why}")
        elif outcome.number != number:
            found.append(f"{name} is {written(outcome.number)}, not {written(number)}.")
    if len(found) > MOST_FAILING:
        more = len(found) - MOST_FAILING + 1
        found = [*found[: MOST_FAILING - 1], f"And {more} more like these."]
    return found


__all__ = [
    "NOT_RUN",
    "RunGrading",
    "Worked",
    "check_failing",
    "compilers",
    "facts_of",
    "run_grading",
    "worked_out",
]

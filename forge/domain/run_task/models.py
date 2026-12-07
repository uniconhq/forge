from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from forge.domain.blocks.catalogue import EXEC
from forge.domain.blocks.check import ValuesCheck
from forge.domain.blocks.numbers import Better
from forge.domain.checks import TaskCheck
from forge.domain.definitions import AFTER_RELEASE, ALWAYS, Form, Part, ShowTimes
from forge.domain.primitives import Port
from forge.domain.program_manifest import PROGRAM_FILE
from forge.domain.run_task.show_rules import canonical, listed, picks, results, shown_when
from forge.domain.run_task.task_helpers import (
    _value_words,
)
from forge.domain.types import Type
from forge.domain.yaml_models import Problem, joined


@dataclass(frozen=True, slots=True)
class Run:
    """One run: its id, its key, each value it is given, a `Part` where
    it names the entrant's part, and whether it is early before any
    release.
    """

    id: str
    key: Mapping[str, object]
    early: bool

    @property
    def canonical(self) -> str:
        """The key as one text, the same for the same key in any version."""
        return canonical(self.key)

    @property
    def label(self) -> str:
        """The key in words, "input parts/1.in, route Part 1"."""
        return ", ".join(f"{name} {_value_words(value)}" for name, value in self.key.items())


@dataclass(frozen=True, slots=True)
class EntrantInput:
    """An input the entrant gives: its type, its options on an enum, its form
    details, and how many parts it is given in, none when given once.
    """

    id: str
    type: Type
    options: tuple[str, ...] | None
    form: Form
    parts: int | None = None
    part_details: tuple[tuple[str | None, int], ...] | None = None

    @property
    def offered(self) -> tuple[str, ...]:
        """The options the task offers the entrant: its form's, or else
        all of the enum's."""
        return self.form.options if self.form.options is not None else (self.options or ())


@dataclass(frozen=True, slots=True)
class RunsFile:
    """What a version's check found of its runs, which the next save reads
    back: its runs, its entrant inputs' types and parts, the
    columns self-reported with the entrant inputs that make them so, the
    values that read a self-reported column, directly or through others,
    as the save checked them (`RunTask.self_reported_values`), which a
    result marks;
    and the runs each value listed under `always` or `after_release`
    reads (`RunTask.runs_read`), which a later save may not shrink once
    shown (SIMPLER-CORE.md 16); and of those values, the ones `show`
    lists, which a save that shows another asks about
    (`self_reported_question`).
    """

    runs: tuple[Run, ...]
    entrant: Mapping[str, tuple[Type, int | None]]
    self_reported: Mapping[str, frozenset[str]]
    self_reported_values: frozenset[str] = frozenset()
    reads: Mapping[str, frozenset[str]] = field(default_factory=dict)
    self_reported_shown: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ProgramValue:
    """A value its `exec` block's program works out (SIMPLER-CORE.md 14):
    the value, the folder the program and its `program.yaml` are in, the
    language, the group whose runs it reads, its limits in seconds, none
    when it gives none, and megabytes, and the one number value its
    `program.yaml` declares.
    """

    value: str
    folder: str
    language: str
    group: str
    time_limit: int | Decimal | None
    memory_limit: int | Decimal
    report: str
    better: Better

    @property
    def manifest(self) -> str:
        return f"{self.folder}{PROGRAM_FILE}"


@dataclass(frozen=True, slots=True)
class RunTask:
    """A task as its save checked it: its runs in order, each group's
    runs by id, `all` among them, what each value reads, `show`, the
    entrant's inputs, the settings the task gives once, the columns
    self-reported with the entrant inputs that make them so, the id of
    every key it has had, each step's outputs a manifest the task gives
    declares (`_Binder.manifest_outputs`), each value's program, its
    checks (`forge.domain.checks`), and whether the entrant's code runs in
    the same box as a program given the organiser's manifest
    (`shared_box`).
    """

    runs: tuple[Run, ...]
    groups: Mapping[str, tuple[str, ...]]
    values: ValuesCheck
    show: ShowTimes
    entrant: Mapping[str, EntrantInput]
    settings: Mapping[str, object]
    self_reported: Mapping[str, frozenset[str]]
    ids: Mapping[str, str] = field(default_factory=dict)
    manifest_outputs: Mapping[str, Mapping[str, Port]] = field(default_factory=dict)
    programs: Mapping[str, ProgramValue] = field(default_factory=dict)
    checks: tuple[TaskCheck, ...] = ()
    shared_box: bool = False

    @property
    def columns(self) -> frozenset[str]:
        """The inputs set for each run, each a run's own input `show`
        may show among a run's fields, the entrant's given in parts not
        among them."""
        if not self.runs:
            return frozenset()
        return frozenset(
            name for name, value in self.runs[0].key.items() if not isinstance(value, Part)
        )

    def during(self, *, released: bool = False) -> tuple[str, ...]:
        """The moments of `show` during the contest: `always`, and
        `after_release` once the task's results are released.
        """
        return (ALWAYS, AFTER_RELEASE) if released else (ALWAYS,)

    def early(self, *, released: bool = False) -> frozenset[str]:
        """The ids of the early runs: those whose results a run entry shows
        during the contest, and those a value shown then reads, directly or
        through others. A run entry showing only the runs' inputs makes none early.
        """
        moments = self.during(released=released)
        groups: set[str] = set()
        for of, fields in picks(self.show, moments).items():
            if results(of, fields, self.columns):
                groups.add(of)
        for name in listed(self.show, "values", moments):
            if name in self.values.reads:
                groups |= self.values.through(name).groups
        return frozenset(run for group in groups for run in self.groups.get(group, ()))

    def self_reported_values(self) -> frozenset[str]:
        """The values that read a self-reported column, directly or through
        other values, a program reading their runs whole among them.
        """
        return frozenset(
            name
            for name in self.values.reads
            if any(column in self.self_reported for _, column in self.values.through(name).columns)
            or (EXEC in self.values.through(name).blocks and bool(self.self_reported))
        )

    def runs_of(self, name: str) -> frozenset[str] | None:
        """The ids of the runs a group holds or a value reads, directly or
        through others, none for a name that is neither.
        """
        if name in self.groups:
            return frozenset(self.groups[name])
        if name in self.values.reads:
            through = self.values.through(name).groups
            return frozenset(run for group in through for run in self.groups.get(group, ()))
        return None

    def release_notes(self) -> list[str]:
        """For each run entry shown at another moment than `after_release`
        that shows the results of runs a value shown `after_release` reads,
        that those runs show before a release does.
        """
        shown = {
            of: frozenset(moment for each in fields.values() for moment in each)
            for of, fields in picks(self.show).items()
            if results(of, fields, self.columns)
        }
        found: list[str] = []
        for name in self.show.after_release.values:
            read = self.runs_of(name)
            if not read:
                continue
            for of, moments in shown.items():
                sooner = moments - {AFTER_RELEASE}
                runs = self.groups.get(of, ())
                if sooner and read & set(runs):
                    found.append(
                        f"{of}, shown {shown_when(sooner)}, holds runs {name} reads, so "
                        f"entrants see those runs before a release shows {name}."
                    )
        return found

    def runs_read(self) -> dict[str, frozenset[str]]:
        """The runs each value shown `always` or `after_release` reads, the
        values a release may show during the contest.
        """
        found: dict[str, frozenset[str]] = {}
        for entry in listed(self.show, "values", self.during(released=True)):
            runs = self.runs_of(entry)
            if runs is not None:
                found[entry] = runs
        return found

    def self_reported_shown(self) -> frozenset[str]:
        """The values reading a self-reported column that `show` lists, at
        any moment."""
        shown = listed(self.show, "values")
        return frozenset(name for name in self.self_reported_values() if name in shown)

    def runs_file(self) -> RunsFile:
        early = self.early()
        return RunsFile(
            tuple(Run(run.id, run.key, run.id in early) for run in self.runs),
            {name: (each.type, each.parts) for name, each in self.entrant.items()},
            self.self_reported,
            self.self_reported_values(),
            self.runs_read(),
            self.self_reported_shown(),
        )


@dataclass(frozen=True, slots=True)
class RunTaskCheck:
    """Every problem a task is refused for, each at its path in
    `task.yaml`, and the task as checked when there is none. There is
    always one or the other: a task whenever no problem is found.
    """

    problems: list[Problem]
    task: RunTask | None


def self_reported_question(task: RunTask, previous: RunsFile | None) -> str | None:
    """What a save asks before it publishes `task` when a column the entrant
    could set is new, or set through other inputs than under `previous`, the
    latest publication's runs file (#504), or when a value reading such a
    column is new or newly listed in `show` (stage 4 open 74), so it asks
    once per version that changes one; none otherwise. When the entrant's
    code shares a box with the organiser's files, it says so too.
    """
    then = previous.self_reported if previous is not None else {}
    moved = sorted(name for name, inputs in task.self_reported.items() if then.get(name) != inputs)
    values = sorted(task.self_reported_values())
    if previous is not None and not moved:
        fresh = sorted(
            (task.self_reported_values() - previous.self_reported_values)
            | (task.self_reported_shown() - previous.self_reported_shown)
        )
        if not fresh:
            return None
        columns = sorted(task.self_reported)
        inputs = sorted({each for name in columns for each in task.self_reported[name]})
        one = len(fresh) == 1
        return (
            f"{joined(fresh)} {'reads' if one else 'read'} {joined(columns)}, which what "
            f"the entrant gives as {joined(inputs)} could set, and {'is' if one else 'are'} "
            f"new or newly shown, so {'it is' if one else 'they are'} self-reported: entrants "
            f"could give themselves any result there.{_shared(task)} Confirm the task means it."
        )
    if not moved:
        return None
    inputs = sorted({each for name in moved for each in task.self_reported[name]})
    one = len(moved) == 1
    said = (
        f"What the entrant gives as {joined(inputs)} could set {joined(moved)}, so "
        f"{'it is' if one else 'they are'} self-reported"
    )
    if values:
        said += (
            f", as {'is' if len(values) == 1 else 'are'} {joined(values)}, reading "
            f"{'it' if one else 'them'}"
        )
    return (
        f"{said}: entrants could give themselves any result there.{_shared(task)} Confirm the "
        "task means it."
    )


def _shared(task: RunTask) -> str:
    if not task.shared_box:
        return ""
    return (
        " The entrant's code runs in the same box as the organiser's files, so it can read "
        "them and change the results."
    )

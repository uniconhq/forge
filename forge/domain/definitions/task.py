from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any

from pydantic import Field, model_validator

from forge.domain.definitions.basics import Count, Seconds
from forge.domain.environment import Environment
from forge.domain.workflow_definition import Options, Ref
from forge.domain.yaml_models import Line, Model, Number, Problems, Size, parse_size


class Rate(Model):
    """At most `count` submissions in any window of `per` seconds."""

    count: Count
    per: Seconds

    @property
    def window(self) -> timedelta:
        return timedelta(seconds=self.per)


DEFAULT_SUBMISSIONS = 50
DEFAULT_RATE = Rate(count=1, per=30)


class Submissions(Model):
    """What a submit is counted against: at most `max` submissions, 50 by
    default, and at most one every 30 seconds unless `rate` says otherwise.
    """

    max: Count = DEFAULT_SUBMISSIONS
    rate: Rate = DEFAULT_RATE


DEFAULT_MAX_SIZE = parse_size("10MB")
FILE_CEILING = parse_size("2GB")
"""The most any one file input may total, whatever a task allows. It is the
forge's own limit on an object in its large-file store (Forgejo: `[server]
LFS_MAX_FILE_SIZE`), which refuses a larger one itself, so a task allowing
more would only promise what the forge then takes back."""
SUBMISSION_CEILING = parse_size("2GB")
"""The most any submission may be, whatever a task allows. No submission
passes through the platform's memory any more, so what this bounds is the
disk one person's submissions take in the store every contest shares; it is
also what the open-upload allowance is counted against (`domain.uploads`).
Raising it costs disk and nothing else."""


class Form(Model):
    """The form details of an input the contestant gives, all optional: its
    label; a default for text, a number, true or false and an enum; the
    least and the most a number may be; the options an enum offers; the
    most a file or folder input's files may total; and the parts it is
    given in, which each test names by number.
    """

    label: Line | None = None
    default: Any = None
    min: Number | None = None
    max: Number | None = None
    options: Options | None = None
    max_size: Size | None = None
    parts: list[PartForm] | None = Field(default=None, min_length=1)


ENTRANT = "entrant"
"""What makes an input the entrant's in a task's `inputs`, alone or as
the key of its form details."""

TITLE_MOST = 60


def _row_value_problem(value: object) -> str | None:
    if isinstance(value, dict) and "secret" in value:
        return "A secret is given once, in inputs, never in a test, so a run's key never shows it."
    if value is None or isinstance(value, list | dict):
        return (
            "Give text, a number, true or false, a file or folder in the task, or a part's "
            "number, not a list, a set of settings or nothing."
        )
    return None


@dataclass(frozen=True, slots=True)
class Part:
    """An entrant input's value in a test: the number of its part, from 1."""

    number: int

    def __str__(self) -> str:
        return f"Part {self.number}"


class PartForm(Model):
    """One part an entrant input is given in: its label on the submit form
    and the most its files may total, the input's own when it gives none.
    """

    title: Line | None = None
    max_size: Size | None = None

    @model_validator(mode="after")
    def _check(self) -> PartForm:
        if self.title is not None and len(self.title) > TITLE_MOST:
            raise ValueError("A title is at most 60 characters. Make it shorter.")
        return self


Name = Annotated[str, Field(min_length=1)]

ALWAYS = "always"
AFTER_DEADLINE = "after_deadline"
AFTER_RELEASE = "after_release"
MOMENTS = (ALWAYS, AFTER_DEADLINE, AFTER_RELEASE)
"""The moments of a task's `show`, in the order it is written: as soon as
a grading ends, once the task has closed for everyone, and while its
results are released. The two later ones are not ordered against each
other, since a release may come before the deadline."""


class ShownRuns(Model):
    """One entry of a moment's `runs`: the runs it picks, `of` a group, `all`
    or `first_not_passed`, and the `fields` it shows of each, each a run's
    own input (a column of `tests`) or one of its outputs, by its name.
    """

    of: Name
    fields: list[Name] = Field(min_length=1)


class Shown(Model):
    """What one moment of a task's `show` shows (SIMPLER-CORE.md 9.4): its
    values by name, its settings (`inputs`), what its steps done once give
    (`outputs`, `compiled` among them), and the runs it picks, each with the
    fields it shows. Nothing is shown unless it is named here.
    """

    values: list[Name] = Field(default_factory=list)
    inputs: list[Name] = Field(default_factory=list)
    outputs: list[Name] = Field(default_factory=list)
    runs: list[ShownRuns] = Field(default_factory=list)

    @property
    def empty(self) -> bool:
        """Whether it shows nothing."""
        return not (self.values or self.inputs or self.outputs or self.runs)


class ShowTimes(Model):
    """A task's `show` (SIMPLER-CORE.md 9.4): what entrants see `always`, as
    soon as a grading ends and, for inputs, whenever the statement is
    visible; `after_deadline`, once the task has closed for everyone; and
    `after_release`, while staff have released the task's results. Each
    moment shows its own list once it has come, so an entrant sees the
    lists of every moment that has.
    """

    always: Shown = Shown()
    after_deadline: Shown = Shown()
    after_release: Shown = Shown()

    def moments(self) -> dict[str, Shown]:
        """Each moment's list, in the order of `MOMENTS`."""
        return {
            ALWAYS: self.always,
            AFTER_DEADLINE: self.after_deadline,
            AFTER_RELEASE: self.after_release,
        }


class Scoring(Model):
    """A task's `scoring` (SIMPLER-CORE.md 9): its groups of runs, each
    picked by the values its tests give; its values, each a tree of blocks
    (`forge.domain.blocks`); and what entrants see when. What each reads is
    checked against the task's runs and the workflow's columns at the save
    (`forge.domain.run_task`).
    """

    groups: dict[str, dict[str, Any]] = Field(default_factory=dict)
    values: dict[str, Any] = Field(default_factory=dict)
    show: ShowTimes = ShowTimes()


class Check(Model):
    """One of a task's `checks` (SIMPLER-CORE.md 9.6): a made-up
    submission, `submit`, giving each entrant input by its name, a task
    path for a file or folder, a list of them in part order for one given
    in parts, a value otherwise; and what it must get, `expect`: a
    `verdict` every run must get, a number or text for each value named, or both.
    What each names is checked against the task at its save
    (`forge.domain.checks`).
    """

    submit: dict[str, Any] = Field(default_factory=dict)
    expect: dict[str, Any] = Field(min_length=1)


class TaskDefinition(Model):
    """A task request (SIMPLER-CORE.md 8 and 9): the workflow it runs, once
    per test, each test a mapping of the inputs that change from run to run
    to their values; the inputs it gives that workflow once or makes the
    entrant's; its `scoring`, which every task has; and the `checks` graded
    at its save. `inputs` defaults to none, and `submissions` to 50 at one
    every 30 seconds.
    """

    name: Line
    workflow: Ref
    environment: Environment | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    tests: list[dict[str, Any]] = Field(default_factory=list)
    scoring: Scoring
    checks: list[Check] = Field(default_factory=list)
    submissions: Submissions = Submissions()

    @model_validator(mode="after")
    def _check_tests(self) -> TaskDefinition:
        problems = Problems()
        columns = self.columns
        for index, row in enumerate(self.tests):
            for name in columns:
                if name not in row:
                    problems.add(
                        ("tests", index),
                        f"This test gives no value for {name}, and every test gives the same "
                        "inputs.",
                    )
            for name, value in row.items():
                if (problem := _row_value_problem(value)) is not None:
                    problems.add(("tests", index, name), problem)
        problems.raise_any()
        return self

    @property
    def columns(self) -> list[str]:
        """The inputs the tests give, in the order they are first given."""
        return list(dict.fromkeys(name for row in self.tests for name in row))

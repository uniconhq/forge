"""A workflow as its request defines it (SIMPLER-CORE.md 7,
`RunWorkflow`): the inputs one run takes, the steps it runs in order, and
the outputs it gives beside the verdict every run has. It describes one
run: the task says who gives each input and what its tests give. Its `outputs`
add only a title and a unit, since what a number means is the primitive's
or the program's that made it. A number or a text output is a column of
the run; a file output is not. The request has no name and no version: the
repo is the name and the tag the version. A reference to a workflow or a
primitive is `owner/name@version`, and is the one way a task or a step
names one.

What this module checks needs nothing but the request: ids and names unique and
well formed, and each declaration's keys fitting its type. What needs the
primitives its steps use, every port, type and reference, is the run
workflow's check (`forge.domain.run_workflow`).

A value in a step's `with` or in the outputs may be or hold a reference,
`${{ inputs.<id> }}`, `${{ steps.<id>.<output> }}`,
`${{ steps.<id>.<program>.<output> }}` for one program of a programs-form
step, or `${{ workflow.<path> }}`, one of the workflow's own files, a
trailing `/` naming a folder; `references` finds them in a string.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, PlainValidator, field_validator, model_validator
from pydantic_core import PydanticCustomError

from forge.domain.content import in_ci_folder, path_problem
from forge.domain.errors import InvalidName
from forge.domain.names import validate_name
from forge.domain.types import VALUE_TYPES, Type, declared
from forge.domain.yaml_models import (
    Line,
    Model,
    Path,
    Problem,
    Problems,
    Text,
    already_listed,
    fail,
    name_rule,
    validate,
)

VALUES_FILE = "values.yaml"


def forge_writes(path: str) -> bool:
    """Whether forge writes the workflow's file or folder at `path`: its
    values file, or anything in the CI's folders. No person changes one,
    and no step reads one."""
    return path == VALUES_FILE or in_ci_folder(path)


def _workflow_path_problem(path: str) -> str | None:
    problem = path_problem(path, folder=None, of="workflow")
    if problem is None and forge_writes(path):
        return f"Unicon writes {path} itself, so no step can read it."
    return problem


VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERSION_MAX = 40
NEW_VERSION = re.compile(r"^v([1-9][0-9]*)$")
"""The name a version is made under: `v` and a whole number from 1, with no
leading zero. A tag already at the forge under another name is still read
by the wider `VERSION`, and is never newer than a numbered one."""
HANDLE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
REPORT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
"""A report's or a run input's name, a column of the run, and a report's in a
`program.yaml`, as `exec` takes it on either form: one rule for both."""
RESERVED_NAMES = ("outcome", "points", "penalty")
RUN_NAMES = ("verdict", "passed")
"""What Unicon gives every run itself: its verdict, and `passed`, 1 when the
verdict is `accepted`, else 0 (SIMPLER-CORE.md 7.3). A workflow names no
input or output with one, nor with one of `RESERVED_NAMES`."""
FORGE_INPUTS = ("workflow_sha", "prefix", "run", "environment", "results")
"""The inputs forge passes or dispatches itself (6.2, 6.3). A workflow input
of one of these names would be given forge's value, or overridden by a
dispatch input of the same name (Forgejo issue #12997)."""
TASK_FOLDERS = ("tests", "public")
"""A task's folders with a meaning of their own. An input's files are kept in
a folder of its name, so no input takes one of these."""
TEXT_OUTPUTS = ("label", "message")
"""The texts a run's steps may give to be shown with its verdict."""
MAX_USES = 32
"""The most distinct `use:` references one definition holds; each costs a
read at every check."""

_REF_EXAMPLE = "such as unicon/classic@v6"


@dataclass(frozen=True, slots=True)
class WorkflowRef:
    """A workflow or a primitive at one version: `owner/name@version`. The
    owner and the name follow the name rules; the version is a tag, letters,
    digits, dots, hyphens and underscores.
    """

    owner: str
    name: str
    version: str

    def __str__(self) -> str:
        return f"{self.owner}/{self.name}@{self.version}"


def _validate_version(version: str) -> str:
    if not VERSION.match(version) or len(version) > VERSION_MAX:
        raise InvalidName(
            f"{version!r} cannot be used as a version. A version is at most {VERSION_MAX} "
            "letters, digits, dots, hyphens and underscores."
        )
    return version


def validate_version(version: str) -> str:
    """`version` when a version may be made under it, `v` and a whole number
    from 1; `InvalidName` saying why not.
    """
    if not NEW_VERSION.match(version) or len(version) > VERSION_MAX:
        raise InvalidName(
            f"{version!r} cannot be used as a version. Name a version v and a whole number "
            "from 1, with no leading zero, such as v1, v2 or v10."
        )
    return version


def version_number(version: str) -> int | None:
    """The number of a version named `v` and a whole number, or none for a
    tag under any other name.
    """
    found = NEW_VERSION.match(version)
    return int(found.group(1)) if found is not None else None


def _owner_and_name(text: str) -> tuple[str, str]:
    owner, slash, name = text.partition("/")
    if not slash:
        raise InvalidName(f"{text!r} must give an owner and a name, such as unicon/classic.")
    return validate_name(owner), validate_name(name)


def parse_workflow_ref(text: str) -> WorkflowRef:
    """`owner/name@version` as a `WorkflowRef`. Raises `InvalidName` naming
    what is wrong.
    """
    head, at, version = text.partition("@")
    if not at or not version:
        raise InvalidName(f"{text!r} must end in @ and a version, {_REF_EXAMPLE}.")
    owner, name = _owner_and_name(head)
    return WorkflowRef(owner, name, _validate_version(version))


def _ref(value: object) -> WorkflowRef:
    if isinstance(value, WorkflowRef):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Give an owner, a name and a version, {_REF_EXAMPLE}.")
    try:
        return parse_workflow_ref(value.strip())
    except InvalidName as error:
        raise ValueError(error.detail) from None


Ref = Annotated[WorkflowRef, PlainValidator(_ref)]
"""A reference written as `owner/name@version`."""

Flag = Annotated[bool, Field(strict=True)]


def _value_type(value: object) -> Type:
    try:
        found = Type(value) if isinstance(value, str) else None
    except ValueError:
        found = None
    if found is None or found not in VALUE_TYPES:
        raise ValueError(f"This must be one of {', '.join(VALUE_TYPES)}.")
    return found


ValueType = Annotated[Type, PlainValidator(_value_type)]


def _options(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        raise PydanticCustomError("list_type", "This must be a list.")
    if not value:
        raise ValueError("Give at least one option.")
    found: list[str] = []
    for option in value:
        if not isinstance(option, str) or not option.strip() or "\n" in option:
            raise ValueError("Each option must be one line of text.")
        if option in found:
            raise ValueError(already_listed(option))
        found.append(option)
    return tuple(found)


Options = Annotated[tuple[str, ...], PlainValidator(_options)]
"""A non-empty list of distinct one-line options."""


def _handle(value: object) -> str:
    if not isinstance(value, str) or not HANDLE.match(value):
        raise ValueError(name_rule(value, 40))
    return value


_LIST_OPTIONS = "List the options to choose from."
_ONLY_ENUM = "Only an enum has options. Remove them."


def reserved_message(name: str) -> str:
    """Why a value cannot be called `name`, one of `RESERVED_NAMES` or
    `RUN_NAMES`.
    """
    if name in RUN_NAMES:
        return (
            f"{name} is a name Unicon uses itself, for what it gives every run. Report this "
            "value under another name."
        )
    return (
        f"{name} is a name Unicon uses itself, for what a leaderboard ranks. Report this "
        "value under another name."
    )


@dataclass(frozen=True, slots=True)
class Reference:
    """One `${{ ... }}`: `inputs.<id>`, `steps.<id>.<output>`, or
    `workflow.<path>`, the path its `name`. A programs-form step's output
    for one program, `steps.<id>.<program>.<output>`, names that `program`
    too.
    """

    kind: Literal["inputs", "steps", "workflow"]
    name: str
    output: str | None = None
    program: str | None = None
    # 0 reads the outer workflow. 1 onwards reads the inner workflow that pin was given.
    pin: int = 0

    @property
    def port(self) -> str | None:
        """The output's name as the step gives it: `<program>.<output>` for
        one program's output, the output's own name otherwise.
        """
        if self.program is not None:
            return f"{self.program}.{self.output}"
        return self.output

    def __str__(self) -> str:
        tail = f".{self.port}" if self.port is not None else ""
        kind = f"workflow@{self.pin}" if self.kind == "workflow" and self.pin else self.kind
        return f"${{{{ {kind}.{self.name}{tail} }}}}"


_WHOLE = re.compile(r"^\s*\$\{\{\s*([^{}]*?)\s*\}\}\s*$")


class BadReference(ValueError):
    """A `${{ }}` that is not one of the references a workflow makes."""


def _step_id(step: str, *, flat: bool) -> bool:
    """A written reference names a step by its id. A flat workflow's step id
    is a path, so only that reading checks `FLAT_STEP_ID`. Imported here, not
    at load, because `plan_basics` is built on this module.
    """
    if not flat:
        return True
    from forge.domain.plan_basics import FLAT_STEP_ID

    return re.fullmatch(FLAT_STEP_ID, step) is not None


def parse_reference(expression: str, *, flat: bool = False) -> Reference:
    """The reference inside `${{ ... }}`. `flat` reads a workflow expanded
    into primitive steps: a step id may be a path, and
    `workflow@<k>.<path>` names pin k. `BadReference` saying what a
    reference may be.
    """
    head, dot, path = expression.partition(".")
    if flat and head.startswith("workflow@") and dot:
        number = head.removeprefix("workflow@")
        if number.isdigit() and int(number) >= 1 and path:
            problem = _workflow_path_problem(path)
            if problem is not None:
                raise BadReference(f"Unicon cannot read ${{{{ {expression} }}}}. {problem}")
            return Reference("workflow", path, pin=int(number))
    if head == "workflow" and dot:
        problem = _workflow_path_problem(path)
        if problem is not None:
            raise BadReference(f"Unicon cannot read ${{{{ {expression} }}}}. {problem}")
        return Reference("workflow", path)
    parts = expression.split(".")
    match parts:
        case ["inputs", name] if name:
            return Reference("inputs", name)
        case ["steps", step, output] if step and output and _step_id(step, flat=flat):
            return Reference("steps", step, output)
        case ["steps", step, program, output] if (
            step and program and output and _step_id(step, flat=flat)
        ):
            return Reference("steps", step, output, program)
    raise BadReference(
        f"Unicon cannot read ${{{{ {expression} }}}}. Write ${{{{ inputs.<id> }}}}, "
        "${{ steps.<id>.<output> }}, ${{ steps.<id>.<program>.<output> }} or "
        "${{ workflow.<path> }}."
    )


REFERENCE_ALONE = (
    "A ${{ }} reference is given by itself, such as ${{ inputs.code }}, never inside other text."
)
"""Why text holding `${{` is refused unless it is one whole reference: a
value reaches a step whole, never written into text (Decision 22)."""


def whole_reference(text: str, *, flat: bool = False) -> Reference | None:
    """The reference `text` is exactly, or none when it is anything else.
    `BadReference` for a `${{ }}` that is not a reference.
    """
    found = _WHOLE.match(text)
    return parse_reference(found.group(1), flat=flat) if found is not None else None


def typed_code(value: object, *, references: bool, at: Path = ()) -> list[Problem]:
    """Each text in `value` that holds `${{`, refused at every save, a
    draft's too, since Forgejo would read it as code (Decision 22). With
    `references`, a whole reference is not refused: a workflow's step reads
    one as a pointer."""
    if isinstance(value, dict):
        return [
            found
            for key, each in value.items()
            for found in typed_code(each, references=references, at=(*at, key))
        ]
    if isinstance(value, list):
        return [
            found
            for index, each in enumerate(value)
            for found in typed_code(each, references=references, at=(*at, index))
        ]
    if not isinstance(value, str) or "${{" not in value:
        return []
    if not references:
        return [Problem(path=at, message="A value can't hold ${{, which Forgejo reads as code.")]
    try:
        whole = whole_reference(value)
    except BadReference as bad:
        return [Problem(path=at, message=str(bad))]
    return [] if whole is not None else [Problem(path=at, message=REFERENCE_ALONE)]


class RunInput(Model):
    """One input of a workflow (SIMPLER-CORE.md 7.1): its type, `options`
    on an enum, `optional` on an input a task may leave out, and the task
    form's `title`, `help` and `unit`. Who gives it, and whether the tests give it,
    are the task's.
    """

    type: ValueType
    options: Options | None = None
    optional: Flag = False
    title: Line | None = None
    help: Line | None = None
    unit: Line | None = None

    @model_validator(mode="after")
    def _check(self) -> RunInput:
        problems = Problems()
        if self.type is Type.ENUM and self.options is None:
            problems.add(("options",), _LIST_OPTIONS)
        if self.type is not Type.ENUM and self.options is not None:
            problems.add(("options",), _ONLY_ENUM)
        problems.raise_any()
        return self


class RunStep(Model):
    """One step of a workflow: the primitive it uses and what each of
    its ports is given. A `named_files` port takes a mapping of names to
    files, a `programs` port a mapping of program names to each program's
    ports, and a `links` port a list of `"<from> -> <to>"`.
    """

    id: Annotated[str, PlainValidator(_handle)]
    use: Ref
    with_: dict[str, Any] = Field(default_factory=dict, alias="with")


class RunOutput(Model):
    """An output with the words a page names it by: `from` the step output it
    reads, its `title`, and its `unit`, on a number only. Which way is
    better and its bounds are the primitive's or the program's that made
    the number, never the output's.
    """

    from_: str = Field(alias="from")
    title: Line | None = None
    unit: Line | None = None


RunDeclared = Annotated[RunInput, BeforeValidator(declared)]


def _run_output(value: object) -> str | RunOutput:
    if isinstance(value, dict):
        return RunOutput.model_validate(value)
    if not isinstance(value, str):
        raise ValueError(
            "Give the step output this gives, as ${{ steps.<id>.<output> }}, or that "
            "output with the words a page names it by: from, title and unit."
        )
    return value


_RunOutputEntry = Annotated[str | RunOutput, PlainValidator(_run_output)]

PIPELINE_STEPS = ("fetch",)
"""The names of the jobs Unicon adds beside the workflow's own, which a run
workflow's step ids may not take, since a step's job and its artifact are
named by its id: `fetch`, whose artifact holds the runs file a value's
program reads."""
SELF_REPORTED = "self_reported"
"""The port a primitive is told on that the program it runs given a manifest
runs the entrant's code, which Unicon sets from the task, never a workflow."""
SELF_REPORTED_GIVEN = (
    "Unicon gives this itself, from which inputs the task makes the entrant's, once the "
    "organiser confirms the reports as self-reported. Remove it."
)


class RunWorkflow(Model):
    """A workflow request: what it does in a `description` for the pages that
    show it, one run's inputs, its steps, at least one, and the outputs it
    gives beside the `verdict` and `passed` every run has. Output names and
    input names are one set of columns. A number or a text output is a
    column; a file output is not, and a box may still wire it on.
    """

    description: Text | None = None
    inputs: dict[str, RunDeclared] = Field(default_factory=dict)
    steps: tuple[RunStep, ...]
    outputs: dict[str, _RunOutputEntry] = Field(default_factory=dict)

    @field_validator("steps")
    @classmethod
    def _steps(cls, steps: tuple[RunStep, ...]) -> tuple[RunStep, ...]:
        if not steps:
            fail([((), "A workflow needs at least one step. Add one from the tray.")])
        return steps

    @model_validator(mode="after")
    def _check(self) -> RunWorkflow:
        problems = Problems()
        for key in self.inputs:
            if not REPORT_NAME.fullmatch(key):
                problems.add(
                    ("inputs", key),
                    "An input's name may use at most 64 lower case letters, digits and "
                    "underscores (_), starting with a letter, since a formula names it as a "
                    "column of the run.",
                )
            elif key in RESERVED_NAMES or key in RUN_NAMES:
                problems.add(("inputs", key), reserved_message(key))
            elif key in FORGE_INPUTS:
                problems.add(
                    ("inputs", key),
                    f"{key} is a name Unicon passes to every workflow itself. Name the input "
                    "otherwise.",
                )
            elif key in TASK_FOLDERS:
                problems.add(
                    ("inputs", key),
                    f"{key}/ is a folder of every task with a meaning of its own, and an "
                    "input's files are kept in a folder of its name. Name the input otherwise.",
                )
        problems.duplicates([step.id for step in self.steps], ("steps",))
        if len({str(step.use) for step in self.steps}) > MAX_USES:
            problems.add(
                ("steps",),
                f"A workflow can use at most {MAX_USES} different primitive versions. Use fewer.",
            )
        for index, step in enumerate(self.steps):
            if step.id in PIPELINE_STEPS:
                problems.add(
                    ("steps", index, "id"),
                    f"{step.id} is the name of a step Unicon adds to a grading beside the "
                    "workflow's own, so a workflow step cannot take it. Choose another id.",
                )
            if SELF_REPORTED in step.with_:
                problems.add(("steps", index, "with", SELF_REPORTED), SELF_REPORTED_GIVEN)
        for name in self.outputs:
            at = ("outputs", name)
            if not REPORT_NAME.fullmatch(name):
                problems.add(
                    at,
                    "An output's name may use at most 64 lower case letters, digits and "
                    "underscores (_), starting with a letter.",
                )
            elif name in RESERVED_NAMES or name in RUN_NAMES:
                problems.add(at, reserved_message(name))
            elif name in self.inputs:
                problems.add(
                    at,
                    f"{name} is an input of the workflow, and an output and an input are columns "
                    "of the same run. Give this under another name.",
                )
        problems.raise_any()
        return self


WORKFLOW_WHAT = "the workflow"


def run_workflow_of(request: Mapping[str, Any]) -> RunWorkflow:
    """The workflow request (6.7). Raises `InvalidDefinition` listing every
    problem with its path.
    """
    return validate(RunWorkflow, WORKFLOW_WHAT, dict(request), ())


__all__ = [
    "FORGE_INPUTS",
    "REFERENCE_ALONE",
    "RESERVED_NAMES",
    "RUN_NAMES",
    "SELF_REPORTED",
    "SELF_REPORTED_GIVEN",
    "BadReference",
    "Reference",
    "RunInput",
    "RunOutput",
    "RunStep",
    "RunWorkflow",
    "WorkflowRef",
    "parse_reference",
    "parse_workflow_ref",
    "reserved_message",
    "run_workflow_of",
    "typed_code",
    "validate_version",
    "version_number",
    "whole_reference",
]

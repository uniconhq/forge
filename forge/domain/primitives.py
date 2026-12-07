"""A primitive's declaration, its `primitive.yaml` (the runner's
`primitive.schema.json`, version 6): the contract version it speaks, 6,
the command the step runs, and its forms, the ways to use it, each with
the container's five limits for one item, the limits it raises from its
inputs, and its input and output ports. exec is the one primitive, and
forge holds the declaration of the exec it ships with
(`exec_declaration`). The planner reads it
for every step that uses exec and copies what the plan needs of it into
each step.

`limits_from` raises a limit from inputs, so the container never dies
before the primitive's own per-run limit does: `{time_ms: [{input:
cpu_time_limit, scale: 1000, add: 2000}]}` makes the step's `time_ms` at
least `cpu_time_limit * 1000 + 2000`. A source with `values` reads an enum
input, the number each option stands for: `{memory_mb: [{input: language,
values: {c: 512, kotlin: 1536}, add: 64}]}`. Each limit lists its sources,
and the largest of those whose input is given wins.

Every `file` or `folder` input port says `runs: true` or `runs: false`,
whether the primitive runs what arrives there as a program, and a port
without it is refused (P1): a default of `false` would fail open, a
forgotten mark silently unsealing every task that uses the primitive.
`many: true` on a file or folder input port says it takes several values, a
list, as several wires in the editor.
`default` on an optional number input port is the value the primitive takes
when it is left out; `default_from: {input, scale, add}` in its place makes
that value another number input's times `scale` plus `add`.

An output of type `outcome` gives one word of those it lists under
`outcomes`, each with the colour it is shown in (`Colour`): `{finished:
green, crashed: red}`. Every primitive gives one called `outcome`, how an
item ended, which forge reads: `finished` goes on, `compile_error` did not
compile, and any other word did not finish. No other word means anything to
forge.

A primitive may say what it gives the same for every item of a step done
per run, from work it does once before them, such as compiling the source
it was given: an output with `once: true`, the outcome port with `once:
[compile_error]`, each of those among its `outcomes`, and the time that
work takes as `limits.once_time_ms`, which the planner adds to the step's
time once, where the rest is summed over its items.

`schema_version: 6` is required, the one contract a primitive speaks. Each
of these is read and kept here; what they add to a step's outputs is worked
out per step, since it depends on what is wired in:

- a `named_files` input, with `runs`;
- a `programs` input, named `programs`, declaring under `inputs` what each
  program it runs side by side takes, `program` among them, the folder it
  compiles and runs, and under `outputs` what it gives of each; and a
  `links` input beside it, the pipes between them;
- `better`, `at_least` and `at_most` on a `number` output;
- `outputs_from`: `manifest`, the values of the `program.yaml` given on the
  `manifest` input are outputs too, or `programs`, each program's outputs
  and values are, as `<name>.<output>`;
- a limit from the `sum` or the `max` of a number input over the programs,
  `{sum: programs.memory_limit, add: 512}`, in place of `input`, over the
  programs that give it;
- `cache: true`, the primitive reads the task's files through the machine's
  cache;
- `source_builds`, what one build of a locked package from its source may
  take, the box's memory with no C code and with it, which a step whose
  programs' sets hold sources is given (`environment_plan`).
"""

import math
import re
from collections.abc import Collection, Mapping
from decimal import Decimal
from functools import cache
from importlib import resources
from typing import Annotated, Literal, Self

from pydantic import (
    BeforeValidator,
    Field,
    PlainValidator,
    PrivateAttr,
    ValidationError,
    model_validator,
)

from forge.domain.blocks.numbers import Better
from forge.domain.types import FILES, PORT_TYPES, VALUE_TYPES, Type, declared
from forge.domain.workflow_definition import Options
from forge.domain.yaml_models import (
    Handle,
    Line,
    Model,
    Number,
    Path,
    Problems,
    already_listed,
    exact_number,
    fail,
    load_mapping,
    problems_of,
    validate,
)

DECLARATION_FILE = "primitive.yaml"

PORT_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
FORM_AT_TOP = ("outputs_from", "limits", "limits_from", "inputs", "outputs")
"""The keys a form holds, refused at the top of a declaration."""
FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}")
"""A name a program sees a file under, the contract's `file_name`: letters,
digits, `_`, `.` and `-`, not starting with a `.`, so never `.`, `..` or a
path."""
PROGRAM_INPUT = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
"""`<port>.<input>`, the number input of a programs port a limit's `sum` or
`max` reads."""
PROGRAMS = "programs"
"""The name a programs port has, and the `outputs_from` that comes with it."""
PROGRAM = "program"
"""The folder a programs port's every program is compiled and run from."""
MANIFEST = "manifest"
"""The file input a program's `program.yaml` is given on, under either
`outputs_from`."""
PROGRAM_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
"""A program's name in a programs value, the contract's `program_name`."""
WALL_CLOCK = "wall_clock"
"""What `stopped_by` says of the wall clock, so no program's name."""
MAX_PROGRAMS = 8
LINK = re.compile(f"({PROGRAM_NAME.pattern}) -> ({PROGRAM_NAME.pattern})")
"""One link of a links value, `<from> -> <to>`."""
MAX_LINKS = 56
LIMIT_NAMES = ("time_ms", "memory_mb", "pids", "output_mb", "gpus")
OUTCOME_PORT = "outcome"
"""The output every primitive gives, how an item ended, which forge alone reads."""
OUTCOME_WORD = re.compile(r"[a-z][a-z_]*")
"""An outcome a primitive may list, the contract's `outcome_word`."""
BATCH_SCALED = ("time_ms",)
"""The limits a batch step sums over its items; the others hold for each
item as they are."""
RUNS_TYPES = FILES | {Type.NAMED_FILES}
"""The input types that say whether the primitive runs what arrives there."""

Flag = Annotated[bool, Field(strict=True)]


Limit = Annotated[int, Field(strict=True, ge=1)]


def _version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value != 6:
        raise ValueError("This must be 6.")
    return value


Version = Annotated[int, PlainValidator(_version)]
"""The contract version a primitive speaks, 6."""


def _outcome_word(value: object) -> str:
    if not isinstance(value, str) or not OUTCOME_WORD.fullmatch(value):
        raise ValueError(
            f"{value} is not an outcome's name. Use lower case letters and underscores (_), "
            "starting with a letter."
        )
    return value


OutcomeWord = Annotated[str, PlainValidator(_outcome_word)]
"""An outcome a step may report, a word of `OUTCOME_WORD`."""
Colour = Literal["green", "red", "amber", "yellow", "blue", "purple", "grey"]
"""The colours an outcome word is shown in, the contract's `colour`."""
Outcomes = Annotated[dict[OutcomeWord, Colour], Field(min_length=1)]
"""The words an outcome may be, each with its colour."""


def shown_outcome(word: str, outcomes: Mapping[str, str] | None) -> dict[str, str]:
    """An outcome as a reader is shown it: its word and the colour
    `outcomes` lists for it, grey for a word no longer listed."""
    return {"word": word, "colour": (outcomes or {}).get(word, "grey")}


def _program_input(value: object) -> str:
    if not isinstance(value, str) or not PROGRAM_INPUT.fullmatch(value):
        raise ValueError(
            "Give a programs port and one of its number inputs, such as programs.memory_limit."
        )
    return value


ProgramInput = Annotated[str, PlainValidator(_program_input)]
"""`<port>.<input>`, a programs port and one of its number inputs."""

Declared = Annotated["Port", BeforeValidator(declared)]


class DefaultFrom(Model):
    """A left-out number input's value: the number `input` beside it,
    or that input's default, times `scale` plus `add`."""

    input: Handle
    scale: Number
    add: Number

    @model_validator(mode="after")
    def _check(self) -> Self:
        problems = Problems()
        if self.scale <= 0:
            problems.add(("scale",), "This must be more than 0.")
        if self.add < 0:
            problems.add(("add",), "This must be at least 0.")
        problems.raise_any()
        return self


class Port(Model):
    """One input or output: its type, the options an enum input allows, whether
    it may be left out, on an input whether the primitive runs what arrives
    there, on a `number` output which way is better and the bounds every value
    lies within, both inclusive, on a `programs` port the `inputs` each program
    takes and the `outputs` the primitive gives of each, on a file or folder
    input whether it takes several values (`many`), on an optional number input
    the value the primitive takes when it is left out (`default` or
    `default_from`), a sentence for the workflow editor saying what it takes
    or gives back, and, on an outcome output, the words it may give with their
    colours, in the order the file gives them. `once` on an output says a
    batch step gives it the same for every item, and on the `outcome` port
    lists the outcomes it gives that way. `reserved` marks a declaration's
    `outcome` port, which forge alone reads and no workflow wires; a
    declaration sets it.
    """

    type: Type
    options: Options | None = None
    optional: Flag = False
    runs: Flag | None = None
    many: Flag = False
    default: Number | None = None
    default_from: DefaultFrom | None = None
    better: Better | None = None
    at_least: Number | None = None
    at_most: Number | None = None
    inputs: dict[str, Declared] | None = None
    outputs: dict[str, Declared] | None = None
    description: Line | None = None
    outcomes: Outcomes | None = None
    once: Flag | tuple[OutcomeWord, ...] | None = None
    _reserved: bool = PrivateAttr(default=False)

    @property
    def reserved(self) -> bool:
        return self._reserved

    @property
    def once_outcomes(self) -> tuple[str, ...]:
        """The outcomes the `outcome` port says a batch step gives the same
        for every item, none on any other port."""
        return self.once if isinstance(self.once, tuple) else ()

    @model_validator(mode="after")
    def _check(self) -> Port:
        problems = Problems()
        if isinstance(self.once, tuple) and self.type is Type.OUTCOME:
            if not self.once:
                problems.add(("once",), "List at least one outcome, such as compile_error.")
            for index, outcome in enumerate(self.once):
                if outcome in self.once[:index]:
                    problems.add(("once", index), already_listed(outcome))
                elif outcome not in (self.outcomes or {}):
                    problems.add(("once", index), f"{outcome} is not among the port's outcomes.")
        if self.type is not Type.OUTCOME and self.outcomes is not None:
            problems.add(("outcomes",), "Only an outcome lists outcomes. Remove them.")
        if self.type is Type.ENUM and self.options is None:
            problems.add(("options",), "List the options to choose from.")
        if self.type is not Type.ENUM and self.options is not None:
            problems.add(("options",), "Only an enum has options. Remove them.")
        if self.many and self.type not in FILES:
            problems.add(("many",), "Only a file or folder port takes several values.")
        if self.default is not None and not (self.type is Type.NUMBER and self.optional):
            problems.add(("default",), "Only an optional number has a default. Remove it.")
        if self.default_from is not None and not (
            self.type is Type.NUMBER and self.optional and self.default is None
        ):
            problems.add(
                ("default_from",),
                "Only an optional number with no default has default_from. Remove it.",
            )
        for key in ("inputs", "outputs"):
            if self.type is Type.PROGRAMS and getattr(self, key) is None:
                problems.add((key,), f"A programs port declares its programs' {key}.")
            if self.type is not Type.PROGRAMS and getattr(self, key) is not None:
                problems.add((key,), "Only a programs port has this. Remove it.")
        for key in ("better", "at_least", "at_most"):
            if self.type is not Type.NUMBER and getattr(self, key) is not None:
                problems.add(
                    (key,), "Only a number says which way is better or its bounds. Remove this."
                )
        if self.at_least is not None and self.at_most is not None and self.at_least > self.at_most:
            problems.add(
                ("at_most",),
                f"at_least {self.at_least} is above at_most {self.at_most}, so no value fits.",
            )
        problems.raise_any()
        return self


class Limits(Model):
    """What one run of the container may use: wall time in milliseconds,
    memory in megabytes, processes, output in megabytes, and
    GPU devices; and the wall time a batch step takes once before its
    items, none when it does no such work.
    """

    time_ms: Limit
    memory_mb: Limit
    pids: Limit
    output_mb: Limit
    gpus: Annotated[int, Field(strict=True, ge=0)]
    once_time_ms: Limit | None = None

    def as_mapping(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in LIMIT_NAMES}


Given = int | Decimal | frozenset[str]
"""What a limit source reads of an input: a number, or the words an enum
input may be."""


class _Raise(Model):
    """How a limit is raised from a number `n`: to `n * scale + add` when
    that is more. With `values`, the input is an enum and `n` the number
    its option stands for, the largest when it may be any of several.
    """

    scale: Number = 1
    add: Number = 0
    values: dict[str, Number] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        problems = Problems()
        if self.scale <= 0:
            problems.add(("scale",), "This must be more than 0.")
        if self.add < 0:
            problems.add(("add",), "This must be at least 0.")
        if self.values is not None and (
            not self.values or any(each < 0 for each in self.values.values())
        ):
            problems.add(("values",), "Give each option a number of at least 0.")
        problems.raise_any()
        return self

    def n(self, given: Given) -> int | Decimal:
        """The number `given` stands for: itself, or with `values` the
        largest its words do."""
        if self.values is None:
            assert not isinstance(given, frozenset)
            return exact_number(given)
        assert isinstance(given, frozenset)
        return max(exact_number(self.values[word]) for word in given)


class FromInput(_Raise):
    """A limit raised from the number or enum `input`."""

    input: Handle


class FromSum(_Raise):
    """A limit raised from the sum of an input over
    every program of a programs port, `<port>.<input>`.
    """

    sum: ProgramInput

    @property
    def program_input(self) -> str:
        """The input of each program the sum reads."""
        return self.sum.partition(".")[2]


class FromMax(_Raise):
    """A limit raised from the largest of an input
    over every program of a programs port, `<port>.<input>`.
    """

    max: ProgramInput

    @property
    def program_input(self) -> str:
        """The input of each program the largest is taken over."""
        return self.max.partition(".")[2]


_SOURCES: dict[str, type[FromInput | FromSum | FromMax]] = {
    "input": FromInput,
    "sum": FromSum,
    "max": FromMax,
}


def _limit_from(value: object) -> FromInput | FromSum | FromMax:
    if isinstance(value, FromInput | FromSum | FromMax):
        return value
    if not isinstance(value, dict):
        raise ValueError("This must be a set of named settings, not a single value.")
    given = [key for key in _SOURCES if key in value]
    if len(given) != 1:
        raise ValueError("Give exactly one of input, sum and max.")
    try:
        return _SOURCES[given[0]].model_validate(value)
    except ValidationError as error:
        fail([(problem["path"], problem["message"]) for problem in problems_of(error)])


LimitFrom = Annotated[FromInput | FromSum | FromMax, PlainValidator(_limit_from)]
"""Where a limit is raised from: exactly one of an input, or the sum
or the largest of an input over every program of a programs port.
"""
LimitSources = Annotated[tuple[LimitFrom, ...], Field(min_length=1)]
"""The sources a limit is raised from, the largest winning."""


LimitName = Literal["time_ms", "memory_mb", "pids", "output_mb", "gpus"]


class SourceBuilds(Model):
    """A build of a locked package from its source on a machine's first
    use, one source after another: the most one takes in milliseconds, and
    the memory in megabytes of the box that builds one with no C code and
    of the one that builds one holding C code."""

    time_ms: Limit
    memory_mb: Limit
    c_memory_mb: Limit


class PrimitiveForm(Model):
    """One way to use a primitive: its ports and limits, and a description
    for the editor. Every form gives an outcome.
    """

    description: Line | None = None
    outputs_from: Literal["manifest", "programs"] | None = None
    limits: Limits
    limits_from: dict[LimitName, LimitSources] = Field(default_factory=dict)
    inputs: dict[str, Declared] = Field(default_factory=dict)
    outputs: dict[str, Declared] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> PrimitiveForm:
        problems = Problems()
        _input_problems(problems, ("inputs",), self.inputs, inner=False)
        _output_problems(problems, ("outputs",), self.outputs, inner=False)
        outcome = self.outputs.get(OUTCOME_PORT)
        if outcome is None or outcome.type is not Type.OUTCOME:
            problems.add(
                ("outputs",), "Every primitive must have an output called outcome, of type outcome."
            )
        if outcome is not None and outcome.optional:
            problems.add(
                ("outputs", "outcome", "optional"),
                "The outcome cannot be optional: every step gives one.",
            )
        programs = {name for name, port in self.inputs.items() if port.type is Type.PROGRAMS}
        for name in sorted(programs - {PROGRAMS}):
            problems.add(("inputs", name), "A programs port must be called programs.")
        if programs and self.outputs_from != PROGRAMS:
            problems.add(
                ("outputs_from",), "A primitive with a programs port needs outputs_from: programs."
            )
        for name, port in self.inputs.items():
            if port.type is Type.LINKS and not programs:
                problems.add(
                    ("inputs", name), "Links need a programs port whose programs they link."
                )
        manifest_at: tuple[Path, Mapping[str, Port]] | None = None
        if self.outputs_from == "manifest":
            manifest_at = (("inputs",), self.inputs)
        elif self.outputs_from == PROGRAMS:
            held = self.inputs.get(PROGRAMS)
            if held is None or held.type is not Type.PROGRAMS:
                problems.add(
                    ("outputs_from",),
                    "outputs_from: programs needs an input called programs, of type programs.",
                )
            else:
                manifest_at = (("inputs", PROGRAMS, "inputs"), held.inputs or {})
        if manifest_at is not None:
            where, ports = manifest_at
            manifest = ports.get("manifest")
            if manifest is None or manifest.type is not Type.FILE:
                problems.add(
                    (*where, "manifest"),
                    f"outputs_from: {self.outputs_from} needs a file input called manifest, "
                    "where the program.yaml is given.",
                )
        for limit, sources in self.limits_from.items():
            for index, source in enumerate(sources):
                at = ("limits_from", limit, index)
                kind = Type.NUMBER if source.values is None else Type.ENUM
                if isinstance(source, FromInput):
                    given = self.inputs.get(source.input)
                    if given is None or given.type is not kind:
                        problems.add(
                            (*at, "input"),
                            f"The primitive has no {kind.value} input called {source.input!r}.",
                        )
                    else:
                        _values_problems(problems, at, source, given)
                    continue
                over, named = (
                    ("sum", source.sum) if isinstance(source, FromSum) else ("max", source.max)
                )
                port_name, _, number = named.partition(".")
                over_port = self.inputs.get(port_name)
                if over_port is None or over_port.type is not Type.PROGRAMS:
                    problems.add((*at, over), f"{port_name} is not a programs port.")
                    continue
                taken = (over_port.inputs or {}).get(number)
                if taken is None or taken.type is not kind:
                    problems.add(
                        (*at, over), f"{port_name} has no {kind.value} input called {number!r}."
                    )
                else:
                    _values_problems(problems, at, source, taken)
        problems.raise_any()
        _reserve(self.outputs)
        return self


class PrimitiveDeclaration(Model):
    """A `primitive.yaml`: `schema_version`, its command and its forms are
    required; `cache` defaults to off. Its steps done per run take their
    runs as one batch. `title` and `description` are for the workflow
    editor, and change nothing a plan holds. The keys a form holds are
    refused at the top, and set there only on the view `for_step` gives.
    """

    schema_version: Version
    title: Line | None = None
    description: Line | None = None
    command: tuple[Annotated[str, Field(min_length=1)], ...] = Field(min_length=1)
    cache: Flag = False
    source_builds: SourceBuilds
    forms: dict[str, PrimitiveForm] = Field(min_length=1)
    limits: Limits | None = None
    limits_from: dict[LimitName, LimitSources] = Field(default_factory=dict)
    outputs_from: Literal["manifest", "programs"] | None = None
    inputs: dict[str, Declared] = Field(default_factory=dict)
    outputs: dict[str, Declared] = Field(default_factory=dict)

    def item_limits(
        self,
        numbers: Mapping[str, Given],
        programs: Mapping[str, Mapping[str, Given]] | None = None,
    ) -> dict[str, int]:
        """One run's limits, or one batch item's, each raised by each of
        its `limits_from` sources to `n * scale + add`, rounded up, when that
        is more: `n` the number `numbers` gives the `input`, or the sum or
        the largest of the number each of `programs` that gives the input a
        `sum` or `max` names, `{<program>: {<input>: <number>}}`. An enum
        input is given the words it may be, its number the largest of
        theirs (`_Raise.n`). A value not given raises nothing. A batch's
        time is the sum of its items', which the planner adds up
        (`BATCH_SCALED`). Read on the view `for_step` gives.
        """
        assert self.limits is not None
        limits = self.limits.as_mapping()
        for name, sources in self.limits_from.items():
            for source in sources:
                if isinstance(source, FromInput):
                    if source.input not in numbers:
                        continue
                    n = source.n(numbers[source.input])
                else:
                    key = source.program_input
                    given = [
                        source.n(each[key]) for each in (programs or {}).values() if key in each
                    ]
                    if not given:
                        continue
                    n = sum(given) if isinstance(source, FromSum) else max(given)
                wanted = n * source.scale + source.add
                limits[name] = max(limits[name], math.ceil(wanted))
        return limits

    @model_validator(mode="after")
    def _check(self) -> PrimitiveDeclaration:
        problems = Problems()
        for key in FORM_AT_TOP:
            if key in self.model_fields_set:
                problems.add((key,), "A primitive gives this on each form, not here.")
        for name in self.forms:
            if not PORT_NAME.match(name):
                problems.add(
                    ("forms", name),
                    "A form's name may use only lower case letters, digits and underscores (_), "
                    "starting with a letter.",
                )
        problems.raise_any()
        return self

    def for_step(self, given: Collection[str], use: str) -> PrimitiveDeclaration | str:
        """The one form whose required inputs are all in `given` and whose
        inputs include all of `given`, with that form's keys at the top and
        no forms. The words when none fits; exec's forms are such that two
        never fit (`tests/test_primitives.py`). `use` is only for those words.
        """
        from forge.domain.run_plan.records import EXEC_IMPLICIT

        fits = [
            form
            for form in self.forms.values()
            if _required(form) <= (wanted := {*given, *(EXEC_IMPLICIT & set(form.inputs))})
            and wanted <= set(form.inputs)
        ]
        if fits:
            [form] = fits
            return self.model_copy(
                update={
                    "description": (
                        form.description if form.description is not None else self.description
                    ),
                    "outputs_from": form.outputs_from,
                    "limits": form.limits,
                    "limits_from": form.limits_from,
                    "inputs": form.inputs,
                    "outputs": form.outputs,
                    "forms": {},
                }
            )
        listed = ", ".join(
            f"{name} ({', '.join(key for key, port in form.inputs.items() if not port.optional)})"
            for name, form in self.forms.items()
        )
        return (
            f"The step's inputs fit no form of {use}. "
            "Give every required input of one form and no input it lacks: "
            f"{listed}."
        )


def _reserve(outputs: Mapping[str, Port]) -> None:
    outputs[OUTCOME_PORT]._reserved = True


def _required(form: PrimitiveForm) -> set[str]:
    """The inputs a form requires: every one it declares not optional."""
    return {key for key, port in form.inputs.items() if not port.optional}


def _names(problems: Problems, where: Path, ports: Mapping[str, Port]) -> None:
    for name in ports:
        if not PORT_NAME.match(name):
            problems.add(
                (*where, name),
                "A port's name may use only lower case letters, digits and underscores (_), "
                "starting with a letter.",
            )


def _values_problems(
    problems: Problems, at: tuple[str | int, ...], source: _Raise, port: Declared
) -> None:
    """A source's `values` name exactly its enum input's options."""
    if source.values is not None and set(source.values) != set(port.options or ()):
        problems.add(
            (*at, "values"), "Give a number for each of the input's options, and no others."
        )


def _input_problems(
    problems: Problems, where: Path, ports: Mapping[str, Port], *, inner: bool
) -> None:
    """What is wrong with a declaration's input ports at `where`, or a
    programs port's (`inner`), which take neither programs nor links.
    """
    _names(problems, where, ports)
    for name, port in ports.items():
        at = (*where, name)
        if inner and port.type in (Type.PROGRAMS, Type.LINKS):
            problems.add((*at, "type"), "A program's input cannot be programs or links.")
        elif port.type not in VALUE_TYPES and port.type not in PORT_TYPES:
            problems.add(
                (*at, "type"),
                "An input must be text, a number, true or false, an enum, a file, a folder, "
                "named files, programs or links.",
            )
        if port.type in RUNS_TYPES and port.runs is None:
            problems.add(
                at,
                f"{name} is a {port.type} port. Say whether the primitive runs it as a "
                "program, with runs: true or runs: false.",
            )
        if port.type not in RUNS_TYPES and port.runs is not None:
            problems.add((*at, "runs"), "This applies only to a file, folder or named_files port.")
        for key in ("better", "at_least", "at_most", "once"):
            if getattr(port, key) is not None:
                problems.add((*at, key), "This applies only to an output.")
        if port.default_from is not None:
            source = ports.get(port.default_from.input)
            if source is None or source.type is not Type.NUMBER:
                problems.add(
                    (*at, "default_from", "input"),
                    f"There is no number input called {port.default_from.input!r} beside it.",
                )
        if port.type is Type.PROGRAMS:
            inputs, outputs = port.inputs or {}, port.outputs or {}
            _input_problems(problems, (*at, "inputs"), inputs, inner=True)
            _output_problems(problems, (*at, "outputs"), outputs, inner=True)
            program = inputs.get(PROGRAM)
            if program is None or program.type is not Type.FOLDER or program.runs is not True:
                problems.add(
                    (*at, "inputs", PROGRAM),
                    "A programs port's programs each take a program, a folder input called "
                    "program with runs: true.",
                )


def _output_problems(
    problems: Problems, where: Path, ports: Mapping[str, Port], *, inner: bool
) -> None:
    """What is wrong with a declaration's output ports at `where`, or what
    a programs port gives of each program (`inner`), which has no outcome
    port of its own.
    """
    _names(problems, where, ports)
    for name, port in ports.items():
        at = (*where, name)
        if name == OUTCOME_PORT and not inner:
            if port.once is not None and not isinstance(port.once, tuple):
                problems.add(
                    (*at, "once"), "List the outcomes the step gives once, such as [compile_error]."
                )
        elif isinstance(port.once, tuple):
            problems.add((*at, "once"), "Only the outcome port lists outcomes here. Say true.")
        if port.type is Type.OUTCOME and port.outcomes is None:
            problems.add(
                (*at, "outcomes"),
                "List each word it may give with its colour, such as {finished: green}.",
            )
        if port.runs is not None:
            problems.add((*at, "runs"), "This applies only to an input.")
        if port.many:
            problems.add((*at, "many"), "This applies only to an input.")
        for key in ("default", "default_from"):
            if getattr(port, key) is not None:
                problems.add((*at, key), "This applies only to an input.")
        if port.type in PORT_TYPES or port.type is Type.ENUM:
            problems.add(
                (*at, "type"),
                "An output must be text, a number, true or false, an outcome, a file or a folder.",
            )


def parse_primitive(text: bytes | str) -> PrimitiveDeclaration:
    """The `primitive.yaml` in `text`. Raises `InvalidDefinition` listing every
    problem with its YAML path.
    """
    return validate(PrimitiveDeclaration, DECLARATION_FILE, load_mapping(DECLARATION_FILE, text))


@cache
def exec_declaration() -> PrimitiveDeclaration:
    """The declaration of the exec forge ships with, a copy of its
    `primitive.yaml`, the one deploy runs."""
    return parse_primitive((resources.files("forge.domain") / "exec.yaml").read_bytes())


def exec_room_mb() -> int:
    """What exec's container keeps for exec itself, isolate and the kernel
    beside its boxes' memory limits and the files it copies into them, as
    exec reads it: the build form's memory. The planner gives each
    container at least the three together."""
    limits = exec_declaration().forms["build"].limits
    assert limits is not None
    return limits.memory_mb

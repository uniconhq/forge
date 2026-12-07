"""An organiser's program's manifest, its `program.yaml` (SIMPLER-CORE.md 7.3,
13.1): the values the program writes in its outbox when `exec` runs it, on
either form, given the manifest, each a `number`, the type when none is given, with
which way is better and its bounds, both inclusive, a `text`, or an
`outcome`, one of the words it lists, each with the colour it is shown in,
and each `optional` or not; no other key.

```yaml
values:
  passed: {type: outcome, outcomes: {yes: green, no: red}}
  score: {better: higher, at_least: 0, at_most: 1}
```

A value becomes an output of its name, so its name follows the
primitive's own rule (`REPORT_NAME`) and is none of the names the primitive
gives itself: its own outputs, the one form's (`EXEC_OWN_NAMES`) or the
programs form's (`PROGRAMS_OWN_NAMES`), read from exec's declaration. So
the save refuses what the primitive would.
exec reads the file as forge reads YAML, and its `read_manifest` checks
it again, filling in what the file leaves out.
"""

import math
from collections.abc import Collection
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from forge.domain.blocks.numbers import Better
from forge.domain.primitives import PROGRAMS, Outcomes, exec_declaration
from forge.domain.workflow_definition import REPORT_NAME
from forge.domain.yaml_models import (
    InvalidDefinition,
    Model,
    Number,
    Path,
    Problem,
    Problems,
    load_mapping,
    validate,
)

PROGRAM_FILE = "program.yaml"
MAX_MANIFEST = 256 * 1024
"""The most bytes a `program.yaml` may hold."""
TOO_LARGE = f"A program.yaml can be at most {MAX_MANIFEST // 1024} KB. Make it smaller."
_ONE = exec_declaration().forms["one"]
_PROGRAMS = exec_declaration().forms["programs"]
EXEC_OWN_NAMES = frozenset({*_ONE.outputs, "stdout"})
"""What no value of a program `exec` runs may be named: the one form's
outputs and `stdout`, the file in its outbox that holds what it printed."""
PROGRAMS_OWN_NAMES = frozenset(
    {*(_PROGRAMS.inputs[PROGRAMS].outputs or {}), *_PROGRAMS.outputs, "stdout"}
)
"""What no value of a program on `exec`'s programs form may be named: what
that form gives of each program, its own outputs and `stdout`."""

Flag = Annotated[bool, Field(strict=True)]


class Value(Model):
    """One value a program declares: a `number`, with which way is better
    and its bounds, a `text`, or an `outcome`, with its words and their
    colours; and whether the program may leave it out.
    """

    type: Literal["number", "text", "outcome"] = "number"
    outcomes: Outcomes | None = None
    optional: Flag = False
    better: Better | None = None
    at_least: Number | None = None
    at_most: Number | None = None


class ProgramManifest(Model):
    """A `program.yaml`: the values the program declares, by name, in the
    order the file gives them.
    """

    values: dict[str, Value]

    @model_validator(mode="after")
    def _check(self) -> ProgramManifest:
        problems = Problems()
        for name, value in self.values.items():
            at = ("values", name)
            if value.type != "number":
                for key in ("better", "at_least", "at_most"):
                    if getattr(value, key) is not None:
                        problems.add(
                            (*at, key),
                            f"{name} is {'text' if value.type == 'text' else 'an outcome'}, "
                            "and only a number says which way is better or its bounds. "
                            "Remove this.",
                        )
            if value.type == "outcome" and value.outcomes is None:
                problems.add(
                    (*at, "outcomes"),
                    f"{name} is an outcome, so list each word it may be with its colour, such "
                    "as {yes: green, no: red}.",
                )
            if value.type != "outcome" and value.outcomes is not None:
                problems.add((*at, "outcomes"), "Only an outcome lists outcomes. Remove them.")
            for key in ("at_least", "at_most"):
                bound = getattr(value, key)
                if bound is not None and not math.isfinite(float(Decimal(bound))):
                    problems.add(
                        (*at, key),
                        f"{bound} is too large for the primitive to read, which reads a bound "
                        "as a double. Give a smaller one.",
                    )
            if (
                value.at_least is not None
                and value.at_most is not None
                and value.at_least > value.at_most
            ):
                problems.add(
                    (*at, "at_most"),
                    f"{name} has at_least {value.at_least} above at_most {value.at_most}, "
                    "so no value fits.",
                )
        problems.raise_any()
        return self


def _written(key: object) -> str:
    """A mapping's key as the YAML wrote it: `true`, not `True`."""
    match key:
        case bool():
            return "true" if key else "false"
        case None:
            return "null"
        case _:
            return str(key)


def _name_problems(values: object, own_names: Collection[str]) -> list[Problem]:
    """Each value whose name breaks `REPORT_NAME` or is one of `own_names`."""
    problems: list[Problem] = []
    for name in values if isinstance(values, dict) else {}:
        where: Path = ("values", _written(name))
        if not isinstance(name, str) or not REPORT_NAME.fullmatch(name):
            problems.append(
                Problem(
                    path=where,
                    message=f"{_written(name)!r} cannot be a value's name. Use at most 64 "
                    "lower case letters, digits and underscores (_), starting with a letter.",
                )
            )
        elif name in own_names:
            problems.append(
                Problem(
                    path=where,
                    message=f"{name} is a name the primitive running the program gives "
                    "itself. Give this value another name.",
                )
            )
    return problems


def parse_program(text: bytes | str, path: str, *, own_names: Collection[str]) -> ProgramManifest:
    """The `program.yaml` in `text`, found at `path`, for a program run by
    the primitive whose own names are `own_names` (`EXEC_OWN_NAMES` or
    `PROGRAMS_OWN_NAMES`). Raises `InvalidDefinition` naming `path` and
    listing every problem at its YAML path, a value's under
    `values.<name>`, each naming the value. A value whose name is not
    text, a number say, is refused for its name alone: its settings are
    checked once it has one. One over `MAX_MANIFEST` is refused unread.
    """
    if len(text.encode() if isinstance(text, str) else text) > MAX_MANIFEST:
        raise InvalidDefinition(path, [Problem(path=(), message=TOO_LARGE)])
    document = load_mapping(path, text)
    values = document.get("values")
    named = _name_problems(values, own_names)
    if isinstance(values, dict):
        texts = {name: value for name, value in values.items() if isinstance(name, str)}
        document = {**document, "values": texts}
    try:
        manifest = validate(ProgramManifest, path, document)
    except InvalidDefinition as invalid:
        raise InvalidDefinition(path, [*named, *invalid.errors]) from None
    if named:
        raise InvalidDefinition(path, named)
    return manifest

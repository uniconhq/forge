"""How a definition file written in YAML becomes a model, and how what is wrong
with it is reported. A file is read as YAML 1.2 with its core schema, every
file alike whatever `%YAML` line it starts with: only `true` and `false` are
true and false, so a group named `no` or the country code `NO` is text, and
`1_000`, `1:30` and a date are text too. Every number with a point or an
exponent is read as the exact `Decimal` it is written as, never a float, so
no digit of a bound is lost on its way to a score. The loader refuses a key
given twice, and an anchor or an alias (`&`, `*`), and the document is
then validated by a pydantic model that refuses any key it does not know,
so a typo is an error rather than a setting silently left out. Every
problem is reported as a path into the YAML, its keys and list indices, and
a sentence a person reads: `("tasks", 1, "due")`, `Give the time zone with
the time, such as 2026-06-01T09:00:00Z.` A form shows the sentence beside
the field the path names.
"""

import io
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, NoReturn, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, PlainValidator, ValidationError
from pydantic_core import ErrorDetails, PydanticCustomError
from ruamel.yaml import YAML
from ruamel.yaml.composer import Composer, ComposerError
from ruamel.yaml.constructor import ConstructorError, SafeConstructor
from ruamel.yaml.error import YAMLError as YAMLError
from ruamel.yaml.events import AliasEvent
from ruamel.yaml.nodes import ScalarNode
from ruamel.yaml.representer import SafeRepresenter
from ruamel.yaml.resolver import BaseResolver, implicit_resolvers

from forge.domain.errors import InvalidName, ServiceError
from forge.domain.names import validate_name

Path = tuple[str | int, ...]


def joined(items: Sequence[str]) -> str:
    """`items` as one sentence: one as it is, or the rest with `and` before the last."""
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} and {items[-1]}"


class Problem(TypedDict):
    """One thing wrong with a definition file: where, as its keys and list
    indices (empty for the file as a whole), and what. `step` is the flat
    step a problem inside a box belongs to, when the path can only name the
    box.
    """

    path: Path
    message: str
    step: NotRequired[str]


class InvalidDefinition(ServiceError):
    """A definition file that does not validate. `extra["errors"]` lists every
    problem found as a `Problem`, each with its YAML path; a problem with the
    file as a whole has an empty path.
    """

    code = "invalid_definition"

    def __init__(self, what: str, errors: Sequence[Problem]) -> None:
        listed = list(errors)
        first = listed[0] if listed else Problem(path=(), message="Check them and save again.")
        named = settings_words(what)
        if len(listed) > 1:
            detail = (
                f"There are {len(listed)} problems with {named}. The first is: {first['message']}"
            )
        else:
            detail = f"There is a problem with {named}: {first['message']}"
        super().__init__(detail, errors=listed)

    @property
    def errors(self) -> list[Problem]:
        errors: list[Problem] = self.extra["errors"]
        return errors


_SETTINGS_WORDS = {
    "contest.yaml": "the contest's settings",
    "task.yaml": "the task's settings",
    "primitive.yaml": "the primitive's settings",
    "test.yaml": "the test's values",
}


def settings_words(what: str) -> str:
    """What a definition file is to a person, named by what it holds rather
    than by its file name: `task.yaml` is "the task's settings".
    """
    return _SETTINGS_WORDS.get(what, what)


def path_text(path: Iterable[str | int]) -> str:
    """A path as a sentence writes it: keys joined by dots, list indices in brackets."""
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else part
    return text


TAG = "tag:yaml.org,2002:"
_DIGITS = list("0123456789")
_CORE: tuple[tuple[str, str, list[str]], ...] = (
    ("null", r"^(?:~|null|Null|NULL|)$", ["~", "n", "N", ""]),
    ("bool", r"^(?:true|True|TRUE|false|False|FALSE)$", list("tTfF")),
    ("int", r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$", ["-", "+", *_DIGITS]),
    (
        "float",
        r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
        r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$",
        ["-", "+", ".", *_DIGITS],
    ),
)


class CoreResolver(BaseResolver):
    """YAML 1.2's core schema and nothing else, whatever version a file
    names: no timestamps, no merge key, no `yes`, no `1_000`. Every
    resolver is filed under the characters it can start with, since the
    library adds the ones filed under none to a list it keeps.
    """

    yaml_implicit_resolvers: dict[Any, list[tuple[str, re.Pattern[str]]]] = {}  # noqa: RUF012

    def __init__(self, version: Any = None, loader: Any = None) -> None:
        super().__init__(loader)

    @property
    def processing_version(self) -> tuple[int, int]:
        return (1, 2)


for _name, _pattern, _first in _CORE:
    for _char in _first:
        CoreResolver.yaml_implicit_resolvers.setdefault(_char, []).append(
            (TAG + _name, re.compile(_pattern))
        )


class _ExactConstructor(SafeConstructor):
    """The safe constructor with every number that is not whole an exact
    `Decimal`, every whole one read as 1.2 spells it, and a mapping that
    gives one key twice refused.
    """

    def check_mapping_key(
        self, node: Any, key_node: Any, mapping: Any, key: Any, value: Any
    ) -> bool:
        if key in mapping:
            raise ConstructorError(
                None, None, f"the setting {key!r} is given twice", key_node.start_mark
            )
        return True

    def construct_exact_float(self, node: ScalarNode) -> Decimal:
        text = str(self.construct_scalar(node))
        bare = text.lstrip("+-").lower()
        if bare == ".inf":
            return Decimal("-Infinity" if text.startswith("-") else "Infinity")
        if bare == ".nan":
            return Decimal("NaN")
        return Decimal(text)

    def construct_not_core(self, node: Any) -> Any:
        raise ConstructorError(
            None,
            None,
            f"the tag {node.tag} is not one Unicon reads",
            node.start_mark,
        )

    def construct_core_int(self, node: ScalarNode) -> int:
        text = str(self.construct_scalar(node))
        if text.startswith(("0o", "0x")):
            return int(text[2:], 8 if text[1] == "o" else 16)
        # By way of a Decimal, which Python's limit on turning more than 4300
        # digits of text into an int does not cover.
        return int(Decimal(text))


_ExactConstructor.add_constructor(TAG + "float", _ExactConstructor.construct_exact_float)
_ExactConstructor.add_constructor(TAG + "int", _ExactConstructor.construct_core_int)
for _other in ("timestamp", "binary", "set", "omap", "pairs", "merge", "value"):
    _ExactConstructor.add_constructor(TAG + _other, _ExactConstructor.construct_not_core)


class _PlainComposer(Composer):
    """The composer, refusing an anchor (`&`) and an alias (`*`): an alias
    makes two parts of the file one object, so what is read of one, such
    as the mark entered for a value, would be read of the other, and a few
    aliases of aliases could stand for millions of parts."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        event = self.parser.peek_event()
        if isinstance(event, AliasEvent) or event.anchor is not None:
            raise ComposerError(
                None,
                None,
                "a part is named with & or repeated with *, which Unicon does not read; "
                "write each part out in full",
                event.start_mark,
            )
        return super().compose_node(parent, index)


def _reader() -> YAML:
    reader = YAML(typ="safe", pure=True)
    reader.Resolver = CoreResolver
    reader.Constructor = _ExactConstructor
    reader.Composer = _PlainComposer
    return reader


def load_yaml(text: bytes | str) -> object:
    """The document in `text`, read as YAML 1.2's core schema with every
    number that is not whole a `Decimal`, and no anchor or alias. Raises
    `YAMLError` when it does not parse.
    """
    return _reader().load(text)


class _ExactRepresenter(SafeRepresenter):
    """The safe representer, writing a `Decimal` as the digits it holds, a
    text enum as its text, a tuple as a list, and a part given twice out in
    full each time, since the reader refuses an alias."""

    def ignore_aliases(self, data: Any) -> bool:
        return True

    def represent_decimal(self, data: Decimal) -> ScalarNode:
        """Its digits with no exponent, which YAML 1.1 would read as text,
        under the int tag when they are a whole number with no point, so
        they are written bare rather than tagged.
        """
        text = format(data, "f")
        whole = re.fullmatch(r"-?[0-9]+", text) is not None
        node: ScalarNode = self.represent_scalar(TAG + ("int" if whole else "float"), text)
        return node


_ExactRepresenter.add_representer(Decimal, _ExactRepresenter.represent_decimal)
_ExactRepresenter.add_multi_representer(str, lambda self, data: self.represent_str(str(data)))
_ExactRepresenter.add_representer(tuple, _ExactRepresenter.represent_list)


def one_line(value: object, *, double_quoted: bool = False) -> str:
    """`value` as YAML 1.2 on one line, read back by `load_yaml` as the same
    value: text that would read as something else is quoted, a `Decimal` is
    written as its digits, and a mapping keeps its order, in flow style.
    """
    writer = YAML(typ="safe", pure=True)
    writer.Resolver = CoreResolver
    writer.Representer = _ExactRepresenter
    writer.default_flow_style = True
    writer.default_style = '"' if double_quoted else None  # type: ignore[assignment]
    writer.width = 1 << 30
    writer.sort_base_mapping_type_on_output = False  # type: ignore[assignment]
    written = io.StringIO()
    writer.dump(value, written)
    return written.getvalue().removesuffix("\n").removesuffix("\n...").strip()


class _QuotingResolver(CoreResolver):
    """The core schema, then every other reading YAML 1.1 or 1.2 gives a
    plain scalar, so the writer quotes a text any reader would take for
    something else, such as `yes` or `2026-11-14`."""

    yaml_implicit_resolvers: dict[Any, list[tuple[str, Any]]] = {  # noqa: RUF012
        char: list(each) for char, each in CoreResolver.yaml_implicit_resolvers.items()
    }


for _versions, _tag, _regexp, _first in implicit_resolvers:
    for _char in _first:
        _QuotingResolver.yaml_implicit_resolvers.setdefault(_char, []).append((_tag, _regexp))


def dump_yaml(document: Mapping[str, Any]) -> bytes:
    """`document` as a YAML file in block style, read back by `load_yaml` as
    the same values: a mapping keeps its order, a `Decimal` its digits, and
    a text outside printable ASCII is written escaped and quoted."""
    writer = YAML(typ="safe", pure=True)
    writer.Resolver = _QuotingResolver
    writer.Representer = _ExactRepresenter
    writer.default_flow_style = False
    writer.allow_unicode = False
    writer.width = 1 << 30
    writer.sort_base_mapping_type_on_output = False  # type: ignore[assignment]
    written = io.StringIO()
    writer.dump(dict(document), written)
    return written.getvalue().encode()


def load_mapping(what: str, text: bytes | str) -> dict[str, Any]:
    """The document in `text`, which must be a mapping at the top."""
    try:
        document = load_yaml(text)
    except YAMLError as error:
        raise InvalidDefinition(
            what, [Problem(path=(), message=_yaml_message(what, error))]
        ) from None
    if not isinstance(document, dict):
        message = (
            f"Unicon could not read {settings_words(what)}: write them as named settings, "
            "one to a line, such as `name: ...`."
        )
        raise InvalidDefinition(what, [Problem(path=(), message=message)])
    return document


def mapping_or_empty(text: bytes | str | None) -> dict[str, Any]:
    """The document in `text` if it is a mapping, and an empty one otherwise."""
    if text is None:
        return {}
    try:
        document = load_yaml(text)
    except YAMLError:
        return {}
    return document if isinstance(document, dict) else {}


def _yaml_message(what: str, error: YAMLError) -> str:
    mark = getattr(error, "problem_mark", None)
    problem = getattr(error, "problem", None) or "the text is not written the way settings are"
    named = settings_words(what)
    if mark is None:
        return f"Unicon could not read {named}: {problem}."
    return (
        f"Unicon could not read {named}, because of a mistake on line {mark.line + 1}: {problem}."
    )


class Model(BaseModel):
    """A part of a definition file: immutable, and refusing unknown keys."""

    model_config = ConfigDict(extra="forbid", frozen=True)


ANY = object()
"""A part of a `Retired` path that matches any key or index."""
ANY_KEY = object()
"""A part of a `Retired` path that matches any key of a mapping, never a
list's index."""


@dataclass(frozen=True, slots=True)
class Retired:
    """A key, or a value at a key, the format no longer has, and the sentence
    that says what replaced it, or a function of the value giving it. `path`
    may hold `ANY` for a list index or a mapping key; `when`, given, says
    which values at the path are retired, and without it any value is.
    """

    path: tuple[object, ...]
    message: str | Callable[[object], str]
    when: Callable[[object], bool] | None = None


UNKNOWN_SETTING = "Unicon does not know this setting. Check its spelling, or remove it."


def unknown_keys(
    document: Mapping[str, Any], model: type[BaseModel], retired: Sequence[Retired] = ()
) -> list[Problem]:
    """A problem at each top-level key of `document` that `model` has not,
    saying what replaced it when `retired` names it."""
    said = dict(retired_problems(dict(document), retired))
    return [
        Problem(path=(key,), message=said.get((key,), UNKNOWN_SETTING))
        for key in document
        if key not in model.model_fields
    ]


def retired_problems(document: object, rules: Sequence[Retired]) -> list[tuple[Path, str]]:
    """Every place in `document` a rule of `rules` names, with its sentence."""
    found: list[tuple[Path, str]] = []
    for rule in rules:
        for path, value in _at(document, rule.path, ()):
            if rule.when is None or rule.when(value):
                message = rule.message if isinstance(rule.message, str) else rule.message(value)
                found.append((path, message))
    return found


def _at(node: object, pattern: tuple[object, ...], path: Path) -> list[tuple[Path, object]]:
    if not pattern:
        return [(path, node)]
    head, rest = pattern[0], pattern[1:]
    if isinstance(node, dict):
        every = head is ANY or head is ANY_KEY
        keys = [key for key in node if isinstance(key, str | int)] if every else [head]
        return [
            found
            for key in keys
            if key in node
            for found in _at(node[key], rest, (*path, key))  # type: ignore[arg-type]
        ]
    if isinstance(node, list) and (head is ANY or isinstance(head, int)):
        indices = range(len(node)) if head is ANY else [head]
        return [
            found
            for index in indices
            if isinstance(index, int) and 0 <= index < len(node)
            for found in _at(node[index], rest, (*path, index))
        ]
    return []


def validate[M: Model](
    model: type[M], what: str, document: dict[str, Any], retired: Sequence[Retired] = ()
) -> M:
    """`document` as a `model`, or `InvalidDefinition` listing every problem.
    A key or value `retired` names is refused with its own sentence, and
    nothing else is said about it or anything under it.
    """
    old = [
        Problem(path=path, message=message) for path, message in retired_problems(document, retired)
    ]
    try:
        found = model.model_validate(document)
    except ValidationError as error:
        problems = [
            problem
            for problem in problems_of(error)
            if not any(_under(problem["path"], replaced["path"]) for replaced in old)
        ]
        raise InvalidDefinition(what, [*old, *problems]) from None
    if old:
        raise InvalidDefinition(what, old)
    return found


def _under(path: Path, top: Path) -> bool:
    return path[: len(top)] == top


SHAPES = frozenset(
    {
        "extra_forbidden",
        "string_type",
        "int_type",
        "float_type",
        "bool_type",
        "list_type",
        "tuple_type",
        "dict_type",
        "model_type",
        "model_attributes_type",
    }
)
"""pydantic's errors for a key the format has not, or a value of another
kind than its place takes: text, a number, true or false, a list or a
mapping."""


def shape_problems(document: object, model: type[BaseModel], at: Path = ()) -> list[Problem]:
    """A problem at each place under `at` where `document` holds a key
    `model` has not or a value of another kind than it takes there. A value
    left out or written empty, or of the right kind but wrong, is not one."""
    try:
        model.model_validate(document)
    except ValidationError as error:
        return [
            Problem(
                path=(*at, *(part for part in detail["loc"] if part != "[key]")),
                message=_message(detail),
            )
            for detail in error.errors()
            if detail["type"] in SHAPES and detail.get("input") is not None
        ]
    return []


def problems_of(error: ValidationError) -> list[Problem]:
    """Every problem pydantic found, each at its YAML path. A list that is
    too short only because some of its entries failed is not reported
    again, and a validator's own problems below the model are reported at
    their own paths.
    """
    details = error.errors()
    failed_entries = {tuple(detail["loc"]) for detail in details}
    problems: list[Problem] = []
    for detail in details:
        # A mapping's key that fails is reported at the key itself; pydantic
        # adds a `[key]` part no YAML path has.
        loc = tuple(part for part in detail["loc"] if part != "[key]")
        if detail["type"] == "too_short" and any(
            place[: len(loc)] == loc and len(place) > len(loc) for place in failed_entries
        ):
            continue
        if detail["type"] == "at_paths":
            for sub, message in detail.get("ctx", {})["problems"]:
                problems.append(Problem(path=loc + tuple(sub), message=message))
        else:
            problems.append(Problem(path=loc, message=_message(detail)))
    return problems


def _listed(expected: str) -> str:
    return expected.replace("'", "")


def _message(detail: ErrorDetails) -> str:
    kind = detail["type"]
    ctx: dict[str, Any] = dict(detail.get("ctx") or {})
    match kind:
        case "missing":
            return "This is required."
        case "extra_forbidden":
            return UNKNOWN_SETTING
        case "string_type":
            return "This must be text."
        case "int_type" | "int_from_float" | "int_parsing":
            return "This must be a whole number."
        case "bool_type" | "bool_parsing":
            return "This must be true or false."
        case "list_type" | "tuple_type":
            return "This must be a list."
        case "model_type" | "model_attributes_type" | "dict_type":
            return "This must be a set of named settings, not a single value."
        case "enum" | "literal_error":
            return f"This must be one of {_listed(str(ctx.get('expected', '')))}."
        case "greater_than_equal":
            return f"This must be at least {ctx.get('ge')}."
        case "greater_than":
            return f"This must be more than {ctx.get('gt')}."
        case "less_than_equal":
            return f"This must be at most {ctx.get('le')}."
        case "string_too_short":
            return "This cannot be empty."
        case "too_short":
            count = ctx.get("min_length")
            return "Give at least one." if count == 1 else f"Give at least {count}."
        case "value_error":
            return str(ctx.get("error", detail["msg"]))
    return detail["msg"]


def fail(problems: Sequence[tuple[Path, str]]) -> NoReturn:
    """Refuse from inside a model validator, naming paths below the model."""
    raise PydanticCustomError(
        "at_paths", "{count} problems", {"count": len(problems), "problems": list(problems)}
    )


class Problems:
    """The problems a model validator finds, raised together at the end."""

    def __init__(self) -> None:
        self.found: list[tuple[Path, str]] = []

    def add(self, path: Path, message: str) -> None:
        self.found.append((path, message))

    def raise_any(self) -> None:
        if self.found:
            fail(self.found)

    def duplicates(self, ids: Sequence[str], at: Path, key: str = "id") -> None:
        """Adds a problem for every entry whose `key` an earlier entry gave."""
        seen: set[str] = set()
        for index, value in enumerate(ids):
            if value in seen:
                self.add((*at, index, key), already_listed(value))
            seen.add(value)


def already_listed(value: object) -> str:
    """The problem at an entry whose name or value an earlier entry gave."""
    return f"{value!r} is already listed above. Remove this one, or change it."


def name_rule(value: object, longest: int) -> str:
    """The problem with a name that breaks the name rule."""
    return (
        f"{value!r} cannot be used as a name. Use at most {longest} lower case letters, "
        "digits, hyphens (-) and underscores (_), starting with a letter or a digit."
    )


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("This must be text.")
    if not value.strip():
        raise ValueError("This cannot be empty.")
    return value


def _handle(value: object) -> str:
    text = _text(value)
    try:
        return validate_name(text)
    except InvalidName:
        raise ValueError(name_rule(text, 40)) from None


def _number(value: object) -> int | Decimal:
    if not is_number(value):
        raise ValueError("This must be a number.")
    assert isinstance(value, int | Decimal | float)
    return exact_number(value)


def exact_number(value: int | Decimal | float) -> int | Decimal:
    """A number as the platform holds one: an int, or the exact `Decimal`
    of a decimal, a float being taken as the shortest decimal that reads
    back as it.
    """
    return Decimal(repr(value)) if isinstance(value, float) else value


def is_number(value: object) -> bool:
    """Whether `value` is a number: an int, a `Decimal` or a float, not a
    true-or-false, and not an infinity or NaN, which YAML and JSON can spell
    but no limit, input or plan holds.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, Decimal):
        return value.is_finite()
    return isinstance(value, float) and math.isfinite(value)


_TIME_EXAMPLE = "such as 2026-06-01T09:00:00Z"


_DATE = re.compile(r"^(?P<year>\d{4})-(?P<month>\d\d?)-(?P<day>\d\d?)$")
_TIME = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d\d?)-(?P<day>\d\d?)(?:[Tt]|[ \t]+)"
    r"(?P<hour>\d\d?):(?P<minute>\d\d):(?P<second>\d\d)(?:\.(?P<fraction>\d*))?"
    r"(?:[ \t]*(?P<zone>[Zz]|(?P<sign>[-+])(?P<zone_hour>\d\d?)(?::?(?P<zone_minute>\d\d))?))?$"
)


def read_time(text: str) -> date | None:
    """A date, or a date and time, in every spelling a definition file has
    been read in: ISO 8601 as `datetime.fromisoformat` reads it, such as
    `2026-06-01T09:00:00Z` or `2026-06-01T09:00+08:00`, and the spellings
    YAML 1.1 read as a time besides, with a space or a lower case `t`, one
    digit for a month, a day or an hour, and a zone such as ` -5`. None for
    any other text, or one naming no real moment.
    """
    text = text.strip()
    try:
        if (found := _DATE.match(text)) is not None:
            return date(int(found["year"]), int(found["month"]), int(found["day"]))
        if (found := _TIME.match(text)) is None:
            return _iso_time(text)
        zone = None
        if found["zone"] is not None:
            zone = UTC
            if found["sign"] is not None:
                offset = timedelta(
                    hours=int(found["zone_hour"]), minutes=int(found["zone_minute"] or 0)
                )
                zone = timezone(-offset if found["sign"] == "-" else offset)
        return datetime(
            int(found["year"]),
            int(found["month"]),
            int(found["day"]),
            int(found["hour"]),
            int(found["minute"]),
            int(found["second"]),
            int((found["fraction"] or "0")[:6].ljust(6, "0")),
            tzinfo=zone,
        )
    except ValueError:
        return None


def _iso_time(text: str) -> datetime | None:
    """`text` as ISO 8601 names a date and time, or None. A date alone is
    left to `_DATE`, which reads it as a date.
    """
    if not text[:1].isdigit():
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def aware_time(value: object) -> datetime:
    if isinstance(value, str):
        read = read_time(value)
        if read is None:
            raise ValueError(f"Give a date and a time, {_TIME_EXAMPLE}.")
        value = read
    if not isinstance(value, datetime):
        if isinstance(value, date):
            raise ValueError(f"Give a time and a time zone as well as the date, {_TIME_EXAMPLE}.")
        raise ValueError(f"Give a date and a time, {_TIME_EXAMPLE}.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"Give the time zone with the time, {_TIME_EXAMPLE}.")
    return value


def _line(value: object) -> str:
    text = _text(value)
    if "\n" in text or "\r" in text:
        raise ValueError("This must fit on one line.")
    return text


Text = Annotated[str, PlainValidator(_text)]
"""Text that is not empty or only spaces."""

Line = Annotated[str, PlainValidator(_line)]
"""One line of text: not empty, not only spaces, no line break."""

Handle = Annotated[str, PlainValidator(_handle)]
"""An id following the name rules in `forge.domain.names`."""

Number = Annotated[int | Decimal, PlainValidator(_number)]
"""A whole number as an int or a decimal one as its exact `Decimal`, and
never true or false."""

AwareTime = Annotated[datetime, PlainValidator(aware_time)]
"""A date and time with a timezone, written as YAML writes one or as ISO 8601 text."""

_SIZE = re.compile(r"^\s*(\d+)\s*(B|KB|MB|GB)\s*$", re.IGNORECASE)
_SIZE_UNITS = {"b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3}


def parse_size(value: object) -> int:
    """A size such as `10MB` in bytes. A kilobyte is 1024 bytes."""
    match = _SIZE.match(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Give a size such as 512KB, 10MB or 1GB.")
    size = int(match.group(1)) * _SIZE_UNITS[match.group(2).lower()]
    if size < 1:
        raise ValueError("The size must be more than 0.")
    return size


def size_in_words(size: int) -> str:
    """A size in bytes as a person reads it: "512 B" below a kilobyte, then
    KB, MB or GB to one decimal, a trailing ".0" left off.
    """
    for unit in ("GB", "MB", "KB"):
        factor = _SIZE_UNITS[unit.lower()]
        if size >= factor:
            return f"{size / factor:.1f}".removesuffix(".0") + f" {unit}"
    return f"{size} B"


Size = Annotated[int, PlainValidator(parse_size)]
"""A size written as `10MB`, held in bytes."""

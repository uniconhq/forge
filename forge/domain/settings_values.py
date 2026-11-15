"""A contest's settings as a page reads and sends them: plain JSON values.

Each mapping a form edits as a list, leaderboards and their columns, is a
list of named entries, so two entries with one name reach the forge and are
refused at that name. A number is a JSON number and a key is text.
"""

import copy
import json
import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from forge.domain.errors import Rejected
from forge.domain.yaml_models import InvalidDefinition, Path, Problem, already_listed
from forge.domain.yaml_writer import Ordered, Unwritable, write_values

CONTEST_FILE = "contest.yaml"
MAX_FILE = 256 * 1024
"""The most values written into the file may take as JSON."""


class NotValues(Exception):
    """Data a form cannot be given as values."""


# Each keyed part: where it is, what an entry's name is called, and what its
# value is called when it is not spread into the entry.
_Part = tuple[Path, str, str | None]
_BOARDS: _Part = (("leaderboards",), "key", None)
_COLUMNS: _Part = (("columns",), "name", "formula")


def values_of(data: object) -> dict[str, Any]:
    """The file's data as values; `NotValues` when it is not named settings
    or holds a number JSON cannot carry."""
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise NotValues("The file does not hold named settings.")
    values: dict[str, Any] = _plain(data)
    _listed(values, *_BOARDS)
    if isinstance(values.get("leaderboards"), list):
        for board in values["leaderboards"]:
            _listed(board, *_COLUMNS)
    return values


def settings_of(values: Mapping[str, Any]) -> dict[str, Any]:
    """The settings `values` give, each list of named entries a mapping
    again; `InvalidDefinition` naming each entry whose name an earlier one
    has, or that has none as text."""
    settings: dict[str, Any] = copy.deepcopy(dict(values))
    problems = _keyed(settings, *_BOARDS)
    boards = settings.get("leaderboards")
    if isinstance(boards, Mapping):
        for key in boards:
            if isinstance(boards[key], Mapping):
                found = _keyed(boards[key], *_COLUMNS)
                problems += [
                    Problem(path=("leaderboards", key, *p["path"]), message=p["message"])
                    for p in found
                ]
    if problems:
        raise InvalidDefinition(CONTEST_FILE, problems)
    return settings


def _plain(value: object) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str | int):
        return value
    if isinstance(value, float | Decimal):
        number = float(value)
        if not math.isfinite(number):
            raise NotValues("The file holds a number a form cannot show.")
        return number
    if isinstance(value, Mapping):
        return {_text(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return str(value)


def _text(key: object) -> str:
    if isinstance(key, bool):
        return "true" if key else "false"
    if isinstance(key, float | Decimal):
        number = float(key)
        return str(int(number)) if number.is_integer() else repr(number)
    return str(key)


def _at(values: Any, path: Path) -> tuple[Any, Any] | None:
    """The mapping holding the part at `path`, and its key."""
    for step in path[:-1]:
        values = values.get(step) if isinstance(values, Mapping) else None
    return (values, path[-1]) if isinstance(values, Mapping) else None


def _listed(values: Any, path: Path, name: str, value: str | None) -> None:
    found = _at(values, path)
    if found is None:
        return
    holder, key = found
    part = holder.get(key)
    if not isinstance(part, Mapping):
        return
    if value is None and not all(
        isinstance(item, Mapping) and name not in item for item in part.values()
    ):
        return
    holder[key] = [
        {name: entry, **item} if value is None else {name: entry, value: item}
        for entry, item in part.items()
    ]


def _keyed(values: Any, path: Path, name: str, value: str | None) -> list[Problem]:
    found = _at(values, path)
    if found is None:
        return []
    holder, key = found
    part = holder.get(key)
    if not isinstance(part, list):
        return []
    mapping = Ordered()
    problems: list[Problem] = []
    for entry in part:
        given = entry.get(name) if isinstance(entry, Mapping) else None
        if not isinstance(given, str):
            problems.append(Problem(path=path, message="Give each one a name."))
            continue
        if given in mapping:
            message = already_listed(given) if given else "Give each one a name."
            problems.append(Problem(path=(*path, given), message=message))
            continue
        if value is None:
            mapping[given] = {k: v for k, v in entry.items() if k != name}
            continue
        extra = sorted(set(entry) - {name, value})
        if extra:
            problems.append(
                Problem(path=(*path, given), message=f"{extra[0]} is not part of this entry.")
            )
        mapping[given] = entry.get(value)
    holder[key] = mapping
    return problems


UNWRITABLE = (
    "These settings cannot be saved from the form without losing part of the file. "
    "Change them in the stored settings."
)


def written_values(content: bytes, values: Mapping[str, Any]) -> bytes:
    """The file `content` with `values` as its settings; `Rejected` for values
    over `MAX_FILE` as JSON, `InvalidDefinition` when an entry's name repeats,
    or the values cannot be written into it."""
    _sized(values)
    settings = settings_of(values)
    try:
        return write_values(content.decode(), settings).encode()
    except Unwritable, UnicodeDecodeError:
        raise InvalidDefinition(CONTEST_FILE, [Problem(path=(), message=UNWRITABLE)]) from None


def _sized(values: Mapping[str, Any]) -> None:
    size = 0
    for chunk in json.JSONEncoder(default=str).iterencode(values):
        size += len(chunk.encode())
        if size > MAX_FILE:
            most = MAX_FILE // 1024
            raise Rejected(f"Settings can be at most {most} KB. Make them smaller.")

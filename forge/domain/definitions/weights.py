"""A fold's `weights` keys as the values they name: a request's keys are
text, as JSON's are, so each is given back the type of the repeated input's
value it names."""

import copy
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from forge.domain.yaml_writer import same


def retyped(request: Mapping[str, Any]) -> dict[str, Any]:
    """`request` with each `weights` key the type of the value it names."""
    settings = copy.deepcopy(dict(request))
    _retype_weights(settings)
    return settings


def _retype_weights(settings: dict[str, Any]) -> None:
    """Each `weights` key a fold names a repeated input's value by, as that
    value's own type: the number 1 for a number input's 1, not the text."""
    repeated = _repeated(settings.get("repeat"))
    scoring = settings.get("scoring")
    formulas = scoring.get("values") if isinstance(scoring, Mapping) else None
    if not isinstance(formulas, Mapping):
        return
    for node in _nodes(formulas):
        weights = node.get("weights")
        if not isinstance(weights, Mapping):
            continue
        node["weights"] = {
            name: (
                {_typed(key, repeated.get(name, [])): w for key, w in table.items()}
                if isinstance(table, Mapping)
                else table
            )
            for name, table in weights.items()
        }


def _nodes(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _nodes(item)
    elif isinstance(value, list):
        for item in value:
            yield from _nodes(item)


def _repeated(axes: object) -> dict[str, list[object]]:
    found: dict[str, list[object]] = {}
    if not isinstance(axes, list):
        return found
    for axis in axes:
        if not isinstance(axis, Mapping):
            continue
        inputs, rows = axis.get("inputs"), axis.get("tuples")
        if not isinstance(inputs, list) or not isinstance(rows, list):
            continue
        for row in rows:
            for column, name in enumerate(inputs):
                if isinstance(row, Mapping):
                    cell = row.get(name)
                elif isinstance(row, list):
                    cell = row[column] if column < len(row) else None
                else:
                    cell = row if len(inputs) == 1 else None
                if isinstance(name, str):
                    found.setdefault(name, []).append(cell)
    return found


def _typed(key: object, given: Sequence[object]) -> object:
    if not isinstance(key, str):
        return key
    for value in given:
        if isinstance(value, bool):
            if key == ("true" if value else "false"):
                return value
        elif isinstance(value, int | float) and same(_number(key), value):
            return value
    return key


def _number(text: str) -> Decimal | None:
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None

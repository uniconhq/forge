"""A contest's settings as a form's values and back: named lists for the
leaderboards and their columns, and JSON numbers.
"""

from decimal import Decimal

import pytest

from forge.domain.settings_values import NotValues, settings_of, values_of, written_values
from forge.domain.yaml_models import InvalidDefinition, load_yaml


def test_leaderboards_and_columns_are_named_lists_and_numbers_are_json() -> None:
    data = {
        "limit": Decimal("1.5"),
        "leaderboards": {"main": {"columns": {"total": {"block": "sum"}}}},
    }

    values = values_of(data)

    assert values == {
        "limit": 1.5,
        "leaderboards": [
            {"key": "main", "columns": [{"name": "total", "formula": {"block": "sum"}}]}
        ],
    }
    assert settings_of(values)["leaderboards"] == data["leaderboards"]


def test_a_board_holding_a_key_called_key_stays_a_mapping() -> None:
    data = {"leaderboards": {"main": {"key": "x"}}}

    assert values_of(data) == data


def test_a_number_json_cannot_carry_is_not_values() -> None:
    with pytest.raises(NotValues):
        values_of({"limit": Decimal("Infinity")})


def test_columns_with_two_entries_of_one_name_are_refused_at_that_name() -> None:
    with pytest.raises(InvalidDefinition) as refused:
        settings_of(
            {
                "leaderboards": [
                    {
                        "key": "main",
                        "columns": [{"name": "a", "formula": 1}, {"name": "a", "formula": 2}],
                    }
                ]
            }
        )

    assert [problem["path"] for problem in refused.value.errors] == [
        ("leaderboards", "main", "columns", "a")
    ]


def test_values_written_into_a_file_read_back_as_the_values() -> None:
    content = b"name: A  # the name\nleaderboards:\n  main:\n    title: Main  # one\n"
    values = values_of(load_yaml(content))
    values["leaderboards"].append({"key": "rest", "title": "Rest"})

    written = written_values(content, values)

    assert written == content + b"  rest: {title: Rest}\n"


def test_values_that_cannot_be_written_are_refused_at_the_file() -> None:
    with pytest.raises(InvalidDefinition) as refused:
        written_values(b"- a\n", {"name": "A"})

    assert [problem["path"] for problem in refused.value.errors] == [()]


def test_two_boards_with_no_key_or_a_column_with_more_are_refused() -> None:
    with pytest.raises(InvalidDefinition) as refused:
        settings_of(
            {
                "leaderboards": [
                    {"key": "", "title": "A"},
                    {"key": "", "title": "B"},
                    {"key": "b", "columns": [{"name": "a", "formula": 1, "extra": 5}]},
                ]
            }
        )

    assert [(p["path"], p["message"]) for p in refused.value.errors] == [
        (("leaderboards", ""), "Give each one a name."),
        (("leaderboards", "b", "columns", "a"), "extra is not part of this entry."),
    ]

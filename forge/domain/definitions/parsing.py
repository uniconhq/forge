from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import ValidationError

from forge.domain.definitions.basics import (
    CONTEST_FILE,
    STARTER_STATEMENT,
    STATEMENT_FILE,
    TASK_FILE,
    _yaml_text,
)
from forge.domain.definitions.contest import ContestDefinition
from forge.domain.definitions.retired_keys import CONTEST_RETIRED
from forge.domain.definitions.task import ENTRANT, FILE_CEILING, Form, TaskDefinition
from forge.domain.definitions.weights import retyped
from forge.domain.yaml_models import (
    Path,
    Problem,
    is_number,
    load_mapping,
    problems_of,
    read_time,
    shape_problems,
    validate,
)


def parse_contest(text: bytes | str) -> ContestDefinition:
    """The `contest.yaml` in `text`. Raises `InvalidDefinition` listing every
    problem with its YAML path.
    """
    document = load_mapping(CONTEST_FILE, text)
    return validate(ContestDefinition, CONTEST_FILE, document, CONTEST_RETIRED)


def parse_task(text: bytes | str) -> TaskDefinition:
    """The task request written as YAML in `text`, as `task_of` reads it."""
    return task_of(load_mapping(TASK_FILE, text))


def task_of(request: Mapping[str, Any]) -> TaskDefinition:
    """The task request (6.7). A task with no `scoring`, or `scoring` left
    empty, is refused at that key. Raises `InvalidDefinition` listing every
    problem with its path.
    """
    document = retyped(request)
    if "scoring" in document and document["scoring"] is None:
        # A scoring left empty is none, which no task can be.
        del document["scoring"]
    return validate(TaskDefinition, TASK_FILE, document)


CONTEST_ADMIN_KEYS = ("name", "description", "state", "visibility", "registration")
TASK_ADMIN_KEYS = ("name", "submissions")
ADMIN_ONLY_FILES = (STATEMENT_FILE,)
_ADMIN_ONLY_WORDS = {
    "name": "the name",
    "description": "the description",
    "state": "whether the contest is open",
    "visibility": "who can see the contest",
    "registration": "registration",
    "submissions": "the submission limits",
    STATEMENT_FILE: "the statement",
}


def admin_only_refusal(scope: str, keys: list[str]) -> str:
    """The sentence refusing a manager's change to admin-only `keys` at the
    scope named `scope`, each key named by what it is.
    """
    named = [_ADMIN_ONLY_WORDS.get(key, key) for key in keys]
    listed = named[0] if len(named) == 1 else f"{', '.join(named[:-1])} and {named[-1]}"
    return f"Only an admin of {scope} can change {listed}. Ask one of them to make this change."


_MISSING = object()


def admin_only_changes(
    kind: Literal["contest", "task"], old: Mapping[str, Any], new: Mapping[str, Any]
) -> list[str]:
    """The admin-only top-level keys whose values differ between `old` and
    `new`, in the order the keys are listed. A key added or removed counts
    as changed.
    """
    keys = CONTEST_ADMIN_KEYS if kind == "contest" else TASK_ADMIN_KEYS
    return [
        key
        for key in keys
        if _compared(old.get(key, _MISSING)) != _compared(new.get(key, _MISSING))
    ]


def _compared(value: object) -> object:
    """`value` with every text that is a date and time with a timezone read
    as that moment, so one time written two ways is the same value.
    """
    if isinstance(value, dict):
        return {key: _compared(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_compared(item) for item in value]
    if isinstance(value, str):
        moment = read_time(value)
        if isinstance(moment, datetime) and moment.tzinfo is not None:
            return moment
    return value


def title_of(title: str | None, name: str) -> str:
    """The title a new contest or task is created with: the one asked for,
    or its name when none is given or the one given is blank, so the starter
    file is valid as written.
    """
    return title if title and title.strip() else name


def stamp(moment: datetime) -> str:
    """A moment as `contest.yaml` writes one, in UTC to the second."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def starter_contest(name: str, now: datetime) -> bytes:
    """The `contest.yaml` a new contest is created with: titled `name`, a
    draft seen by anyone signed in, open to register with manual approval,
    starting on the first full hour at least seven days after `now` and
    running five hours, with no leaderboards and no tasks, since a leaderboard's
    columns read tasks the contest does not have yet.
    """
    week_on = now.astimezone(UTC) + timedelta(days=7)
    start = week_on.replace(minute=0, second=0, microsecond=0)
    if start < week_on:
        start += timedelta(hours=1)
    end = start + timedelta(hours=5)
    return f"""\
# The contest's settings. The format is TASK-FORMAT.md, section 1.1.
name: {_yaml_text(name)}
start: {stamp(start)}
end: {stamp(end)}
state: draft
visibility: signed-in
""".encode()


def starter_task(name: str) -> tuple[dict[str, Any], dict[str, bytes]]:
    """What a new task is created with: a request holding its title `name`
    alone, so its organiser picks the workflow it runs, and a placeholder
    statement (`STARTER_STATEMENT`)."""
    return {"name": name}, {STATEMENT_FILE: STARTER_STATEMENT}


def statement_written(content: bytes | None) -> bool:
    """Whether a task's `statement.md` holds a statement: it is there, it is
    not blank, and it is not the starter's placeholder, compared with its
    spaces and line endings at either end left out.
    """
    if content is None:
        return False
    text = content.decode("utf-8", errors="replace").strip()
    return bool(text) and text != STARTER_STATEMENT.decode().strip()


def request_shape_problems(request: Mapping[str, Any]) -> list[Problem]:
    """Each place a task request holds a key the format has not or a value
    of another kind than it takes there, an entrant input's form details
    among them. A draft may leave anything out, but holds nothing of the
    wrong shape."""
    found = shape_problems(request, TaskDefinition)
    inputs = request.get("inputs")
    for name, given in inputs.items() if isinstance(inputs, dict) else ():
        if isinstance(given, dict) and set(given) == {ENTRANT} and given[ENTRANT] is not None:
            found += shape_problems(given[ENTRANT], Form, ("inputs", name, ENTRANT))
    return found


def form_problems(
    form: Mapping[str, Any], kind: str, workflow_options: tuple[str, ...] | None
) -> list[tuple[Path, str]]:
    """What is wrong with a contestant input's form details, given the
    input's type and, for an enum, the workflow's options; each with its
    path below the input.
    """
    try:
        details = Form.model_validate(form)
    except ValidationError as error:
        return [(problem["path"], problem["message"]) for problem in problems_of(error)]
    return details_problems(details, kind, workflow_options)


def details_problems(
    details: Form, kind: str, workflow_options: tuple[str, ...] | None
) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    allowed = {
        "text": {"label", "default", "parts"},
        "number": {"label", "default", "min", "max", "parts"},
        "boolean": {"label", "default", "parts"},
        "enum": {"label", "default", "options", "parts"},
        "file": {"label", "max_size", "parts"},
        "folder": {"label", "max_size", "parts"},
    }[kind]
    for key in sorted(details.model_fields_set - allowed):
        found.append(
            ((key,), f"A {_KIND_WORDS[kind]} input does not take {_FORM_WORDS[key]}. Remove it.")
        )
    if details.min is not None and details.max is not None and details.max < details.min:
        found.append((("max",), "The maximum must be at least the minimum."))
    if details.max_size is not None and details.max_size > FILE_CEILING:
        found.append((("max_size",), "This must be at most 2GB, the largest file Unicon takes."))
    if details.options is not None and workflow_options is not None:
        extra = [option for option in details.options if option not in workflow_options]
        if extra:
            found.append(
                (
                    ("options",),
                    f"{extra[0]} is not one of the workflow's options, which are "
                    f"{', '.join(workflow_options)}.",
                )
            )
    if details.default is not None and "default" in allowed:
        problem = _default_problem(details, kind, workflow_options)
        if problem is not None:
            found.append((("default",), problem))
    titles: set[str] = set()
    for index, part in enumerate(details.parts or []):
        at: Path = ("parts", index)
        if part.max_size is not None and "max_size" not in allowed:
            found.append(
                ((*at, "max_size"), f"A {_KIND_WORDS[kind]} input's part takes no size. Remove it.")
            )
        elif part.max_size is not None and part.max_size > FILE_CEILING:
            found.append(
                ((*at, "max_size"), "This must be at most 2GB, the largest file Unicon takes.")
            )
        if part.title is not None and part.title in titles:
            found.append(
                (
                    (*at, "title"),
                    f"Another part is already called {part.title}. Choose another title.",
                )
            )
        if part.title is not None:
            titles.add(part.title)
    return found


_KIND_WORDS = {
    "text": "text",
    "number": "number",
    "boolean": "true-or-false",
    "enum": "choice",
    "file": "file",
    "folder": "folder",
}
_FORM_WORDS = {
    "label": "a label",
    "default": "a default",
    "min": "a minimum",
    "max": "a maximum",
    "options": "options",
    "max_size": "a largest size",
    "parts": "parts",
}


def _default_problem(
    details: Form, kind: str, workflow_options: tuple[str, ...] | None
) -> str | None:
    value = details.default
    match kind:
        case "text":
            return None if isinstance(value, str) else "The default must be text."
        case "boolean":
            return None if isinstance(value, bool) else "The default must be true or false."
        case "number":
            if not is_number(value):
                return "The default must be a number."
            if details.min is not None and value < details.min:
                return "The default must be at least the minimum."
            if details.max is not None and value > details.max:
                return "The default must be at most the maximum."
            return None
        case "enum":
            offered = details.options or workflow_options or ()
            return None if value in offered else f"The default must be one of {', '.join(offered)}."
    return None

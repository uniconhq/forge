import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from forge.domain.content import ConflictToken
from forge.domain.ids import PublicationId, VersionId
from forge.domain.publication_record import Check
from forge.domain.save_effect import SaveEffect
from forge.domain.yaml_models import Problem

SAVE_MESSAGE = "Save"
CHANGED_CONTENT = "new:"
LANDED_UNDER = (
    "Someone else saved this task while yours was being saved, so the task as it now stands "
    "was not checked. Save again to publish it."
)
PIN_ANSWER = "pin"
"""What the answer to a save's question carries when the save moves the
workflow's pin, so only an answer to that question confirms it."""
PIN_MOVED = (
    "This save moves the workflow's pin, so its submissions are graded again on the new "
    "version. Once that regrade runs, its summary lists each value and verdict it changed."
)
REQUEST_MOVED = "The task's settings have changed since they were read."


@dataclass(frozen=True, slots=True)
class RequestEdit:
    """The task request as its editor sends it, whole, and the token it was
    read with (`task_files.request_token`)."""

    request: Mapping[str, Any]
    token: ConflictToken


@dataclass(frozen=True, slots=True)
class Published:
    """A save that published: the publication and its number, whether it
    changed how the task grades and what, what the save says of the task
    beside publishing it, how many submissions it queued to be graded
    again and how many it scored again, and what it did, in the words a
    running contest asks with before a save; `check`, where the
    publication stands while its save row has not let it take over
    (`pipelines.checks`), none otherwise; and
    `regrade`, the regrade it started, for its summary, none when it
    started none now.
    """

    publication: PublicationId
    number: int
    grading_changed: bool
    changes: tuple[str, ...]
    notes: tuple[str, ...]
    regraded: int
    rescored: int
    effect: SaveEffect
    check: Check | None = None
    regrade: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class Preparing:
    preparation: uuid.UUID
    version: VersionId
    status: Literal["preparing"] = "preparing"


@dataclass(frozen=True, slots=True)
class Draft:
    """A save kept as a draft: the version its files were written as, and
    either the errors that kept it from being published, each at its YAML
    path, or, for a valid save kept as a draft, what it would have changed
    about how the task grades.
    """

    version: VersionId
    errors: tuple[Problem, ...]
    held_back: tuple[str, ...]

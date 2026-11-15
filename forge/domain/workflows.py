"""Workflows and primitives as the port describes them. A workflow is an
arrangement of grading steps owned by an org or a user, and public; a
primitive is one grading step, defined by the platform alone.
"""

from dataclasses import dataclass
from datetime import datetime

from forge.domain.ids import PrimitiveId, WorkflowId

MAX_DEPTH = 4
"""The most workflows a chain of calls below a workflow may hold: Forgejo
runs at most 5 below the file it starts, and a task's file calls the first."""


@dataclass(frozen=True, slots=True)
class Yanked:
    reason: str
    at: datetime
    by: int


@dataclass(frozen=True, slots=True)
class Workflow:
    id: WorkflowId
    key: str
    owner: str
    name: str
    stars: int
    versions: tuple[str, ...]
    description: str = ""


@dataclass(frozen=True, slots=True)
class Primitive:
    id: PrimitiveId
    name: str
    versions: tuple[str, ...]

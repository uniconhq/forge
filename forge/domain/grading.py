"""Grading as the package and the port describe it: where one grading of one
submission stands, the run the CI holds for it, what that run reads as,
and the clocks a grading keeps to.

A grading is one run of its task's `grade.yml`, `save.yml` for a save
row or `score.yml` for a score row, dispatched once at the publication's
version (`Dispatch`) with its `run` input (`RunInput`). The CI gives back
the run's id and number (`Run`). Once the run has ended (`RunState.ended`), forge reads each
step's artifact itself (`forge.services.run_read`).

What a pipeline's steps may take is their time limits summed with a margin
for each container and one for the run (`wall_of`), which a save refuses
above `WALL_CEILING` (`forge.domain.run_plan`).

A plan must also fit a machine: every step's memory and GPUs within what the
machines a task may run on have, and no step reaching the network on a
machine that gives none. Every task runs on the platform's machines
(`run_machine`), no GPU and no network.

A grading ends by the sweep (`forge.services.gradings.sweep`): once its
run has ended and forge has read it, or as a system error when it was
`queued` past `START_WAIT`, or its run never began on a machine or is
gone. The CI times each job; forge's only clocks are `START_WAIT` and
`MACHINE_WAIT`.

A grading that ends in `system_error` is tried again once by itself. The
attempt that makes is marked `automatic`, and one so marked is not tried
again by itself, so a second failure waits for staff. Staff end it by
retrying it, as often as they like, or, when a retry would only repeat the
fault, by cancelling it with a sentence its contestant reads
(`cancel_reason`, at most `CANCEL_REASON_MAX` characters), which ends its
submission for good: it is graded again by nothing.

Of a submission's attempts, the latest that finished with a result counts,
until a newer one finishes with one: a failure or a cancel never takes a
result away, and a cancel voids only a submission that never had one.

A delayed submission, one with no result whose latest attempt failed, is
graded again only while its entrant has room under the task's
`submissions.max` (`room`): its submissions with a result, those waiting
that are not delayed, and the delayed ones made before it, fewer than the
most, so the first `max` to get a result are the ones that count. Without
room the new attempt ends `over_limit` at once, run by nothing.
"""

import math
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from forge.domain import exact_json
from forge.domain.errors import InvalidReason
from forge.domain.ids import OrgId, PublicationId, RunId, SubmissionId, VersionId

CHECKOUT_ALLOWANCE = timedelta(minutes=4)
"""What a step's job is allowed for its checkout, on top of its wall time."""
WALL_CEILING = timedelta(minutes=25)
BASE_WALL = timedelta(seconds=60)
STEP_OVERHEAD = timedelta(seconds=15)
START_WAIT = timedelta(minutes=5)
MACHINE_WAIT = timedelta(hours=2)
NEVER_STARTED = "The grading never started."
NEVER_BEGAN = "The grading's run never began on a machine."
GONE = "The grading's run is gone from the grading service."

GRADE_FILE = "grade.yml"
SAVE_FILE = "save.yml"
SCORE_FILE = "score.yml"
WORKFLOW_FILES = {"grading": GRADE_FILE, "save": SAVE_FILE, "score": SCORE_FILE}
"""The file a grading row's run runs, by the row's pipeline."""
EXEC_LABEL = "unicon-exec-{slot}"
"""The label of the machines of one slot size."""
SLOT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
"""A slot's name, a label's value as a machine's agent declares it."""


@dataclass(frozen=True, slots=True)
class Slot:
    """One size of a grading machine's slots: its name, which its machines'
    label carries (`EXEC_LABEL`), its cores, and its memory in megabytes.
    The sizes are one table in deploy's settings (`machine/slots.json`),
    which the forge reads as `UNICON_SLOT_SIZES`.
    """

    name: str
    cores: int
    memory_mb: int


@dataclass(frozen=True, slots=True)
class Machine:
    """The most one step may ask of a machine: memory in megabytes, GPU
    devices, and whether it may reach the network; and the sizes of the
    slots a task's pipelines run in, smallest first.
    """

    memory_mb: int
    gpus: int
    network: bool
    slots: tuple[Slot, ...] = ()


PLATFORM_MACHINE = Machine(memory_mb=16384, gpus=0, network=False)
"""What a machine of the platform's pool gives one step where no slot sizes
are known: 16 GB of memory, no GPU and no network."""


def run_machine(slots: Collection[Slot]) -> Machine:
    """What a task's step may take on the platform's machines: the
    biggest slot's memory, no GPU and no network, with every slot, smallest
    first, for the planner to fit each pipeline in one."""
    ordered = tuple(sorted(slots, key=lambda slot: slot.memory_mb))
    return Machine(memory_mb=ordered[-1].memory_mb, gpus=0, network=False, slots=ordered)


@dataclass(frozen=True, slots=True)
class Dispatch:
    """What one grading's run is started with; `results` is the link a
    score row's `fetch` reads."""

    grading: uuid.UUID
    org: OrgId
    publication: PublicationId
    workflow: str
    submission: SubmissionId | None
    submission_version: VersionId | None
    results: str | None = None


@dataclass(frozen=True, slots=True)
class Run:
    """A run the CI started: its id, and its number among its task's runs."""

    id: RunId
    number: int


DONE_STATUSES = frozenset({"success", "failure", "cancelled", "skipped"})
"""The statuses of a run whose every job is done (Forgejo's `DoneStatuses`)."""


@dataclass(frozen=True, slots=True)
class RunState:
    """Where the CI has a run: its status, when a machine first began it,
    none until then, and when its status last changed."""

    status: str
    started: datetime | None
    updated: datetime

    def ended(self, now: datetime) -> bool:
        """Whether the run is over: done, or quiet for `MACHINE_WAIT`, which
        no healthy grading is, since `updated` moves only with the status."""
        return self.status in DONE_STATUSES or now >= self.updated + MACHINE_WAIT


DISPATCH_INPUT_MAX = 64 * 1024
"""The most bytes forge sends as one dispatch input."""


@dataclass(frozen=True, slots=True)
class RunInput:
    """What a run takes beside its files, as its `run` input: its runs' ids
    in the task's order, which the files' per-run values line up with, the
    ones done first (#649), as the released split says when the grading
    takes it, the slot its machines' label names, and each step job's
    minutes and memory in MB by its path."""

    runs: Sequence[str]
    early: Sequence[str]
    exec_slot: str
    minutes: Mapping[str, int]
    memory: Mapping[str, int]

    def text(self, submission_repo: str, submission_commit: str) -> str:
        """The `run` input, the submission's repo and commit empty for a
        save. `ValueError` past `DISPATCH_INPUT_MAX`, or for a slot not
        named as a slot is."""
        if not SLOT_NAME.fullmatch(self.exec_slot):
            raise ValueError(f"{self.exec_slot!r} is not a slot's name")
        found = exact_json.dumps(
            {
                "submission_repo": submission_repo,
                "submission_commit": submission_commit,
                "exec_slot": self.exec_slot,
                "minutes": dict(self.minutes),
                "memory": dict(self.memory),
                "runs": list(self.runs),
                "early": list(self.early),
            }
        )
        if len(found.encode()) > DISPATCH_INPUT_MAX:
            raise ValueError(f"the run input is over {DISPATCH_INPUT_MAX} bytes")
        return found


@dataclass(frozen=True, slots=True)
class Artifact:
    """One artifact of a run as the CI lists it: its id, name, size in
    bytes, and whether it has expired."""

    id: int
    name: str
    size: int
    expired: bool = False


class GradingStatus(StrEnum):
    """Where one grading stands. `queued` waits for its run to be started,
    which happens as soon as the request that made it commits; `dispatched`
    is held by the CI, waiting for a machine; `running` has had a job of its
    run taken by a machine. It ends `done` with a result, `system_error`, a
    grading that failed for a reason of the platform's, never a grade: its
    run could not be started, never began, is gone, or a step of it gave
    nothing or what it gave did not read;
    `cancelled`, by staff ending one in `system_error`, or
    by a rejudge replacing one still being graded; or `over_limit`, made to
    grade a delayed submission again and ended at once, run by nothing,
    since its entrant had no room left under the task's `submissions.max`.
    """

    QUEUED = "queued"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    DONE = "done"
    CANCELLED = "cancelled"
    SYSTEM_ERROR = "system_error"
    OVER_LIMIT = "over_limit"


STATUS_WORDS = {
    GradingStatus.QUEUED: "is waiting to start",
    GradingStatus.DISPATCHED: "is starting",
    GradingStatus.RUNNING: "is being graded",
    GradingStatus.DONE: "has finished",
    GradingStatus.CANCELLED: "is already cancelled",
    GradingStatus.SYSTEM_ERROR: "failed with a system error",
    GradingStatus.OVER_LIMIT: "was over the submission limit",
}


UNFINISHED = (GradingStatus.QUEUED, GradingStatus.DISPATCHED, GradingStatus.RUNNING)
FINISHED = (
    GradingStatus.DONE,
    GradingStatus.CANCELLED,
    GradingStatus.SYSTEM_ERROR,
    GradingStatus.OVER_LIMIT,
)
WAITING = (GradingStatus.QUEUED, GradingStatus.DISPATCHED)
"""The statuses of a grading waiting for a machine to begin it, which a
contest's queue depth counts."""


CANCEL_REASON_MAX = 500
"""The longest sentence staff cancel a grading with: a few lines its
contestant reads."""


def cancel_reason(reason: str) -> str:
    """The sentence a grading is cancelled with, trimmed. `InvalidReason`
    when it is empty or longer than `CANCEL_REASON_MAX`.
    """
    trimmed = reason.strip() if isinstance(reason, str) else ""
    if not trimmed:
        raise InvalidReason("Give a reason, so the entrant knows why.")
    if len(trimmed) > CANCEL_REASON_MAX:
        raise InvalidReason(f"A reason can be at most {CANCEL_REASON_MAX} characters. Shorten it.")
    return trimmed


class Place(StrEnum):
    """Where one of an entrant's submissions to a task stands against the
    task's `submissions.max`: it `holds` a place, having a result or
    waiting for one while not delayed; it is `delayed`, with no result and
    its latest attempt failed, holding none while it waits; or it holds
    `none`, void or over the limit.
    """

    HOLDS = "holds"
    DELAYED = "delayed"
    NONE = "none"


def room(places: Mapping[int, Place], limit: int, asking: Collection[int]) -> frozenset[int]:
    """Which of `asking`, an entrant's submissions to a task by number, each
    delayed or over the limit, may be graded again under a `submissions.max`
    of `limit`, `places` saying where each of the entrant's submissions to
    the task stands. The places held count first; then the delayed ones,
    those asked for among them, and those over the limit asked for, take
    what is left in the order they were made, so the earliest count: one
    delayed and not asked for keeps its place for its own retry.
    """
    asked = set(asking)
    holding = sum(
        1 for number, place in places.items() if place is Place.HOLDS and number not in asked
    )
    found: set[int] = set()
    for number in sorted(
        number for number, place in places.items() if number in asked or place is Place.DELAYED
    ):
        if holding >= limit:
            break
        holding += 1
        if number in asked:
            found.add(number)
    return frozenset(found)


def wall_of(time_ms: Collection[int]) -> int:
    """How long a run of containers with these time limits may take, in
    seconds: the limits summed, with a margin for each container and one for
    the run. A task's plan works it out per pipeline.
    """
    margin = BASE_WALL + STEP_OVERHEAD * len(time_ms)
    return max(1, math.ceil(sum(time_ms) / 1000 + margin.total_seconds()))

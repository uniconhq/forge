"""One grading of one submission. Everything about it is in this row: what
ran, where, its status, and the result as it was returned. Nothing
in the row names a forge object but by the opaque ids the port hands out.

`task_id` and `workspace_id` say whose submission of which task it is, the
entrant's whose workspace it is, and `submitted_by` which of its members
submitted it, none when a reconcile found it at the forge; and
`submission_number` and `submission_version` which one and the exact version
its files went in with, so the CI's run can be pinned to it and checked
against it. `submitted_at` is when the submit was taken, by the package's
clock, which is what a task's rate is counted by. `idempotency_key` is the
key the submit that made the row was sent with, on the row a submit makes
and on no retry or rejudge, unique for a workspace and task.

`queued_at` is when the row was made, by the package's clock. `run_id` is
its run at the CI, which the sweep reads, `run_number` that run's
number among its task's runs, `dispatched_at` when that run was started,
and `started_at` when a machine began that run, as the sweep read it.
`error` is a line for staff about a grading that ended in `system_error`,
kept when staff then cancel it with `cancel_reason`, the sentence its
contestant reads. `automatic` marks the attempt the platform made by
itself when the one before it ended in `system_error`; a failure of an
attempt so marked is not tried again by itself, but waits for staff.
`submission_limit` is the task's `submissions.max` an `over_limit`
attempt ended against, none on any other. `regrade_id` names the regrade
of many (`Regrade`) the attempt belongs to: one it made, or a retry of
one of those; on a score row, the regrade of the grading it scores, or
the one that scored that grading again; none on any other.

A row is one pipeline (`pipeline`): `grading` (#647), `save`, or `score`,
the value programs run for row `scored_id`, or its check `scored_check`.
A grading's result is its own run's alone; its values are its latest
ended score row's. `taken_over_at` is when a save row that passed let its
publication take over, the task graded again when that changed how it
grades; none while that waits. `released_split` says the grading takes
its plan's released split (`RunPlan.for_split`): it was made while the
task's results were released, and its retries keep what their grading
was made with.
"""

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    UniqueConstraint,
    and_,
    func,
    literal_column,
    not_,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from forge.db.base import Base, Timestamped
from forge.domain.grading import UNFINISHED, GradingStatus
from forge.domain.ids import new_id

STATUSES = tuple(status.value for status in GradingStatus)
GRADING: Final = "grading"
SAVE: Final = "save"
SCORE: Final = "score"
PIPELINES = f"pipeline in ('{SAVE}', '{GRADING}', '{SCORE}')"
SWEPT = tuple(status.value for status in (*UNFINISHED, GradingStatus.SYSTEM_ERROR))
"""The statuses of the rows the sweep reads: those it settles and those
whose retry it starts."""
SUBMISSION = (
    f"(pipeline = '{GRADING}') = (submission_id is not null) and (pipeline <> '{GRADING}' or ("
    "workspace_id is not null and submission_number is not null "
    "and submission_version is not null and submitted_at is not null))"
)
SCORED = f"(pipeline = '{SCORE}') = (scored_id is not null)"


class Grading(Base, Timestamped):
    __tablename__ = "gradings"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_id)
    task_id: Mapped[str]
    # Set on a grading row only, which the check `submission` keeps. Typed as
    # set, since every reader of them reads grading rows.
    workspace_id: Mapped[str] = mapped_column(nullable=True)
    submitted_by: Mapped[int | None] = mapped_column(BigInteger)
    submission_id: Mapped[str] = mapped_column(nullable=True)
    submission_number: Mapped[int] = mapped_column(nullable=True)
    submission_version: Mapped[str] = mapped_column(nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(nullable=True)
    publication_id: Mapped[str]
    pipeline: Mapped[str] = mapped_column(server_default=text(f"'{GRADING}'"))
    released_split: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    taken_over_at: Mapped[datetime | None]
    attempt: Mapped[int] = mapped_column(server_default=text("1"))
    idempotency_key: Mapped[str | None]

    status: Mapped[str]
    queued_at: Mapped[datetime] = mapped_column(server_default=func.now())
    result: Mapped[dict[str, Any] | None]
    run_id: Mapped[str | None]
    run_number: Mapped[int | None]

    dispatched_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    error: Mapped[str | None]
    cancel_reason: Mapped[str | None]
    automatic: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    submission_limit: Mapped[int | None]
    regrade_id: Mapped[uuid.UUID | None]
    scored_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("gradings.id"))
    scored_check: Mapped[int | None]

    __table_args__ = (
        CheckConstraint(f"status in {STATUSES}", name="status"),
        CheckConstraint(PIPELINES, name="pipeline"),
        CheckConstraint(SUBMISSION, name="submission"),
        CheckConstraint(SCORED, name="scored"),
        UniqueConstraint("submission_id", "pipeline", "attempt"),
        Index(
            "ix_gradings_publication_id_attempt",
            "publication_id",
            "attempt",
            unique=True,
            postgresql_where=text(f"pipeline = '{SAVE}'"),
        ),
        Index(
            "ix_gradings_scored_id_scored_check_attempt",
            "scored_id",
            "scored_check",
            "attempt",
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text(f"pipeline = '{SCORE}'"),
        ),
        Index("ix_gradings_workspace_id", "workspace_id"),
        Index("ix_gradings_task_id_workspace_id", "task_id", "workspace_id"),
        Index("ix_gradings_regrade_id", "regrade_id"),
        Index("ix_gradings_status", "status", postgresql_where=text(f"status in {SWEPT}")),
        Index(
            "ix_gradings_idempotency_key",
            "workspace_id",
            "task_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key is not null"),
        ),
    )


FRONT = Grading.pipeline == GRADING
"""The rows that grade a submission: not a save or a score row, which has
none."""


def _failing(holds: str, items: str) -> str:
    """A path to each of `items` for which `holds` is false or unknown,
    unknown being a value of another type, so it fails as in Python."""
    return f"{items} ? (!({holds}) || ({holds}) is unknown)"


PASSED = and_(
    Grading.status == GradingStatus.DONE,
    *(
        not_(func.jsonb_path_exists(Grading.result, literal_column(f"'{path}'::jsonpath")))
        for path in (
            _failing('@.verdict == "accepted" || @.verdict == "skipped"', "$.runs[*]"),
            _failing('@ == "accepted"', "$.once.outcomes.*"),
            _failing("@.passed == true", "$.checks[*]"),
        )
    ),
)
"""The rows `done` whose result accepts every run, a skipped one among
them, every step done once, and whose every check got what it expects,
exactly as `step_data.all_accepted` tells it: a save row that lets its
publication take over. A run with no verdict, or a check whose `passed`
is missing or not `true`, fails it as it does in Python."""

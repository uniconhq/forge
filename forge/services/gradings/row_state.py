import uuid
from collections.abc import Iterable

from sqlalchemy import and_

from forge.db.tables import Grading
from forge.domain.errors import NotFound
from forge.domain.grading import (
    GradingStatus,
)
from forge.domain.ids import TaskId
from forge.log import get_logger
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services.gradings.lookups import find
from forge.services.gradings.records import NO_SUCH_GRADING

log = get_logger(__name__)


def has_result(row: Grading) -> bool:
    """Whether an attempt finished with a result, one its submission may
    count: `GOOD` told on a row in hand.
    """
    return row.status == GradingStatus.DONE and row.result is not None


HAS_RESULT = and_(Grading.status == GradingStatus.DONE, Grading.result.is_not(None))
"""`good` told in a query."""


def latest_with_result(attempts: Iterable[Grading]) -> Grading | None:
    """The latest of one submission's attempts that finished with a result,
    the one the submission counts, or none while none has.
    """
    return max(
        (other for other in attempts if has_result(other)),
        key=lambda other: other.attempt,
        default=None,
    )


def previous_with_result(attempts: Iterable[Grading], row: Grading) -> Grading | None:
    """The latest attempt of `row`'s submission before it that finished
    with a result, or none.
    """
    return latest_with_result(other for other in attempts if other.attempt < row.attempt)


@action
async def task_of(ctx: Context, grading: uuid.UUID) -> TaskId:
    """The task a grading is of, the scope the host's guard checks an
    organiser at before a control that names only the grading. `NotFound`
    for no such grading.
    """
    row = await find(ctx, grading)
    if row is None:
        raise NotFound(NO_SUCH_GRADING)
    return TaskId(row.task_id)

"""A grading that ends in `system_error` is tried again once by itself
(#442): the sweep that reads a run or settles a grading starts the retry
once its unit of work commits, in the background, and a start
that fails is retried by the first sweep a minute after; a read starts
nothing. The new attempt is marked `automatic`, a second failure waits for
staff, and staff retry as often as they like, each staff attempt that
fails getting its one retry by itself. Two retries by itself of one
grading at once make one attempt, and a staff cancel or retry before it
leaves it nothing to do. While the retry runs, a submission with no result
reads as queued or grading again, and once its second failure waits, as
delayed, counted among the contest's failed gradings. Each new attempt
starts a run of its own.
"""

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from forge.db.tables import Grading
from forge.domain.errors import Conflict, Unavailable
from forge.domain.grading import MACHINE_WAIT, NEVER_BEGAN, GradingStatus, Run
from forge.domain.ids import RunId
from forge.domain.roles import Role, Scope
from forge.domain.submission_state import SubmissionState
from forge.domain.submissions import SubmittedInput
from forge.runtime.setup import Setup
from forge.services import gradings, submissions
from forge.services.gradings import NO_ANSWER, NO_RUN, START_RETRY_WAIT
from forge.services.run_read import NOTHING
from forge.settings import Settings
from forge.testing import APP_URL, FORGE_URL, FakeClock
from tests.services.conftest import RUNNING, SPRING, Acme, Entered, organiser, upload, write_contest
from tests.services.test_run_read import _report, _step, _to_run

SOURCE = b"print(sum(map(int, input().split())))\n"
SUM = Scope("acme", "spring", "sum")
CRASHED = "The step check wrote no outcome."


@pytest.fixture
def settings(migrated_database_url: str) -> Settings:
    return Settings.for_tests(
        database_url=migrated_database_url,
        public_url=APP_URL,
        forge_public_url=FORGE_URL,
        retry_failed=True,
    )


async def _submit(setup: Setup, acme: Acme, entered: Entered, key: str = "key-0001-aaaa") -> None:
    made = await upload(setup, acme.fake, entered.session, entered.task, SOURCE)
    await submissions.submit(
        setup,
        entered.session,
        entered.task,
        {
            "code": SubmittedInput(uploads=(made.id,)),
            "language": SubmittedInput(value="python"),
        },
        idempotency_key=key,
    )
    await setup.settle()


async def _rows(setup: Setup) -> list[Grading]:
    async with setup.unit_of_work() as ctx:
        return list(
            (
                await ctx.db.execute(
                    select(Grading)
                    .where(Grading.pipeline != "save")
                    .order_by(Grading.submission_number, Grading.attempt)
                )
            ).scalars()
        )


async def _first_step(setup: Setup, row: Grading) -> str:
    """The name of the first step the grading's pipeline runs."""
    [first, *_] = await _to_run(setup, row.id, "grading")
    return first


async def _fail(setup: Setup, acme: Acme, row: Grading) -> GradingStatus:
    """The grading's first step wrote an `outputs.json` that does not read
    and the sweep read it, a system error, and whatever that started in
    the background has finished.
    """
    step = await _first_step(setup, row)
    await _step(setup, acme, row.id, "grading", step, lambda job: {"outputs.json": b"{"})
    status = await _report(setup, row.id, "grading")
    await setup.settle()
    return status


async def _told(setup: Setup, entered: Entered) -> Any:
    found = (await submissions.one(setup, entered.session, entered.task, 1)).grading
    await setup.settle()
    assert found is not None
    return found


async def test_a_failure_the_ci_reports_is_retried_once_by_itself(
    setup: Setup, acme: Acme, entered: Entered
) -> None:
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)

    assert await _fail(setup, acme, first) == GradingStatus.SYSTEM_ERROR

    old, new = await _rows(setup)
    assert (old.id, old.status, old.automatic) == (first.id, GradingStatus.SYSTEM_ERROR, False)
    assert (new.attempt, new.status, new.automatic) == (2, GradingStatus.DISPATCHED, True)
    assert new.publication_id == old.publication_id
    told = await _told(setup, entered)
    assert (told.attempt, told.status) == (2, SubmissionState.GRADING)
    manager = await organiser(setup, acme.fake, 7, SUM, Role.MANAGER)
    listed = {
        entry.grading.attempt: entry.grading
        for entry in await gradings.list_gradings(setup, manager, entered.task)
    }
    assert (listed[2].automatic, listed[1].automatic) == (True, False)


async def test_a_second_failure_waits_for_staff_and_reads_as_delayed(
    setup: Setup, acme: Acme, entered: Entered
) -> None:
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _fail(setup, acme, first)
    _, second = await _rows(setup)

    await _fail(setup, acme, second)

    assert [(row.attempt, row.status) for row in await _rows(setup)] == [
        (1, GradingStatus.SYSTEM_ERROR),
        (2, GradingStatus.SYSTEM_ERROR),
    ]
    told = await _told(setup, entered)
    assert (told.attempt, told.status, told.reason) == (2, SubmissionState.DELAYED, None)
    assert [(run["reports"], run["texts"]) for run in told.runs] == [([], {})]
    observer = await organiser(setup, acme.fake, 7, Scope("acme", "spring"), Role.OBSERVER)
    assert (await gradings.queue_depth(setup, observer, SPRING)).failed == 1
    # Reading it again starts nothing more.
    await _told(setup, entered)
    assert len(await _rows(setup)) == 2


async def test_staff_retry_as_often_as_they_like_each_attempt_retried_once_by_itself(
    setup: Setup, acme: Acme, entered: Entered
) -> None:
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _fail(setup, acme, first)
    _, second = await _rows(setup)
    await _fail(setup, acme, second)
    manager = await organiser(setup, acme.fake, 7, SUM, Role.MANAGER)

    third = await gradings.retry(setup, manager, second.id)
    await setup.settle()
    assert (third.attempt, third.automatic) == (3, False)
    *_, made = await _rows(setup)
    await _fail(setup, acme, made)

    *_, fourth = await _rows(setup)
    assert (fourth.attempt, fourth.status, fourth.automatic) == (
        4,
        GradingStatus.DISPATCHED,
        True,
    )
    await _fail(setup, acme, fourth)
    again = await gradings.retry(setup, manager, fourth.id)
    await setup.settle()
    assert again.attempt == 5


async def test_a_grading_the_sweep_finds_overdue_is_retried_by_itself_and_ended_saying_why(
    setup: Setup, acme: Acme, entered: Entered, clock: FakeClock
) -> None:
    await _submit(setup, acme, entered)
    clock.advance(MACHINE_WAIT)

    # A read finds it waiting and starts nothing.
    assert (await _told(setup, entered)).status == SubmissionState.GRADING
    await gradings.sweep(setup)
    await setup.settle()

    old, new = await _rows(setup)
    assert (old.status, old.error) == (GradingStatus.SYSTEM_ERROR, NEVER_BEGAN)
    assert (new.attempt, new.automatic, new.status) == (2, True, GradingStatus.DISPATCHED)
    assert (await _told(setup, entered)).status == SubmissionState.GRADING


async def test_a_run_quiet_with_nothing_uploaded_is_retried_by_itself_once_the_sweep_finds_it(
    setup: Setup, acme: Acme, entered: Entered, clock: FakeClock
) -> None:
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    run = RunId(str(first.run_id))
    step = await _first_step(setup, first)
    acme.fake.ci.begin(run)
    clock.advance(MACHINE_WAIT)

    await gradings.sweep(setup)
    await setup.settle()

    old, new = await _rows(setup)
    assert (old.status, old.error) == (GradingStatus.SYSTEM_ERROR, NOTHING.format(step=step))
    assert (new.attempt, new.automatic) == (2, True)


async def test_a_start_that_fails_is_retried_by_the_first_sweep_a_minute_after(
    setup: Setup, acme: Acme, entered: Entered, clock: FakeClock
) -> None:
    acme.fake.ci.refuse_starts = 1

    await _submit(setup, acme, entered)
    clock.advance(START_RETRY_WAIT - timedelta(seconds=1))
    await _swept(setup)

    (only,) = await _rows(setup)
    assert (only.status, only.error) == (GradingStatus.SYSTEM_ERROR, NO_RUN)
    clock.advance(timedelta(seconds=1))
    await _swept(setup)
    old, new = await _rows(setup)
    assert (old.id, old.status, old.run_id) == (only.id, GradingStatus.SYSTEM_ERROR, None)
    assert (new.attempt, new.automatic, new.status) == (2, True, GradingStatus.DISPATCHED)
    assert acme.fake.ci.runs[RunId(str(new.run_id))].dispatch.grading == new.id


async def test_a_retry_that_cannot_start_either_waits_for_staff(
    setup: Setup, acme: Acme, entered: Entered, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    async def down(*args: Any, **kwargs: Any) -> Run:
        raise Unavailable("the CI went away")

    monkeypatch.setattr(acme.fake.grading, "start", down)

    await _submit(setup, acme, entered)
    for _ in range(3):
        clock.advance(START_RETRY_WAIT)
        await _swept(setup)

    assert [(row.attempt, row.status, row.error, row.automatic) for row in await _rows(setup)] == [
        (1, GradingStatus.SYSTEM_ERROR, NO_ANSWER, False),
        (2, GradingStatus.SYSTEM_ERROR, NO_ANSWER, True),
    ]


async def _swept(setup: Setup) -> None:
    await gradings.sweep(setup)
    await setup.settle()


async def _broken(setup: Setup, row: Grading) -> None:
    """The grading written as a system error straight into its row, which
    nothing notices until the sweep.
    """
    async with setup.unit_of_work() as ctx:
        await ctx.db.execute(
            update(Grading)
            .where(Grading.id == row.id)
            .values(status=GradingStatus.SYSTEM_ERROR, error=CRASHED, finished_at=ctx.now)
        )


async def test_two_noticing_one_failure_at_once_make_one_retry(
    setup: Setup, acme: Acme, entered: Entered
) -> None:
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _broken(setup, first)

    async def notice() -> Grading | None:
        async with setup.unit_of_work() as ctx:
            return await gradings.retry_by_itself(ctx, first.id)

    made = await asyncio.gather(notice(), notice(), notice())
    await setup.settle()

    assert len([found for found in made if found is not None]) == 1
    assert [(row.attempt, row.automatic) for row in await _rows(setup)] == [
        (1, False),
        (2, True),
    ]


async def test_many_sweeps_finding_one_failure_together_start_one_retry(
    setup: Setup, acme: Acme, entered: Entered, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _broken(setup, first)

    started: list[object] = []
    real = gradings.watchdog.retry_by_itself

    async def counted(ctx: Any, grading: Any) -> Grading | None:
        started.append(grading)
        return await real(ctx, grading)

    monkeypatch.setattr(gradings.watchdog, "retry_by_itself", counted)

    await asyncio.gather(*(gradings.sweep(setup) for _ in range(3)))
    await setup.settle()

    # One start among them, not one each that finds nothing left to do.
    assert started == [first.id]
    assert [(row.attempt, row.automatic) for row in await _rows(setup)] == [
        (1, False),
        (2, True),
    ]


READERS = ["entrant's submission", "task's gradings", "queue depth"]


async def _read(setup: Setup, acme: Acme, entered: Entered, reader: str) -> None:
    """The contest read the way `reader` reads it."""
    observer = await organiser(setup, acme.fake, 7, SUM, Role.OBSERVER)
    match reader:
        case "entrant's submission":
            await _told(setup, entered)
        case "task's gradings":
            assert await gradings.list_gradings(setup, observer, entered.task)
        case "queue depth":
            contest = await organiser(setup, acme.fake, 7, Scope("acme", "spring"), Role.OBSERVER)
            await gradings.queue_depth(setup, contest, SPRING)


@pytest.mark.parametrize("reader", READERS)
async def test_a_reader_of_a_failure_starts_no_retry_and_the_sweep_does(
    setup: Setup, acme: Acme, entered: Entered, reader: str
) -> None:
    await write_contest(acme.fake, RUNNING.format(visibility="everyone"))
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _broken(setup, first)

    await _read(setup, acme, entered, reader)
    await setup.settle()
    assert len(await _rows(setup)) == 1
    await _swept(setup)

    assert [(row.attempt, row.automatic) for row in await _rows(setup)] == [
        (1, False),
        (2, True),
    ]


async def test_a_staff_cancel_or_retry_first_leaves_the_retry_by_itself_nothing_to_do(
    setup: Setup, acme: Acme, entered: Entered, clock: FakeClock
) -> None:
    manager = await organiser(setup, acme.fake, 7, SUM, Role.MANAGER)
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _broken(setup, first)
    await gradings.cancel(setup, manager, first.id, "It cannot be graded.")
    clock.advance(timedelta(seconds=31))
    await _submit(setup, acme, entered, key="key-0002-bbbb")
    *_, second = await _rows(setup)
    await _broken(setup, second)
    retried = await gradings.retry(setup, manager, second.id)
    await setup.settle()

    async with setup.unit_of_work() as ctx:
        cancelled = await gradings.retry_by_itself(ctx, first.id)
    async with setup.unit_of_work() as ctx:
        replaced = await gradings.retry_by_itself(ctx, second.id)

    assert (cancelled, replaced) == (None, None)
    rows = await _rows(setup)
    assert [(row.submission_number, row.attempt, row.automatic) for row in rows] == [
        (1, 1, False),
        (2, 1, False),
        (2, 2, False),
    ]
    assert rows[-1].id == retried.id


async def test_a_staff_cancel_beside_the_retry_by_itself_waits_for_it_and_finds_the_new_attempt(
    setup: Setup, acme: Acme, entered: Entered, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = await organiser(setup, acme.fake, 7, SUM, Role.MANAGER)
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _broken(setup, first)
    made = asyncio.Event()
    go_on = asyncio.Event()
    real = gradings.attempt_history._next_attempt

    async def next_attempt(*args: Any, **kwargs: Any) -> Grading:
        found = await real(*args, **kwargs)
        made.set()
        return found

    monkeypatch.setattr(gradings.attempt_history, "_next_attempt", next_attempt)

    async def retry() -> Grading | None:
        async with setup.unit_of_work() as ctx:
            found = await gradings.retry_by_itself(ctx, first.id)
            await go_on.wait()
            return found

    async def cancel() -> None:
        await made.wait()
        cancelling = asyncio.create_task(gradings.cancel(setup, manager, first.id, "Ended."))
        await asyncio.sleep(0.2)
        go_on.set()
        with pytest.raises(Conflict):
            await cancelling

    retried, _ = await asyncio.gather(retry(), cancel())
    await setup.settle()

    assert retried is not None
    assert [(row.attempt, row.status, row.cancel_reason) for row in await _rows(setup)] == [
        (1, GradingStatus.SYSTEM_ERROR, None),
        (2, GradingStatus.DISPATCHED, None),
    ]


async def test_each_new_attempt_starts_a_run_of_its_own(
    setup: Setup, acme: Acme, entered: Entered
) -> None:
    await _submit(setup, acme, entered)
    (first,) = await _rows(setup)
    await _fail(setup, acme, first)
    _, second = await _rows(setup)
    await _fail(setup, acme, second)
    manager = await organiser(setup, acme.fake, 7, SUM, Role.MANAGER)

    await gradings.retry(setup, manager, second.id)
    await setup.settle()

    rows = await _rows(setup)
    assert len({row.run_id for row in rows}) == 3
    assert [acme.fake.ci.runs[RunId(str(row.run_id))].dispatch.grading for row in rows] == [
        row.id for row in rows
    ]
    assert len(acme.fake.calls_to("start")) == 3

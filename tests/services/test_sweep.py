"""The sweep of the gradings: a row whose run a machine began becomes
`running` from the run's start; one `queued` past `START_WAIT` never
started; a run ends at once when it reads done, a run that never began
then never began, and one that began is read; a run quiet for
`MACHINE_WAIT` ends too, never begun when no machine began it; a run the
CI no longer has is gone; one whose run the CI refuses is settled; while
the CI does not answer, every row waits.
A row the sweep settles is retried once by itself, though nobody reads
it, two sweeps at once settle a row once, and a row whose sweep fails
leaves the others settled. A grading whose run never started is retried
by the sweep once `START_RETRY_WAIT` passed, and not once it ended more
than `RETRY_CATCH_UP` ago. A grading's token is kept while it is queued,
dispatched or running and dropped by the sweep once it has ended, also when
it ended with no sweep to see it; a token of a grading forge has no row of
goes too, and while the CI does not list them every token is kept.
"""

import asyncio
import logging
import uuid
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from forge.db.tables import Grading
from forge.domain.errors import Forbidden, PortError, Rejected
from forge.domain.grading import (
    GONE,
    MACHINE_WAIT,
    NEVER_BEGAN,
    NEVER_STARTED,
    START_WAIT,
    GradingStatus,
)
from forge.domain.ids import RunId, TaskId
from forge.runtime.setup import Setup
from forge.services import gradings
from forge.services.gradings import (
    REFUSED,
    RETRY_CATCH_UP,
    UNREAD_RUN,
    sweep,
)
from forge.services.run_read import NOTHING
from forge.settings import Settings
from forge.testing import APP_URL, FORGE_URL, FakeClock, logged
from tests.services.conftest import Acme
from tests.services.test_run_read import Islands, _grading, _islands, _row, _saved


@pytest.fixture
async def islands(setup: Setup, acme: Acme, spring: str) -> Islands:
    return await _islands(setup, acme)


@pytest.fixture
def settings(migrated_database_url: str) -> Settings:
    return Settings.for_tests(
        database_url=migrated_database_url,
        public_url=APP_URL,
        forge_public_url=FORGE_URL,
        retry_failed=True,
    )


async def _dispatched(setup: Setup, acme: Acme, islands: Islands) -> tuple[uuid.UUID, RunId]:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    found = await _row(setup, row)
    assert found.run_id is not None
    return row, RunId(found.run_id)


async def _swept(setup: Setup) -> None:
    await sweep(setup)
    await setup.settle()


async def _attempts(setup: Setup, row: uuid.UUID) -> list[Grading]:
    first = await _row(setup, row)
    async with setup.unit_of_work() as ctx:
        return list(
            await ctx.db.scalars(
                select(Grading)
                .where(Grading.submission_id == first.submission_id)
                .order_by(Grading.attempt)
            )
        )


async def test_a_row_whose_run_a_machine_began_is_running_from_its_start(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock
) -> None:
    row, run = await _dispatched(setup, acme, islands)
    clock.advance(timedelta(seconds=30))
    taken = clock.now()
    acme.fake.ci.begin(run)
    clock.advance(timedelta(seconds=10))

    await _swept(setup)

    found = await _row(setup, row)
    assert (found.status, found.started_at) == (GradingStatus.RUNNING, taken)


async def test_a_row_queued_past_its_wait_never_started(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock
) -> None:
    await _saved(setup, acme, islands)
    acme.fake.unavailable = True
    row = await _grading_queued(setup, islands)
    acme.fake.unavailable = False

    clock.advance(START_WAIT - timedelta(seconds=1))
    await _swept(setup)
    assert (await _row(setup, row)).status == GradingStatus.QUEUED
    clock.advance(timedelta(seconds=1))
    await _swept(setup)

    found = await _row(setup, row)
    assert (found.status, found.error) == (GradingStatus.SYSTEM_ERROR, NEVER_STARTED)


async def _grading_queued(setup: Setup, islands: Islands) -> uuid.UUID:
    """A grading of islands left `queued`, as a start that never ran leaves
    it."""
    async with setup.unit_of_work() as ctx:
        row = Grading(
            task_id=islands.task,
            publication_id=islands.publication,
            pipeline="save",
            attempt=99,
            status=GradingStatus.QUEUED,
            queued_at=ctx.now,
        )
        ctx.db.add(row)
        await ctx.db.flush()
        return row.id


async def test_a_run_no_machine_took_never_began_once_quiet_for_the_machine_wait(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock
) -> None:
    row, _ = await _dispatched(setup, acme, islands)

    clock.advance(MACHINE_WAIT - timedelta(seconds=1))
    await _swept(setup)
    assert (await _row(setup, row)).status == GradingStatus.DISPATCHED
    clock.advance(timedelta(seconds=1))
    await _swept(setup)

    found = await _row(setup, row)
    assert (found.status, found.error) == (GradingStatus.SYSTEM_ERROR, NEVER_BEGAN)


NOTHING_SOLUTION = NOTHING.format(step="solution")
"""Why a grading of islands whose run uploaded nothing ends."""


async def test_a_run_quiet_since_it_began_ends_its_row_and_its_retry_starts_once(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock
) -> None:
    # Nobody reads the row: the sweep alone settles it and starts its retry.
    row, run = await _dispatched(setup, acme, islands)
    acme.fake.ci.begin(run)

    clock.advance(MACHINE_WAIT - timedelta(seconds=1))
    await _swept(setup)
    assert (await _row(setup, row)).status == GradingStatus.RUNNING
    clock.advance(timedelta(seconds=1))
    await _swept(setup)

    first, retry = await _attempts(setup, row)
    assert (first.status, first.error) == (GradingStatus.SYSTEM_ERROR, NOTHING_SOLUTION)
    assert retry.automatic and retry.status == GradingStatus.DISPATCHED
    assert retry.run_id is not None
    clock.advance(MACHINE_WAIT)
    await _swept(setup)
    await _swept(setup)

    attempts = await _attempts(setup, row)
    assert [(each.status, each.automatic) for each in attempts] == [
        (GradingStatus.SYSTEM_ERROR, False),
        (GradingStatus.SYSTEM_ERROR, True),
    ]


@pytest.mark.parametrize("status", ["success", "failure", "cancelled", "skipped"])
@pytest.mark.parametrize("began", [True, False])
async def test_a_run_that_reads_done_is_settled_at_once(
    setup: Setup, acme: Acme, islands: Islands, status: str, began: bool
) -> None:
    row, run = await _dispatched(setup, acme, islands)
    if began:
        acme.fake.ci.begin(run)

    acme.fake.ci.end(run, status)
    await _swept(setup)

    first, retry = await _attempts(setup, row)
    assert (first.status, first.error) == (
        GradingStatus.SYSTEM_ERROR,
        NOTHING_SOLUTION if began else NEVER_BEGAN,
    )
    assert retry.automatic


@pytest.mark.parametrize("status", ["running", "blocked", "waiting"])
async def test_a_run_not_done_is_not_read(
    setup: Setup, acme: Acme, islands: Islands, status: str
) -> None:
    row, run = await _dispatched(setup, acme, islands)
    acme.fake.ci.begin(run)

    acme.fake.ci.end(run, status)
    await _swept(setup)

    assert (await _row(setup, row)).status == GradingStatus.RUNNING
    assert [each for each in acme.fake.calls_to("artifacts") if each.arguments["run"] == run] == []


async def test_a_run_the_ci_no_longer_has_is_gone(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    row, run = await _dispatched(setup, acme, islands)

    acme.fake.ci.forget(run)
    await _swept(setup)

    first, retry = await _attempts(setup, row)
    assert (first.status, first.error) == (GradingStatus.SYSTEM_ERROR, GONE)
    assert retry.automatic


@pytest.mark.parametrize(
    ("refusal", "reason"), [(Forbidden("no"), REFUSED), (Rejected("no"), UNREAD_RUN)]
)
async def test_a_row_whose_run_the_ci_refuses_is_settled(
    setup: Setup,
    acme: Acme,
    islands: Islands,
    monkeypatch: pytest.MonkeyPatch,
    refusal: PortError,
    reason: str,
) -> None:
    row, _ = await _dispatched(setup, acme, islands)

    async def refused(*_: Any) -> Any:
        raise refusal

    monkeypatch.setattr(acme.fake.ci.grading, "run_state", refused)
    await sweep(setup)

    found = await _row(setup, row)
    assert (found.status, found.error) == (GradingStatus.SYSTEM_ERROR, reason)


async def test_while_the_ci_does_not_answer_every_row_waits(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock
) -> None:
    row, run = await _dispatched(setup, acme, islands)
    acme.fake.ci.begin(run)
    await sweep(setup)
    acme.fake.unavailable = True

    clock.advance(MACHINE_WAIT * 2)
    await sweep(setup)
    assert (await _row(setup, row)).status == GradingStatus.RUNNING
    acme.fake.unavailable = False
    await sweep(setup)

    assert (await _row(setup, row)).error == NOTHING_SOLUTION


async def test_two_sweeps_at_once_settle_a_row_once(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    row, _ = await _dispatched(setup, acme, islands)
    clock.advance(MACHINE_WAIT)

    await asyncio.gather(sweep(setup), sweep(setup))
    await setup.settle()

    settled = [each["grading"] for each in logged(caplog, "gradings.settled")]
    assert settled.count(str(row)) == 1
    first, retry = await _attempts(setup, row)
    assert (first.error, retry.automatic) == (NEVER_BEGAN, True)


async def test_a_row_whose_sweep_fails_leaves_the_others_settled(
    setup: Setup,
    acme: Acme,
    islands: Islands,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row, run = await _dispatched(setup, acme, islands)
    acme.fake.ci.runs[RunId("999")] = replace(
        acme.fake.ci.runs[run], task=TaskId("acme/spring/aaa")
    )
    async with setup.unit_of_work() as ctx:
        other = Grading(
            task_id="acme/spring/aaa",
            publication_id="acme/spring/aaa#1",
            pipeline="save",
            attempt=1,
            status=GradingStatus.DISPATCHED,
            queued_at=ctx.now,
            dispatched_at=ctx.now,
            run_id="999",
            run_number=1,
        )
        ctx.db.add(other)
    asked = acme.fake.ci.grading.run_state

    async def broken(task: TaskId, *rest: Any) -> Any:
        if task == islands.task:
            raise RuntimeError("broken")
        return await asked(task, *rest)

    monkeypatch.setattr(acme.fake.ci.grading, "run_state", broken)
    clock.advance(MACHINE_WAIT)
    await sweep(setup)

    assert (await _row(setup, row)).status == GradingStatus.DISPATCHED
    assert (await _row(setup, other.id)).error == NEVER_BEGAN


async def test_a_grading_whose_run_did_not_start_is_retried_by_the_sweep_later(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    async with setup.unit_of_work() as ctx:
        found = await gradings.find(ctx, row, lock=True)
        assert found is not None
        found.run_id = None
        gradings.finish(ctx, found, GradingStatus.SYSTEM_ERROR, error="refused")

    await _swept(setup)
    assert len(await _attempts(setup, row)) == 1
    clock.advance(timedelta(minutes=1))
    await _swept(setup)

    first, retry = await _attempts(setup, row)
    assert (first.status, retry.automatic) == (GradingStatus.SYSTEM_ERROR, True)


@pytest.mark.parametrize(("ago", "attempts"), [(RETRY_CATCH_UP, 2), (RETRY_CATCH_UP * 2, 1)])
async def test_the_sweep_retries_only_a_failure_that_ended_within_the_catch_up(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock, ago: timedelta, attempts: int
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    async with setup.unit_of_work() as ctx:
        found = await gradings.find(ctx, row, lock=True)
        assert found is not None
        found.run_id = None
        gradings.finish(ctx, found, GradingStatus.SYSTEM_ERROR, error="refused")

    clock.advance(ago)
    await _swept(setup)

    assert len(await _attempts(setup, row)) == attempts


async def test_a_gradings_token_is_kept_while_it_runs_and_dropped_once_it_ends(
    setup: Setup, acme: Acme, islands: Islands, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    row, run = await _dispatched(setup, acme, islands)
    assert set(acme.fake.ci.tokens) == {row}
    await _swept(setup)
    acme.fake.ci.begin(run)
    await _swept(setup)
    assert set(acme.fake.ci.tokens) == {row}

    acme.fake.ci.end(run, "failure")
    await _swept(setup)

    first, retry = await _attempts(setup, row)
    assert first.status == GradingStatus.SYSTEM_ERROR
    assert set(acme.fake.ci.tokens) == {retry.id}
    assert [each["grading"] for each in logged(caplog, "gradings.token_dropped")] == [str(row)]


async def test_a_token_left_after_a_crash_is_dropped_by_the_next_sweep(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    ended = await _grading(setup, acme, islands)
    async with setup.unit_of_work() as ctx:
        found = await gradings.find(ctx, ended, lock=True)
        assert found is not None
        gradings.finish(ctx, found, GradingStatus.CANCELLED)
    unknown = uuid.uuid4()
    acme.fake.ci.tokens[unknown] = replace(acme.fake.ci.tokens[ended])
    live = await _grading(setup, acme, islands)

    await _swept(setup)

    assert set(acme.fake.ci.tokens) == {live}


async def test_while_the_ci_does_not_list_tokens_every_token_is_kept(
    setup: Setup, acme: Acme, islands: Islands, caplog: pytest.LogCaptureFixture
) -> None:
    row, _ = await _dispatched(setup, acme, islands)
    async with setup.unit_of_work() as ctx:
        found = await gradings.find(ctx, row, lock=True)
        assert found is not None
        gradings.finish(ctx, found, GradingStatus.CANCELLED)
    acme.fake.unavailable = True

    await sweep(setup)

    assert set(acme.fake.ci.tokens) == {row}
    assert logged(caplog, "gradings.tokens_unread")

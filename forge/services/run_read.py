"""A grading's ended run, read (plan 6.6): each step's artifact,
`out-<step path>`, listed afresh and downloaded within its caps to a
temporary file (`step_data.read_artifact`), its `outputs.json` read against the contract
and the step (`read_outputs`), a value's program checked to have answered,
the files its outputs name written to the results store under
`results/<grading>/steps/<step>/`, each item kept in `step_outputs`, and
the grading concluded.

A grading whose task has value programs ends `done` once its run is read,
and a score row of its own then runs the programs (Open question 27). The
grading keeps only its own run's result: its values are read from its
latest ended score row (`scores.run_scored`). A save row instead stays
`running` until each of its checks' score rows has ended, then takes
their numbers into each check's entry, which its checks are read against,
and finishes (`scored`).

A step with no artifact gave nothing; one whose artifact expired or
answers 404 is gone; one whose artifact or outputs do not read faulted.
Each is that step's fault, ours, and the grading ends `system_error`. A
step the helper left with no run uploads only `skipped`, and gave nothing
for any run, which the result tells where an item needed it.

Which steps and runs to expect is read from the graded publication's plan.
"""

import asyncio
import copy
import io
import tempfile
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import IO, Any

from sqlalchemy import select

from forge.db.tables import Grading, StepOutput
from forge.db.tables.gradings import SCORE
from forge.domain import exact_json
from forge.domain.checks import VERDICT, keep_runs
from forge.domain.ci_files.facts import step_path
from forge.domain.contracts import violation
from forge.domain.errors import Misconfigured, NotFound, PortError, Rejected, Unavailable
from forge.domain.grading import MACHINE_WAIT, UNFINISHED, Artifact, GradingStatus
from forge.domain.identity import PLATFORM, AsOrgAccount
from forge.domain.ids import PublicationId, RunId, SubmissionId, TaskId
from forge.domain.plan_basics import ERROR_LIMIT, RESULT_MAX
from forge.domain.publication_record import Publication
from forge.domain.run_plan import PipelineKind, RunPlan, RunStep
from forge.domain.run_results import check_failing, compilers
from forge.domain.step_data import (
    Fault,
    Faulted,
    Found,
    Item,
    ItemOutputs,
    holds,
    read_artifact,
    read_outputs,
    result_of,
    results_key,
    runs_file,
    score_of,
    skipped_runs,
    step_order,
    with_score,
    zip_cap,
)
from forge.domain.submissions import SUBMISSION_FILE
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import gradings, pipelines, planning, task_files

log = get_logger(__name__)

CHECKS_UNREAD = "The task's settings or runs at this publication do not read."
SUBMISSION_MAX = 1024 * 1024
WRITES = 16
"""How many of a step's files are written to the store at once."""
NOTHING = "The step {step} gave nothing (it crashed, or its machine was lost)."
GONE = "The step {step}'s outputs were gone before the platform read them."
UNREAD = "The grading's publication or submission does not read."
STORE_REFUSED = "The file store refused to save the grading's results."
UNSCORED = "The score run ended with no numbers."
NO_SCORE: Mapping[str, Any] = {"values": {}, "staff": [], "error": None}


class _StoreRefused(Exception):
    """The store refused a step's file, for a reason other than no answer."""


@dataclass(frozen=True, slots=True)
class Expected:
    """What a grading expects of one step: the step, the runs it does,
    none for a step done once, and the most each item may upload."""

    step: RunStep
    runs: frozenset[str] | None
    output_mb: int


@dataclass(frozen=True, slots=True)
class Read:
    """What a grading's run gave: each step's items, and why each step
    that faulted did."""

    kept: dict[str, list[ItemOutputs]] = field(default_factory=dict)
    faults: dict[str, str] = field(default_factory=dict)


async def read(ctx: Context, row: Grading, as_: AsOrgAccount) -> Read | str:
    """Read the row's ended run as its org's account and write the files
    its steps' outputs name to the store, holding no lock; `UNREAD` when the
    plan or the submission does not read, `STORE_REFUSED` when the store
    refuses a file. A `PortError` when the CI refused or either did not
    answer."""
    try:
        plan, _ = await plan_of(ctx, row)
        expected = expected_steps(plan, gradings.kind_of(row), await skipped_of(ctx, row, plan))
    except Misconfigured as exc:
        log.warning("run_read.unread", grading=str(row.id), error=str(exc))
        return UNREAD
    task, run = TaskId(row.task_id), RunId(str(row.run_id))
    await ctx.let_go()
    listed = {each.name: each for each in await ctx.forge.grading.artifacts(as_, task, run)}
    found = Read()
    for step, held in expected.items():
        artifact = listed.get(f"out-{step_path(step)}")
        if artifact is None:
            found.faults[step] = NOTHING.format(step=step)
            continue
        try:
            written = await _step(ctx, row, as_, step, held, artifact)
        except NotFound:
            found.faults[step] = GONE.format(step=step)
        except _StoreRefused as refused:
            log.warning("run_read.store_refused", grading=str(row.id), error=str(refused))
            return STORE_REFUSED
        except Fault as fault:
            reason = str(fault).replace("\x00", "")
            found.faults[step] = f"The step {step} faulted: {reason}"[:ERROR_LIMIT]
            log.warning("run_read.faulted", grading=str(row.id), step=step, fault=reason)
        else:
            if written is not None:
                found.kept[step] = written
    return found


async def record(ctx: Context, row: Grading, found: Read) -> None:
    """Keep what the row's run gave and conclude it."""
    for step, items in found.kept.items():
        for item in items:
            ctx.db.add(_kept(ctx, row, step, item))
    await ctx.db.flush()
    await conclude(ctx, row, found.faults)
    await pipelines.concluded(ctx, row)


async def results_link(ctx: Context, row: Grading) -> str:
    """A link, good for `MACHINE_WAIT`, to the runs file of what the score
    row scores, for `score.yml`'s `fetch` (plan 6.8)."""
    assert row.scored_id is not None
    scored = await gradings.find(ctx, row.scored_id)
    assert scored is not None and scored.result is not None
    result = scored.result
    if row.scored_check is not None:
        result = result["checks"][row.scored_check - 1]
    key = f"results/{row.id}/runs.json"
    await ctx.forge.objects.write(key, io.BytesIO(runs_file(result)))
    return ctx.forge.objects.get_url(key, expires_in=MACHINE_WAIT)


async def _step(
    ctx: Context, row: Grading, as_: AsOrgAccount, step: str, held: Expected, artifact: Artifact
) -> list[ItemOutputs] | None:
    """One step's items, its files written to the store; none for a step
    left with no run. `NotFound` when its artifact is gone, `Fault` when it
    does not read."""
    items = 1 if held.runs is None else len(held.runs)
    ceiling = ctx.settings.artifact_max
    cap = zip_cap(held.output_mb, items, ceiling)
    if artifact.expired:
        raise NotFound("the artifact expired")
    if artifact.size > cap:
        raise Fault(f"Its artifact is over {cap} bytes.")
    with tempfile.TemporaryFile() as file:
        zipped = ctx.forge.grading.artifact_zip(as_, TaskId(row.task_id), artifact.id)
        await download(zipped, cap, file)
        given = read_artifact(file, item_mb=held.output_mb, items=items, ceiling=ceiling)
        if given.skipped:
            return None
        written = read_outputs(given.outputs, held.step, held.runs, given.files)
        _program_answered(held.step, written)
        named = sorted({path for item in written for path in item.files})
        limit = asyncio.Semaphore(WRITES)

        async def write(path: str) -> None:
            async with limit:
                with given.open(path) as content:
                    await ctx.forge.objects.write(results_key(row.id, step, path), content)

        try:
            async with asyncio.TaskGroup() as group:
                for path in named:
                    group.create_task(write(path))
        except* PortError as failed:
            first = failed.exceptions[0]
            if isinstance(first, Unavailable):
                raise first from None
            raise _StoreRefused(type(first).__name__) from None
    return written


async def download(zipped: AsyncGenerator[bytes], cap: int, file: IO[bytes]) -> None:
    """An artifact's zip into `file`, read no further than `cap` bytes."""
    size = 0
    async with aclosing(zipped) as chunks:
        async for chunk in chunks:
            size += len(chunk)
            if size > cap:
                raise Fault(f"Its artifact is over {cap} bytes.")
            file.write(chunk)


async def conclude(ctx: Context, row: Grading, faults: Mapping[str, str]) -> None:
    """Build the row's result from its kept outputs and `faults`, and finish
    it; a grading done with value programs is then scored."""
    pipeline = gradings.kind_of(row)
    plan, publication = await plan_of(ctx, row)
    skipped = await skipped_of(ctx, row, plan)
    kept = {
        (own.step, own.run): own
        for own in (
            await ctx.db.execute(select(StepOutput).where(StepOutput.grading_id == row.id))
        ).scalars()
    }
    graded = {run.id for run in plan.runs} - skipped
    found: dict[Item, Found | Faulted] = {}
    held = plan.held_runs()
    for step in step_order(plan, pipeline):
        for run in [None] if plan.steps[step].once else sorted(graded & held.get(step, set())):
            if step in faults and holds(plan, pipeline, step, run):
                found[(step, run)] = Faulted(faults[step])
                continue
            got = kept.get((step, run))
            if got is not None:
                found[(step, run)] = Found(str(got.id), got.outputs)
    if pipeline == "score":
        row.result = score_of(plan, found)
        error = row.result["error"]
        if error is None:
            gradings.finish(ctx, row, GradingStatus.DONE)
        else:
            gradings.finish(ctx, row, GradingStatus.SYSTEM_ERROR, error=str(error)[:ERROR_LIMIT])
        await gradings.scored_ended(ctx, row)
        return
    result = result_of(plan, pipeline, skipped, found)
    if pipeline == "save" and await _score(ctx, row, plan, result):
        return
    await _finish(ctx, row, plan, publication, result)
    if pipeline == "grading" and row.status == GradingStatus.DONE and plan.pipeline("score"):
        await gradings.queue_score(
            ctx, row, PublicationId(row.publication_id), regrade=row.regrade_id
        )


async def _score(ctx: Context, row: Grading, plan: RunPlan, result: dict[str, Any]) -> bool:
    """Whether a save row waits for its checks' scores: its task has value
    programs and nothing faulted, so a score row is queued for each check."""
    checks = result.get("checks") or []
    if (
        not plan.pipeline("score")
        or not checks
        or result["error"] is not None
        or _result_problem(result)
        or any(entry["error"] is not None for entry in checks)
    ):
        return False
    row.result = result
    if row.status != GradingStatus.RUNNING:
        row.status = GradingStatus.RUNNING
        gradings.changed(ctx, row)
    for check in range(1, len(checks) + 1):
        await gradings.queue_score(ctx, row, PublicationId(row.publication_id), check=check)
    log.info("run_read.scoring", grading=str(row.id), checks=len(checks))
    return True


async def scored(ctx: Context, row: Grading) -> None:
    """Finish a save row that waits for its checks' scores once the last
    attempt of each has ended for good. Called holding the row."""
    latest: dict[int | None, Grading] = {}
    for each in (
        await ctx.db.scalars(
            select(Grading)
            .where(Grading.pipeline == SCORE, Grading.scored_id == row.id)
            .order_by(Grading.attempt)
        )
    ).all():
        latest[each.scored_check] = each
    if not all(_ended_for_good(ctx, each) for each in latest.values()):
        return
    try:
        plan, publication = await plan_of(ctx, row)
    except Misconfigured:
        gradings.finish(ctx, row, GradingStatus.SYSTEM_ERROR, error=UNREAD)
        await pipelines.concluded(ctx, row)
        return
    result = copy.deepcopy(row.result)
    assert result is not None
    for check, each in latest.items():
        assert check is not None
        entry = result["checks"][check - 1]
        result["checks"][check - 1] = with_score(entry, each.result or NO_SCORE, _score_error(each))
    await _finish(ctx, row, plan, publication, result)
    await pipelines.concluded(ctx, row)


def _score_error(row: Grading) -> str | None:
    """Why an ended score row gave no numbers, none when it is `done`."""
    if row.status == GradingStatus.DONE:
        return None
    return str((row.result or NO_SCORE)["error"] or row.error or UNSCORED)


def _ended_for_good(ctx: Context, row: Grading) -> bool:
    status = GradingStatus(row.status)
    if status in UNFINISHED:
        return False
    if status is GradingStatus.SYSTEM_ERROR and not row.automatic and ctx.settings.retry_failed:
        assert row.finished_at is not None
        return row.finished_at <= ctx.now - gradings.RETRY_CATCH_UP
    return True


async def _finish(
    ctx: Context,
    row: Grading,
    plan: RunPlan,
    publication: Publication,
    result: dict[str, Any],
) -> None:
    """Keep the row's result and finish it: `system_error` with its first
    fault or a check's, or saying the result is over its bound; otherwise
    `done`."""
    faulted = await _checked(ctx, row, plan, publication, result)
    problem = _result_problem(result)
    if problem is not None:
        gradings.finish(ctx, row, GradingStatus.SYSTEM_ERROR, error=problem)
    elif result["error"] is not None or faulted is not None:
        row.result = result
        gradings.finish(
            ctx,
            row,
            GradingStatus.SYSTEM_ERROR,
            error=str(result["error"] or faulted)[:ERROR_LIMIT],
        )
    else:
        row.result = result
        gradings.finish(ctx, row, GradingStatus.DONE)
    log.info("run_read.concluded", grading=str(row.id), status=row.status)


async def plan_of(ctx: Context, row: Grading) -> tuple[RunPlan, Publication]:
    """The run plan of the publication the grading grades against, as the
    split the grading was made with lays it out (`RunPlan.for_split`).
    `Misconfigured` when it does not read.
    """
    try:
        publication = await gradings.publication_of(ctx, row)
        found = await planning.published_at(ctx, TaskId(row.task_id), publication.version)
    except (NotFound, ValueError) as exc:
        raise Misconfigured(f"The grading has no run plan: {type(exc).__name__}") from None
    return found.plan.for_split(row.released_split), publication


async def skipped_of(ctx: Context, row: Grading, plan: RunPlan) -> frozenset[str]:
    """The runs the grading's submission skips, each made from a part it
    did not give; none for a save, which has no submission.
    """
    if row.submission_id is None:
        return frozenset()
    try:
        content = await ctx.forge.workspaces.read_submission_file(
            PLATFORM, SubmissionId(row.submission_id), SUBMISSION_FILE, max_size=SUBMISSION_MAX
        )
        document = exact_json.loads(content)
    except (NotFound, Rejected, ValueError) as exc:
        raise Misconfigured(f"The submission does not read: {type(exc).__name__}") from None
    if not isinstance(document, dict) or document.get("schema_version") != 6:
        raise Misconfigured("The submission is not written against version 6.")
    return skipped_runs(plan, document.get("inputs") or {})


def expected_steps(
    plan: RunPlan, pipeline: PipelineKind, skipped: frozenset[str]
) -> dict[str, Expected]:
    """Each step the grading's run does, by its id."""
    found: dict[str, Expected] = {}
    for held in plan.pipeline(pipeline):
        before = found.get(held.step)
        runs = None if held.runs is None else frozenset(held.runs) - skipped
        if before is not None and before.runs is not None and runs is not None:
            runs |= before.runs
        found[held.step] = Expected(plan.steps[held.step], runs, held.limits.output_mb)
    return found


def _kept(ctx: Context, row: Grading, step: str, item: ItemOutputs) -> StepOutput:
    return StepOutput(
        id=uuid.uuid4(),
        pipeline=row.pipeline,
        grading_id=row.id,
        step=step,
        run=item.run,
        outputs=item.outputs,
        files={
            path: {"object": results_key(row.id, step, path), "sha256": up.sha256, "size": up.size}
            for path, up in item.files.items()
        },
        measured_at=ctx.now,
    )


def _program_answered(step: RunStep, written: Sequence[ItemOutputs]) -> None:
    """`Fault` for a value's program that ended other than accepted, or
    without its report: never the entrant's verdict, and nothing kept, so
    the grading's retry runs it again."""
    value = step.value
    if value is None or value.report is None:
        return
    for item in written:
        outcome = item.outputs.get("outcome")
        if outcome != "accepted":
            raise Fault(f"The program of {value.name} ended {outcome}.")
        if value.report not in item.outputs:
            raise Fault(f"The program of {value.name} reported no {value.report}.")


async def _checked(
    ctx: Context, row: Grading, plan: RunPlan, publication: Publication, result: dict[str, Any]
) -> str | None:
    """Fill in whether each check of a save's `result` got what it expects,
    and the sentences of what it did not, from the publication's
    `task.yaml` and runs, each keeping only the runs worth reading
    (`checks.keep_runs`); the first fault of a check's steps, for the row
    to end on and be tried again, none when there is none. A check that
    faulted got nothing. A publication whose settings or runs do not read
    fails every check, saying so."""
    entries: list[dict[str, Any]] = result.get("checks") or []
    if not entries:
        return None
    task = TaskId(row.task_id)
    definition = await task_files.definition_at(ctx, task, publication.version)
    if definition is None:
        log.warning("run_read.checks_unread", grading=str(row.id))
        for entry in entries:
            entry["failing"] = [CHECKS_UNREAD]
            keep_runs(entry, None)
        return None
    runs = (await planning.published_at(ctx, task, publication.version)).runs.runs
    scoring = definition.scoring
    columns = {name: entry.column() for name, entry in plan.reports.items()}
    faulted: str | None = None
    for index, entry in zip(plan.checks(), entries, strict=True):
        expect = definition.checks[index - 1].expect if index <= len(definition.checks) else {}
        verdict = expect.get(VERDICT)
        if entry["error"] is not None:
            faulted = faulted or f"Check {index}: {entry['error']}"
            entry["failing"] = [f"Its grading faulted: {entry['error']}"[:ERROR_LIMIT]]
        elif not expect:
            entry["failing"] = [CHECKS_UNREAD]
        else:
            failing = check_failing(scoring, runs, columns, compilers(plan), entry, expect)
            entry["passed"] = not failing
            entry["failing"] = failing
        keep_runs(entry, verdict if isinstance(verdict, str) else None)
    return faulted


def _result_problem(result: Mapping[str, Any]) -> str | None:
    size = len(exact_json.dumps(result).encode())
    if size > RESULT_MAX:
        return f"The result is {size} bytes, more than the {RESULT_MAX} a result may be."
    broken = violation(result, "result", "result_v6")
    if broken is not None:
        return f"The result does not match result.schema.json {broken}"[:ERROR_LIMIT]
    return None

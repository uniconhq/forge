"""A grading's ended run, read (plan 6.6): islands graded by its run's
artifacts, every step's outputs and the files they name; a run an earlier
step did not finish cleanly left out; a compile error from the solution's
batch every run's ending and its log told once; a malformed `outputs.json`, an
error the step wrote, a NUL in it, or a step with no artifact a
`system_error`; no grading reusing another's (#625): a regrade running
every step and keeping only its own outputs, after a compile error and a
checker change too, and two attempts done at once each keeping their own;
an artifact over its caps or not safe faulting its step alone, one
expired or gone its own fault, and a store that does not answer leaving
the grading to wait.

The tests play the run as a machine would: `_step` keeps what a step
wrote, the runs it does narrowed to those every earlier step finished, and
`_report` uploads it all as the steps' artifacts, ends the run and sweeps.
"""

import asyncio
import hashlib
import io
import json
import uuid
import zipfile
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from forge.adapters.fakes import FakeForge
from forge.db.tables import Grading, StepOutput
from forge.db.tables.gradings import SCORE
from forge.domain.ci_files.facts import step_path
from forge.domain.content import Edit
from forge.domain.contracts import violation
from forge.domain.errors import ConfirmationRequired, Forbidden, Misconfigured, Unavailable
from forge.domain.grading import MACHINE_WAIT, WORKFLOW_FILES, Dispatch, GradingStatus, RunInput
from forge.domain.identity import PLATFORM
from forge.domain.ids import (
    OrgId,
    PublicationId,
    RunId,
    SubmissionId,
    TaskId,
    VersionId,
    WorkflowId,
)
from forge.domain.names import EntrantOwner
from forge.domain.run_plan import PipelineKind, RunPlan
from forge.domain.run_task.show_rules import canonical, run_id_of
from forge.domain.step_data import Fault, chain_of, finished, step_order
from forge.domain.submissions import Submitted
from forge.runtime.setup import Setup
from forge.services import gradings, run_read
from forge.services.gradings import sweep
from forge.services.task_save import Published
from forge.testing import FakeClock, prepared, save_task
from tests.services.conftest import SPRING, Acme, make_task, write_contest
from tests.services.test_run_task_saves import DRAFT, TASKS

CODE = b"print(1)\n"
Written = dict[str, bytes]


def _run_id(folder: str, number: int) -> str:
    return run_id_of(
        canonical({"input": f"{folder}/{number}.in", "answer": f"{folder}/{number}.ans"})
    )


R1, R2, R3, R4 = (
    _run_id("samples", 1),
    _run_id("samples", 2),
    _run_id("tests", 3),
    _run_id("tests", 4),
)
"""The ids of islands' runs, in the order its grading runs them."""


@dataclass(frozen=True, slots=True)
class Islands:
    """The islands task published in acme/spring, and its workflow."""

    task: TaskId
    publication: PublicationId
    workflow: WorkflowId


@pytest.fixture
async def islands(setup: Setup, acme: Acme, spring: str) -> Islands:
    return await _islands(setup, acme)


async def _islands(
    setup: Setup,
    acme: Acme,
    *,
    text: str = TASKS["islands"][0],
    contest: str = DRAFT,
    files: Mapping[str, bytes] | None = None,
    workflow_files: Mapping[str, bytes] | None = None,
) -> Islands:
    """islands saved as `text`, with `files` beside its own, and published
    over the workflow `unicon/islands@v1`, its files `workflow_files` when
    given, in `contest`."""
    task = await make_task(setup, acme, "islands")
    _, held, data = TASKS["islands"]
    data = {**data, **(files or {})}
    workflow = await acme.fake.workflows.create_workflow(
        PLATFORM, "unicon", "islands", dict(workflow_files or held)
    )
    await acme.fake.workflows.create_workflow_version(PLATFORM, workflow, "v1")
    await write_contest(acme.fake, contest)
    published = await _save(
        setup,
        acme,
        task,
        {"task.yaml": text.encode(), "statement.md": b"Count the islands.\n", **data},
    )
    return Islands(task, published.publication, workflow)


async def _save(setup: Setup, acme: Acme, task: TaskId, contents: Mapping[str, bytes]) -> Published:
    head = await acme.fake.content.list_files(PLATFORM, task)
    edits = {path: Edit(content, head.tokens.get(path)) for path, content in contents.items()}
    try:
        found = await save_task(setup, acme.ada, task, edits, confirm=True)
    except ConfirmationRequired as asked:
        found = await save_task(
            setup, acme.ada, task, edits, confirm=True, asked=asked.extra["asked"]
        )
    found = await prepared(setup, acme.ada, task, found)
    assert isinstance(found, Published), found
    return found


async def _submitted(acme: Acme, islands: Islands, *, code: bytes = CODE) -> tuple[str, Submitted]:
    """A submission of islands by a new entrant, version 6: `code` as its
    one file of `code`, in python."""
    workspaces = acme.fake.workspaces
    workspace = await workspaces.open_workspace(SPRING, EntrantOwner(uuid.uuid4()), [8])
    await workspaces.open_submission_place(workspace, islands.task, [8])
    given = {
        "schema_version": 6,
        "inputs": {
            "code": {"files": ["files/code/main.py"]},
            "language": {"value": "python"},
        },
    }
    files = {"submission.json": json.dumps(given).encode(), "files/code/main.py": code}
    made = await workspaces.record_submission(
        PLATFORM, workspace, islands.task, files, key=uuid.uuid4().hex
    )
    return workspace, made


def _fake(setup: Setup) -> FakeForge:
    assert isinstance(setup.forge, FakeForge)
    return setup.forge


async def _dispatched(setup: Setup, row: Grading) -> uuid.UUID:
    """`row` kept, its run started at the fake CI."""
    async with setup.unit_of_work() as ctx:
        row.queued_at = ctx.now
        ctx.db.add(row)
        await ctx.db.flush()
        run = await ctx.forge.grading.start(
            Dispatch(
                row.id,
                OrgId("acme"),
                PublicationId(row.publication_id),
                WORKFLOW_FILES[row.pipeline],
                SubmissionId(row.submission_id) if row.submission_id else None,
                VersionId(row.submission_version) if row.submission_id else None,
            ),
            RunInput([], "small", {}, {}),
        )
        row.run_id, row.run_number, row.dispatched_at = run.id, run.number, ctx.now
        return row.id


async def _grading(setup: Setup, acme: Acme, islands: Islands, **submitted: Any) -> uuid.UUID:
    """A grading of a new submission of islands, dispatched."""
    workspace, made = await _submitted(acme, islands, **submitted)
    row = Grading(
        task_id=islands.task,
        workspace_id=workspace,
        submission_id=made.id,
        submission_number=made.number,
        submission_version=made.version,
        submitted_at=made.at,
        publication_id=islands.publication,
        attempt=1,
        status=GradingStatus.DISPATCHED,
    )
    return await _dispatched(setup, row)


async def _save_row(setup: Setup, islands: Islands) -> uuid.UUID:
    """A save row of islands' publication, dispatched."""
    async with setup.unit_of_work() as ctx:
        highest = await ctx.db.scalar(
            select(func.max(Grading.attempt)).where(
                Grading.pipeline == "save", Grading.publication_id == islands.publication
            )
        )
    row = Grading(
        task_id=islands.task,
        publication_id=islands.publication,
        pipeline="save",
        attempt=(highest or 0) + 1,
        status=GradingStatus.DISPATCHED,
    )
    return await _dispatched(setup, row)


async def _regrading(setup: Setup, acme: Acme, islands: Islands, previous: uuid.UUID) -> uuid.UUID:
    """Another attempt of the same submission, against this publication."""
    async with setup.unit_of_work() as ctx:
        old = await ctx.db.get(Grading, previous)
        assert old is not None
        highest = await ctx.db.scalar(
            select(func.max(Grading.attempt)).where(
                Grading.submission_id == old.submission_id, Grading.pipeline == old.pipeline
            )
        )
    row = Grading(
        task_id=islands.task,
        workspace_id=old.workspace_id,
        submission_id=old.submission_id,
        submission_number=old.submission_number,
        submission_version=old.submission_version,
        submitted_at=old.submitted_at,
        publication_id=islands.publication,
        attempt=(highest or 0) + 1,
        status=GradingStatus.DISPATCHED,
    )
    return await _dispatched(setup, row)


# Playing a machine

_WRITTEN: dict[uuid.UUID, dict[str, Written]] = {}
"""What each row's steps wrote, by the name of the pipeline step, until its
run ends."""


async def _plan(setup: Setup, row: uuid.UUID) -> tuple[RunPlan, frozenset[str]]:
    async with setup.unit_of_work() as ctx:
        found = await gradings.find(ctx, row)
        assert found is not None
        plan, _ = await run_read.plan_of(ctx, found)
        return plan, await run_read.skipped_of(ctx, found, plan)


def _document(raw: bytes | None) -> object:
    """An `outputs.json` read: its JSON, or its text when it is not JSON."""
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")


def _finished(written: Mapping[str, Written], step: str, run: str | None) -> bool:
    """Whether a step wrote that `run`, or its one item, finished cleanly."""
    own = written.get(step) or (written.get(f"{step}.{run}") if run is not None else None)
    document = _document((own or {}).get("outputs.json"))
    if not isinstance(document, dict):
        return False
    if isinstance(document.get("outputs"), dict):
        return finished(document["outputs"])
    return any(
        entry.get("run") == run and finished(entry["outputs"])
        for entry in document.get("batch") or []
    )


async def _step(
    setup: Setup,
    acme: Acme,
    row: uuid.UUID,
    pipeline: PipelineKind,
    step: str,
    write: Callable[[dict[str, Any]], Written],
) -> dict[str, Any]:
    """One pipeline step run as a machine runs it: the runs it does, those
    of its own every earlier step finished, handed to `write`, and what
    that makes kept for the report."""
    plan, skipped = await _plan(setup, row)
    held = next(each for each in plan.pipeline(pipeline) if each.step == step)
    written = _WRITTEN.setdefault(row, {})
    order = step_order(plan, pipeline)
    earlier = order[: order.index(held.step)]
    check = plan.steps[held.step].check
    runs = [
        run
        for run in held.runs or ()
        if run not in skipped
        and all(
            _finished(written, before, item)
            for before, item in chain_of(
                plan, earlier, plan.held_runs(), run, check.index if check else None
            )
        )
    ]
    job: dict[str, Any] = {"inputs": {}}
    if held.runs is not None:
        job["inputs"]["batch"] = [{"run": run} for run in runs]
    written[step] = write(job)
    return job


def _moved(value: Any, run: str) -> Any:
    """`value` with each path under `out/` moved under `out/<run>/`."""
    if isinstance(value, str) and value.startswith("out/"):
        return f"out/{run}/{value[4:]}"
    if isinstance(value, dict):
        return {key: _moved(each, run) for key, each in value.items()}
    if isinstance(value, list):
        return [_moved(each, run) for each in value]
    return value


def _sent(
    plan: RunPlan, pipeline: PipelineKind, written: Mapping[str, Written]
) -> dict[str, Written]:
    """Each step's artifact's files as its job uploads them: the runs of a
    step done one run at a time in one batch, each under its own folder."""
    steps: dict[str, Written] = {}
    batches: dict[str, list[Any]] = {}
    for name, files in written.items():
        held = next(each for each in plan.pipeline(pipeline) if each.step == name)
        if held.step == name:
            steps[name] = dict(files)
            continue
        run = name[len(held.step) + 1 :]
        document = _document(files.get("outputs.json"))
        assert isinstance(document, dict)
        batches.setdefault(held.step, []).append(
            {"run": run, "outputs": _moved(document["outputs"], run)}
        )
        steps.setdefault(held.step, {}).update(
            {
                _moved(path, run): content
                for path, content in files.items()
                if path != "outputs.json"
            }
        )
    for step, batch in batches.items():
        steps[step]["outputs.json"] = _outputs({"schema_version": 6, "batch": batch})
    return steps


def zipped(files: Mapping[str, bytes]) -> bytes:
    found = io.BytesIO()
    with zipfile.ZipFile(found, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return found.getvalue()


async def _run_of(setup: Setup, row: uuid.UUID) -> RunId:
    found = await _row(setup, row)
    assert found.run_id is not None
    return RunId(found.run_id)


async def _ended(setup: Setup, row: uuid.UUID) -> GradingStatus:
    """The row's run begun if it was not, ended, and swept."""
    run = await _run_of(setup, row)
    ci = _fake(setup).ci
    if ci.runs[run].started is None:
        ci.begin(run)
    ci.end(run)
    await sweep(setup)
    await setup.settle()
    return GradingStatus((await _row(setup, row)).status)


async def _report(
    setup: Setup, row: uuid.UUID, pipeline: PipelineKind, *, skipped: Sequence[str] = ()
) -> GradingStatus:
    """What the row's steps wrote uploaded as its run's artifacts, each
    step of `skipped` as left with no run, then the run ended and swept."""
    plan, _ = await _plan(setup, row)
    run = await _run_of(setup, row)
    ci = _fake(setup).ci
    for step, files in _sent(plan, pipeline, _WRITTEN.pop(row, {})).items():
        ci.upload(run, f"out-{step_path(step)}", zipped(files))
    for step in skipped:
        ci.upload(run, f"out-{step_path(step)}", zipped({"skipped": b""}))
    return await _ended(setup, row)


def _outputs(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document).encode()


def _runs(job: Mapping[str, Any]) -> list[str]:
    return [entry["run"] for entry in job["inputs"]["batch"]]


def _built(outcome: str = "finished", log: str = "built") -> Callable[..., Written]:
    """A build at the save: whether its source compiled, and the log."""

    def write(job: Mapping[str, Any]) -> Written:
        outputs = {"outcome": outcome, "log": log}
        return {"outputs.json": _outputs({"schema_version": 6, "outputs": outputs})}

    return write


def _batch(
    ended: Mapping[str, str] | None = None,
    *,
    score: bool = False,
    wrong: Collection[str] = (),
    log: str = "built",
    detail: bool = False,
) -> Callable[..., Written]:
    """A batch of exec runs, each finished but those `ended` names by how
    it ended, or compile_error, each giving the compile `log`; with
    `score`, a checker's, judging the runs `wrong` names wrong and every
    other right, and with `detail` saying so in a text too."""

    def write(job: Mapping[str, Any]) -> Written:
        entries: list[dict[str, Any]] = []
        files: Written = {}
        for run in _runs(job):
            how = (ended or {}).get(run, "finished")
            outcome = how if how in ("finished", "compile_error") else "unfinished"
            outputs: dict[str, Any] = {"outcome": outcome, "log": log}
            if how != "compile_error":
                outputs["ended"] = how
            if how == "finished":
                outputs |= {"output": {"folder": f"out/{run}"}, "memory_kb": 1500}
                outputs |= {"time_ms": 12, "wall_time_ms": 20} | (
                    _judged(run not in wrong) if score else {}
                )
                if detail:
                    outputs["detail"] = outputs["verdict"]
                files[f"out/{run}/stdout"] = f"{run}\n".encode()
            entries.append({"run": run, "outputs": outputs})
        return {"outputs.json": _outputs({"schema_version": 6, "batch": entries}), **files}

    return write


def _judged(right: bool) -> dict[str, Any]:
    return {"score": 1, "verdict": "accepted"} if right else {"score": 0, "verdict": "wrong_answer"}


def _other_output(job: Mapping[str, Any]) -> Written:
    """A batch of exec runs, each finished with an output other than
    `_batch`'s."""
    written = _batch()(job)
    return {
        path: content + b"other\n" if path.startswith("out/") else content
        for path, content in written.items()
    }


async def _saved(setup: Setup, acme: Acme, islands: Islands) -> uuid.UUID:
    """The save pipeline's build of islands' checker run and its grading
    reported."""
    row = await _save_row(setup, islands)
    await _step(setup, acme, row, "save", "build-compare", _built())
    assert await _report(setup, row, "save") is GradingStatus.DONE
    return row


async def _graded(
    setup: Setup, acme: Acme, row: uuid.UUID, solution: Mapping[str, str] | None = None
) -> dict[str, dict[str, Any]]:
    """The grading's pipeline run to its report; each step's job."""
    jobs = {"solution": await _step(setup, acme, row, "grading", "solution", _batch(solution))}
    jobs["compare"] = await _step(setup, acme, row, "grading", "compare", _batch(score=True))
    await _report(setup, row, "grading")
    return jobs


async def _row(setup: Setup, row: uuid.UUID) -> Grading:
    async with setup.unit_of_work() as ctx:
        found = await gradings.find(ctx, row)
        assert found is not None
        return found


async def _stored(setup: Setup, **where: Any) -> list[StepOutput]:
    async with setup.unit_of_work() as ctx:
        query = select(StepOutput).filter_by(**where).order_by(StepOutput.measured_at)
        return list((await ctx.db.execute(query)).scalars())


async def _to_run(setup: Setup, row: uuid.UUID, pipeline: PipelineKind) -> list[str]:
    """The pipeline steps a row's run does, in the order they run (#630):
    each with a run its submission did not skip."""
    plan, skipped = await _plan(setup, row)
    return [
        held.step
        for held in plan.pipeline(pipeline)
        if held.runs is None or not set(held.runs) <= skipped
    ]


# Islands, by its report


EVERY = [R1, R2, R3, R4]
"""Every run of islands, in the order its grading runs them."""
NOT_COMPILED = dict.fromkeys(EVERY, "compile_error")
"""What the solution's batch gives when the entrant's code does not compile:
every item the same compile error."""


async def test_islands_is_graded_by_its_runs_report(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    saved = await _save_row(setup, islands)
    await _step(setup, acme, saved, "save", "build-compare", _built())
    assert await _report(setup, saved, "save") is GradingStatus.DONE
    row = await _grading(setup, acme, islands)

    solution = await _step(setup, acme, row, "grading", "solution", _batch())
    await _step(setup, acme, row, "grading", "compare", _batch(score=True))
    assert await _report(setup, row, "grading") is GradingStatus.DONE

    assert _runs(solution) == EVERY
    graded = await _row(setup, row)
    assert graded.status == GradingStatus.DONE and graded.error is None
    result = graded.result
    assert result is not None and violation(result, "result", "result_v6") is None
    assert [(run["id"], run["reports"]) for run in result["runs"]] == [
        (run, {"memory_kb": 1500, "score": 1, "time_ms": 12}) for run in EVERY
    ]
    assert all("state" not in run for run in result["runs"])
    [log] = await _stored(setup, grading_id=row, step="solution", run=R1)
    assert result["once"] == {
        "reports": {},
        "outcomes": {},
        "texts": {"log": {"output": str(log.id), "name": "log"}},
        "steps": {"solution": "finished", "compare": "finished"},
    }
    assert result["runs"][0]["outcomes"] == {"verdict": "accepted", "ended": "finished"}
    assert result["runs"][0]["texts"] == {}
    assert len(await _stored(setup, grading_id=row)) == 8
    assert (
        log.files[f"out/{R1}/stdout"]["object"] == f"results/{row}/steps/solution/out/{R1}/stdout"
    )


async def test_a_run_an_earlier_step_did_not_finish_is_left_out(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)

    jobs = await _graded(setup, acme, row, solution={R1: "time_limit"})

    assert _runs(jobs["compare"]) == [R2, R3, R4]
    graded = await _row(setup, row)
    assert graded.status == GradingStatus.DONE and graded.result is not None
    assert [(run["id"], run["reports"].get("score")) for run in graded.result["runs"]] == [
        (R1, None),
        (R2, 1),
        (R3, 1),
        (R4, 1),
    ]


async def test_a_compile_error_from_the_solutions_batch_ends_every_run_and_is_told_once(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    await _step(setup, acme, row, "grading", "solution", _batch(NOT_COMPILED, log="main.py:1: no"))

    assert await _report(setup, row, "grading", skipped=["compare"]) is GradingStatus.DONE

    result = (await _row(setup, row)).result
    assert result is not None and result["error"] is None
    assert all(run["reports"] == {} and "state" not in run for run in result["runs"])
    assert result["once"]["steps"] == {"solution": "compile_error"}
    assert set(result["once"]["texts"]) == {"log"}
    assert all("log" not in run["texts"] for run in result["runs"])


async def test_a_regrade_after_a_compile_error_compiles_again(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    # #625: no grading reuses another's, so the attempt after a compile
    # error runs the solution's batch again.
    await _saved(setup, acme, islands)
    first = await _grading(setup, acme, islands)
    await _step(setup, acme, first, "grading", "solution", _batch(NOT_COMPILED))
    await _report(setup, first, "grading")
    again = await _regrading(setup, acme, islands, first)

    assert await _to_run(setup, again, "grading") == ["solution", "compare"]
    await _step(setup, acme, again, "grading", "solution", _batch())
    await _step(setup, acme, again, "grading", "compare", _batch(score=True))
    assert await _report(setup, again, "grading") is GradingStatus.DONE
    assert len(await _stored(setup, grading_id=again, step="solution")) == 4


async def test_a_step_another_attempt_did_first_is_done_again(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    # #625: what an earlier attempt of the same submission did is never
    # this attempt's.
    await _saved(setup, acme, islands)
    early = await _grading(setup, acme, islands)
    again = await _regrading(setup, acme, islands, early)
    await _step(setup, acme, early, "grading", "solution", _batch())
    await _report(setup, early, "grading")

    assert _runs(await _step(setup, acme, again, "grading", "solution", _batch())) == EVERY
    await _step(setup, acme, again, "grading", "compare", _batch(score=True))

    assert await _report(setup, again, "grading") is GradingStatus.DONE
    result = (await _row(setup, again)).result
    assert result is not None
    assert [run["reports"]["score"] for run in result["runs"]] == [1] * 4


async def test_a_malformed_outputs_json_is_a_system_error_and_kept_nowhere(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)

    await _step(setup, acme, row, "grading", "solution", lambda job: {"outputs.json": b"{not json"})
    assert await _report(setup, row, "grading") is GradingStatus.SYSTEM_ERROR

    graded = await _row(setup, row)
    assert graded.error is not None
    assert graded.error == "The step solution faulted: outputs.json is not JSON."
    assert graded.result is not None and graded.result["error"] == graded.error
    assert {run["state"] for run in graded.result["runs"]} == {"system_error"}
    assert await _stored(setup, grading_id=row, step="solution") == []


async def test_an_error_the_step_wrote_is_a_system_error(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    failed = {"outputs.json": _outputs({"schema_version": 6, "error": "No isolate."})}

    await _step(setup, acme, row, "grading", "solution", lambda job: failed)
    await _report(setup, row, "grading")

    graded = await _row(setup, row)
    assert graded.status == GradingStatus.SYSTEM_ERROR
    assert graded.error == "The step solution faulted: The step failed: No isolate."


async def test_a_step_the_report_leaves_out_gave_nothing(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)

    assert await _report(setup, row, "grading") is GradingStatus.SYSTEM_ERROR

    graded = await _row(setup, row)
    assert graded.error == "The step solution gave nothing (it crashed, or its machine was lost)."
    assert await _stored(setup, grading_id=row) == []


async def test_a_step_sent_as_skipped_is_not_lost_and_gives_no_run_it_reaches(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    await _step(setup, acme, row, "grading", "solution", _batch())

    assert await _report(setup, row, "grading", skipped=["compare"]) is GradingStatus.SYSTEM_ERROR

    graded = await _row(setup, row)
    assert graded.error == f"The step compare gave nothing for the run {R1}."


async def test_a_score_rows_results_link_reads_its_gradings_runs_file_for_the_machine_wait(
    setup: Setup, acme: Acme, islands: Islands, clock: FakeClock
) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    await _graded(setup, acme, row)
    async with setup.unit_of_work() as ctx:
        score = Grading(id=uuid.uuid4(), pipeline=SCORE, scored_id=row)
        link = await run_read.results_link(ctx, score)

    runs = json.loads(acme.fake.objects.get(link))["runs"]
    assert [(run["id"], run["reports"]) for run in runs] == [
        (run, {"memory_kb": 1500, "score": 1, "time_ms": 12}) for run in EVERY
    ]
    assert set(runs[0]) == {"id", "key", "reports", "outcomes"}
    assert runs[0]["outcomes"] == {"verdict": "accepted", "ended": "finished"}
    clock.advance(MACHINE_WAIT + timedelta(seconds=1))
    with pytest.raises(Forbidden):
        acme.fake.objects.get(link)


# What a grading keeps


async def test_a_regrade_runs_every_step_and_keeps_only_its_own_outputs(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    # #625: a regrade measures everything again, and keeps what its own
    # steps wrote, never the attempt before it.
    await _saved(setup, acme, islands)
    first = await _grading(setup, acme, islands)
    await _graded(setup, acme, first)
    again = await _regrading(setup, acme, islands, first)

    assert await _to_run(setup, again, "grading") == ["solution", "compare"]
    job = await _step(setup, acme, again, "grading", "solution", _other_output)
    await _step(setup, acme, again, "grading", "compare", _batch(score=True))
    assert await _report(setup, again, "grading") is GradingStatus.DONE

    assert _runs(job) == EVERY
    [own] = await _stored(setup, grading_id=again, step="solution", run=R1)
    [before] = await _stored(setup, grading_id=first, step="solution", run=R1)
    assert (
        own.files[f"out/{R1}/stdout"]["sha256"]
        == hashlib.sha256(f"{R1}\nother\n".encode()).hexdigest()
    )
    assert (
        before.files[f"out/{R1}/stdout"]["sha256"] == hashlib.sha256(f"{R1}\n".encode()).hexdigest()
    )


async def test_a_checker_change_builds_it_again_and_a_regrade_runs_every_step(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    # #625: the regrade runs every step, under the new publication's save.
    await _saved(setup, acme, islands)
    first = await _grading(setup, acme, islands)
    await _graded(setup, acme, first)
    _, draft = await acme.fake.workflows.read_workflow_draft(
        PLATFORM, islands.workflow, "diff/diff.py"
    )
    await acme.fake.workflows.write_workflow_file(
        PLATFORM,
        islands.workflow,
        "diff/diff.py",
        draft.content + b"# stricter\n",
        expected=draft.token,
        message="Stricter",
    )
    await acme.fake.workflows.create_workflow_version(PLATFORM, islands.workflow, "v2")
    text = TASKS["islands"][0].replace("unicon/islands@v1", "unicon/islands@v2")
    published = await _save(setup, acme, islands.task, {"task.yaml": text.encode()})
    changed = Islands(islands.task, published.publication, islands.workflow)

    save = await _save_row(setup, changed)
    assert await _to_run(setup, save, "save") == ["build-compare"]
    await _step(setup, acme, save, "save", "build-compare", _built())
    assert await _report(setup, save, "save") is GradingStatus.DONE
    regrade = await _regrading(setup, acme, changed, first)

    assert await _to_run(setup, regrade, "grading") == ["solution", "compare"]
    await _step(setup, acme, regrade, "grading", "solution", _batch())
    compare = await _step(setup, acme, regrade, "grading", "compare", _batch(score=True))
    assert _runs(compare) == EVERY
    assert await _report(setup, regrade, "grading") is GradingStatus.DONE


async def test_two_attempts_reported_at_once_each_keep_their_own_outputs(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    # #625: nothing is shared, so two attempts of one submission graded at
    # the same time each keep what their own steps did.
    await _saved(setup, acme, islands)
    first = await _grading(setup, acme, islands)
    rows = [first, await _regrading(setup, acme, islands, first)]
    for row in rows:
        await _step(setup, acme, row, "grading", "solution", _batch())
        await _step(setup, acme, row, "grading", "compare", _batch(score=True))

    await asyncio.gather(*(_report(setup, row, "grading") for row in rows))
    # A row one sweep holds while another reads it waits for the next.
    await sweep(setup)

    assert [(await _row(setup, row)).status for row in rows] == [GradingStatus.DONE] * 2
    found = await _stored(setup, step="solution")
    assert sorted((str(row.grading_id), row.run) for row in found) == sorted(
        (str(row), run) for row in rows for run in EVERY
    )


async def test_a_second_submission_of_identical_code_runs_its_steps_again(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    await _saved(setup, acme, islands)
    first = await _grading(setup, acme, islands)
    await _graded(setup, acme, first)
    second = await _grading(setup, acme, islands)
    assert (await _row(setup, first)).submission_id != (await _row(setup, second)).submission_id
    assert await _to_run(setup, second, "grading") == ["solution", "compare"]


# The artifacts


async def _solution_with(setup: Setup, acme: Acme, islands: Islands, **files: bytes) -> uuid.UUID:
    """A grading whose solution step wrote its batch and `files` beside it,
    and whose compare step wrote its own."""
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    await _step(setup, acme, row, "grading", "solution", lambda job: {**_batch()(job), **files})
    await _step(setup, acme, row, "grading", "compare", _batch(score=True))
    return row


@pytest.mark.parametrize(
    "path",
    ["../outputs.json", "out/../outputs.json", "out/./x", "out//x", "/out/x", "in/x", "out/a\nb"],
)
async def test_a_step_uploads_only_under_out_and_faults_alone(
    setup: Setup, acme: Acme, islands: Islands, path: str
) -> None:
    row = await _solution_with(setup, acme, islands, **{path: b"x"})

    assert await _report(setup, row, "grading") is GradingStatus.SYSTEM_ERROR

    assert ((await _row(setup, row)).error or "").startswith("The step solution faulted: ")
    assert await _stored(setup, grading_id=row, step="solution") == []
    assert len(await _stored(setup, grading_id=row, step="compare")) == len(EVERY)


async def test_files_are_kept_under_the_step(setup: Setup, acme: Acme, islands: Islands) -> None:
    row = await _solution_with(setup, acme, islands, **{"out/unnamed": b"x"})

    assert await _report(setup, row, "grading") is GradingStatus.DONE

    kept = acme.fake.objects.objects
    assert kept[f"results/{row}/steps/solution/out/{R1}/stdout"] == f"{R1}\n".encode()
    assert f"results/{row}/steps/solution/out/unnamed" not in kept


async def test_an_artifact_listed_over_its_cap_is_not_downloaded(
    setup: Setup, acme: Acme, islands: Islands, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _solution_with(setup, acme, islands)
    monkeypatch.setattr(run_read, "zip_cap", lambda item_mb, items, ceiling: 10)
    downloads = len(acme.fake.calls_to("artifact_zip"))

    assert await _report(setup, row, "grading") is GradingStatus.SYSTEM_ERROR

    assert (await _row(setup, row)).error == (
        "The step solution faulted: Its artifact is over 10 bytes."
    )
    assert len(acme.fake.calls_to("artifact_zip")) == downloads


@pytest.mark.parametrize("gone", ["expired", "forgotten"])
async def test_an_artifact_that_expired_or_answers_404_is_gone(
    setup: Setup, acme: Acme, islands: Islands, gone: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _solution_with(setup, acme, islands)
    plan, _ = await _plan(setup, row)
    run = await _run_of(setup, row)
    ci = acme.fake.ci
    for step, files in _sent(plan, "grading", _WRITTEN.pop(row)).items():
        ci.upload(run, f"out-{step}", zipped(files))
    if gone == "expired":
        ci.expire(run, "out-solution")
    else:
        found = ci.runs[run].artifacts
        [solution] = [key for key, (each, _) in found.items() if each.name == "out-solution"]
        monkeypatch.setitem(found, solution, (replace(found[solution][0], id=-1), b""))

    assert await _ended(setup, row) is GradingStatus.SYSTEM_ERROR

    assert (await _row(setup, row)).error == (
        "The step solution's outputs were gone before the platform read them."
    )


async def test_a_store_that_does_not_answer_leaves_the_grading_to_wait(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    row = await _solution_with(setup, acme, islands)

    async def refused(key: str, content: bytes) -> None:
        raise Unavailable("the store did not answer")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(acme.fake.objects, "write", refused)
        assert await _report(setup, row, "grading") is GradingStatus.DISPATCHED

    assert await _ended(setup, row) is GradingStatus.DONE


async def test_a_store_that_refuses_a_file_ends_the_grading(
    setup: Setup, acme: Acme, islands: Islands
) -> None:
    row = await _solution_with(setup, acme, islands)

    async def refused(key: str, content: bytes) -> None:
        raise Misconfigured("the store did not take it")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(acme.fake.objects, "write", refused)
        assert await _report(setup, row, "grading") is GradingStatus.SYSTEM_ERROR

    assert (await _row(setup, row)).error == run_read.STORE_REFUSED


async def test_a_nul_in_outputs_json_is_a_fault(setup: Setup, acme: Acme, islands: Islands) -> None:
    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    await _step(setup, acme, row, "grading", "solution", _batch(NOT_COMPILED, log="bad \x00 byte"))
    assert await _report(setup, row, "grading") is GradingStatus.SYSTEM_ERROR

    graded = await _row(setup, row)
    assert graded.error == "The step solution faulted: outputs.json holds a NUL character."
    assert await _stored(setup, grading_id=row) == []


async def test_a_fault_is_kept_without_a_nul(
    setup: Setup, acme: Acme, islands: Islands, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any) -> None:
        raise Fault("bad \x00 byte")

    await _saved(setup, acme, islands)
    row = await _grading(setup, acme, islands)
    monkeypatch.setattr(run_read, "read_outputs", refuse)

    await _step(setup, acme, row, "grading", "solution", _batch())
    await _report(setup, row, "grading")

    assert (await _row(setup, row)).error == "The step solution faulted: bad  byte"

"""What a task's step hands back: its artifact, read within its caps and
only when safe, what its `outputs.json` must be, the pipeline left once steps with nothing to do are
taken out, result version 6 built from a fake set of outputs, and the fake
store's links.
"""

import hashlib
import io
import json
import stat
import struct
import uuid
import zipfile
from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any, get_args

import pytest

from forge.adapters.objects.fake import FakeObjects
from forge.domain.clock import FakeClock
from forge.domain.contracts import schema_text, violation
from forge.domain.errors import Forbidden, NotFound
from forge.domain.plan_basics import RESULT_MAX, ReportEntry
from forge.domain.primitives import exec_declaration
from forge.domain.run_plan import PipelineStep, RunEntry, RunPlan
from forge.domain.run_task import canonical
from forge.domain.run_task.show_rules import run_id_of
from forge.domain.step_data import (
    UPLOADS_MAX,
    Fault,
    Faulted,
    Found,
    Item,
    RunState,
    StepArtifact,
    Upload,
    all_passed,
    chain_of,
    finished,
    read_artifact,
    read_outputs,
    result_of,
    results_key,
    score_of,
    step_order,
    unreported,
    with_score,
    without,
    zip_cap,
)
from tests.test_run_plan import planned
from tests.test_run_task import (
    ISLANDS,
    ISLANDS_PATHS,
    JUDGE_MANIFEST,
    JUDGED,
    JUDGED_PATHS,
    JUDGED_TASK,
    MEAN,
    MEAN_MANIFEST,
    MEAN_PATHS,
    deployed,
)

SHA = "0" * 64
GRADING = uuid.UUID("0199a2c1-6b7e-7c3a-9f10-5d2e4b8a6c31")


def _planned(task: str, paths: frozenset[str], **kw: Any) -> RunPlan:
    primitives = {"unicon/exec": exec_declaration()}
    _, files = deployed("unicon/classic@v6")
    found = planned(primitives, task, files["request.yaml"].decode(), files, paths, **kw)
    assert found.plan is not None, found.problems
    return found.plan


@pytest.fixture(scope="module")
def islands() -> RunPlan:
    return _planned(ISLANDS, ISLANDS_PATHS)


@pytest.fixture(scope="module")
def mean() -> RunPlan:
    return _planned(MEAN, MEAN_PATHS, manifests={"programs/mean/program.yaml": MEAN_MANIFEST})


def _zipped(*entries: tuple[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    found = io.BytesIO()
    with zipfile.ZipFile(found, "w", method) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return found.getvalue()


def _link(name: str) -> bytes:
    found = io.BytesIO()
    with zipfile.ZipFile(found, "w") as archive:
        entry = zipfile.ZipInfo(name)
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(entry, "/etc/passwd")
    return found.getvalue()


def _lying(content: bytes) -> bytes:
    """A stored zip of `out/x` whose central directory says it is a byte
    shorter than it is."""
    found = bytearray(_zipped(("out/x", content), method=zipfile.ZIP_STORED))
    at = found.index(b"PK\x01\x02") + 24
    found[at : at + 4] = struct.pack("<I", len(content) - 1)
    return bytes(found)


def _read(content: bytes, *, item_mb: int = 1, items: int = 1) -> StepArtifact:
    return read_artifact(io.BytesIO(content), item_mb=item_mb, items=items, ceiling=CEILING)


OUTPUTS = ("outputs.json", b'{"schema_version": 6, "outputs": {"outcome": "finished"}}')
MB = 1024 * 1024
CEILING = 2048 * MB


# Artifacts


def test_an_artifact_gives_its_outputs_and_files_under_out() -> None:
    found = _read(_zipped(OUTPUTS, ("out/r1/output", b"3\n")))

    assert found.outputs == {"schema_version": 6, "outputs": {"outcome": "finished"}}
    assert found.files == {"out/r1/output": Upload(hashlib.sha256(b"3\n").hexdigest(), 2)}
    with found.open("out/r1/output") as opened:
        assert opened.read() == b"3\n"
    assert results_key(GRADING, "solution", "out/r1/output") == (
        f"results/{GRADING}/steps/solution/out/r1/output"
    )


def test_a_step_left_with_no_run_uploads_skipped_alone() -> None:
    assert _read(_zipped(("skipped", b""))).skipped
    with pytest.raises(Fault):
        _read(_zipped(("skipped", b""), OUTPUTS))


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"not a zip", id="not_a_zip"),
        pytest.param(_zipped(("out/x", b"1")), id="no_outputs"),
        pytest.param(_zipped(("outputs.json", b"{not json")), id="outputs_not_json"),
        pytest.param(_zipped(OUTPUTS, ("in/x", b"1")), id="outside_out"),
        pytest.param(_zipped(OUTPUTS, ("out/../outputs.json", b"1")), id="dot_dot"),
        pytest.param(_zipped(OUTPUTS, ("out/./x", b"1")), id="dot"),
        pytest.param(_zipped(OUTPUTS, ("out//x", b"1")), id="empty_segment"),
        pytest.param(_zipped(OUTPUTS, ("/out/x", b"1")), id="absolute"),
        pytest.param(_zipped(OUTPUTS, ("out\\x", b"1")), id="backslash"),
        pytest.param(_zipped(OUTPUTS, ("out/a\nb", b"1")), id="control"),
        pytest.param(_zipped(OUTPUTS, ("out/" + "x" * 1024, b"1")), id="long_path"),
        pytest.param(_zipped(OUTPUTS, ("out/x", b"1"), ("out/X", b"2")), id="alike_but_case"),
        pytest.param(_zipped(OUTPUTS, ("out/x", b"1" * (MB + 1))), id="file_over_cap"),
        pytest.param(_zipped(OUTPUTS, ("out/x", b"1" * MB), ("out/y", b"1")), id="files_over_cap"),
        pytest.param(_zipped(OUTPUTS, ("out/x", b"1"), method=zipfile.ZIP_BZIP2), id="bzip2"),
        pytest.param(
            _zipped(OUTPUTS, *[(f"out/{n}", b"") for n in range(UPLOADS_MAX + 2)]), id="too_many"
        ),
        pytest.param(_link("out/x"), id="link"),
        pytest.param(_lying(b"1234"), id="lying_size"),
    ],
)
def test_an_artifact_out_of_bounds_or_not_safe_is_the_steps_fault(content: bytes) -> None:
    with pytest.raises(Fault):
        _read(content)


def test_a_batch_may_write_what_each_of_its_items_may() -> None:
    content = _zipped(OUTPUTS, ("out/x", b"1" * MB), ("out/y", b"1" * MB))
    many = _zipped(OUTPUTS, *[(f"out/{n}", b"") for n in range(UPLOADS_MAX + 2)])

    assert len(_read(content, items=2).files) == 2
    assert len(_read(many, items=2).files) == UPLOADS_MAX + 2
    assert zip_cap(1, 2, CEILING) > 2 * MB


def test_an_artifact_is_never_past_the_deployments_ceiling_however_many_items() -> None:
    """64 MB for each of 1,000 runs passes every cap per item, but not the
    ceiling, zipped or unpacked; with none, only the caps per item hold."""
    assert zip_cap(64, 1000, CEILING) == CEILING
    assert zip_cap(64, 1000, None) > CEILING
    entry = zipfile.ZipInfo("out/x")
    entry.file_size = CEILING + 1
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(zipfile.ZipFile, "infolist", lambda self: [entry])
        with pytest.raises(Fault, match="over what the step may write"):
            _read(_zipped(OUTPUTS), item_mb=64, items=1000)


# outputs.json


def _batch(*runs: str, **outputs: Any) -> dict[str, Any]:
    entries = [
        {
            "run": run,
            "outputs": {
                "outcome": "finished",
                "ended": "finished",
                "memory_kb": 1,
                "time_ms": 1,
                "wall_time_ms": 1,
                "log": "",
            }
            | outputs,
        }
        for run in runs
    ]
    return {"schema_version": 6, "batch": entries}


def test_a_batch_answers_some_of_its_runs(islands: RunPlan) -> None:
    uploads = {"out/r1/stdout": Upload(SHA, 1), "out/r2/stdout": Upload(SHA, 2)}
    document = {
        "schema_version": 6,
        "batch": [
            {
                "run": run,
                "outputs": {
                    "outcome": "finished",
                    "ended": "finished",
                    "output": {"folder": f"out/{run}"},
                    "memory_kb": 1,
                    "time_ms": 1,
                    "wall_time_ms": 1,
                    "log": "",
                },
            }
            for run in ("r2", "r1")
        ],
    }

    found = read_outputs(document, islands.steps["solution"], ["r1", "r2", "r3"], uploads)

    assert [(item.run, item.files) for item in found] == [
        ("r2", {"out/r2/stdout": Upload(SHA, 2)}),
        ("r1", {"out/r1/stdout": Upload(SHA, 1)}),
    ]


@pytest.mark.parametrize(
    ("document", "fault"),
    [
        ("not an object", "contract"),
        ({"schema_version": 5, "outputs": {"outcome": "finished"}}, "contract"),
        ({"schema_version": 6, "error": "No isolate."}, "The step failed: No isolate."),
        ({"schema_version": 6, "outcome": "finished"}, "contract"),
        (_batch("r1", "r1", outcome="unfinished"), "one twice"),
        (_batch("r3", outcome="unfinished"), "does not do"),
        (_batch("r1", "r2", outcome="crashed"), "outcome is crashed, a word it does not list"),
        (_batch("r1", "r2", ended="Crashed"), "ended is Crashed, a word it does not list"),
        (_batch("r1", "r2", outcome="finished"), "leave out output"),
        (_batch("r1", "r2", output={"folder": "in/x"}), "not a folder"),
        (_batch("r1", "r2", outcome="unfinished", score=1), "declares no output score"),
        (_batch("r1", "r2", outcome="unfinished", memory_kb="a lot"), "not a number"),
        ({"schema_version": 6, "outputs": {"outcome": "finished"}}, "no batch"),
        (_batch("r1", "r2", outcome="unfinished", log="a \x00 byte"), "NUL"),
        ({"schema_version": 6, "outputs": {"outcome\x00": "finished"}}, "NUL"),
        ({"schema_version": 6, "error": "a \x00 byte"}, "NUL"),
    ],
)
def test_an_outputs_json_that_is_not_the_steps_outputs_is_a_fault(
    islands: RunPlan, document: object, fault: str
) -> None:
    with pytest.raises(Fault, match=fault):
        read_outputs(document, islands.steps["solution"], ["r1", "r2"], {})


def test_a_file_an_output_names_takes_a_name_an_upload_takes(islands: RunPlan) -> None:
    uploads = {
        path: Upload(SHA, 1)
        for path in ("out/r1/stdout", "out/my file/stdout", "out/bad/.git", "out/bad/ok")
    }

    def read(**outputs: Any) -> list[Any]:
        document = _batch("r1", outcome="unfinished", ended="crashed", **outputs)
        return read_outputs(document, islands.steps["solution"], ["r1"], uploads)

    # A job places what an upload may be named (Decision 10), and no more.
    with pytest.raises(Fault, match=r"'out/bad/\.git', which a job cannot place"):
        read(output={"folder": "out/bad"})
    [item] = read(output={"folder": "out/my file"})
    assert item.files == {"out/my file/stdout": Upload(SHA, 1)}


@pytest.mark.parametrize(
    ("outcome", "ended"), [("unfinished", "time_limit"), ("finished", "finished")]
)
def test_a_values_error_is_a_fact_of_the_run_whoever_gave_it(
    islands: RunPlan, outcome: str, ended: str
) -> None:
    """The organiser's checker gave it here; the entrant's code would be
    read the same way."""
    document = _batch("r1", outcome=outcome, ended=ended, values_error="score does not hold")

    [item] = read_outputs(document, islands.steps["compare"], ["r1"], {})

    assert (item.outputs["outcome"], item.outputs["values_error"]) == (
        outcome,
        "score does not hold",
    )
    assert not finished(item.outputs)


def test_an_item_finished_only_when_its_outcome_is_finished_with_no_values_error() -> None:
    assert finished({"outcome": "finished"})
    assert not finished({"outcome": "unfinished"})
    assert not finished({"outcome": "finished", "values_error": "score does not hold"})
    assert not finished({"outcome": "finished", "judge.values_error": "moves does not hold"})


# The pipeline left


def test_a_step_with_nothing_to_do_is_left_out_and_the_rest_keep_their_order(
    islands: RunPlan,
) -> None:
    """#630: the steps run in their order, so leaving one out keeps it."""
    early = islands.pipeline("grading")

    assert [held.step for held in early] == ["solution", "compare"]
    assert [held.step for held in without(early, ["solution"])] == ["compare"]
    assert [held.step for held in without(early, ["compare"])] == ["solution"]
    assert without(early, ["solution", "compare"]) == ()


# Result version 6


def _found(outcome: str = "finished", **outputs: Any) -> Found:
    return Found(str(uuid.uuid4()), {"outcome": outcome, **outputs})


def _id(test: str) -> str:
    return run_id_of(canonical({"input": f"{test}.in", "answer": f"{test}.ans"}))


EVERY = R1, R2, R3, R4 = tuple(map(_id, ["samples/1", "samples/2", "tests/3", "tests/4"]))


def _graded(
    skip: tuple[str, ...] = (), /, **changes: Found | Faulted | None
) -> dict[Item, Found | Faulted]:
    """Every run of islands but `skip` graded, each finished, the samples
    scoring 1 in 12 ms and the tests 0 in 20 ms, but what `changes` gives,
    as `<step>_<run>`, the run by its place as r1 to r4: none takes the
    item out."""
    found: dict[Item, Found | Faulted | None] = {("build-compare", None): _found(log="")}
    for run in EVERY:
        if run in skip:
            continue
        sample = run in (R1, R2)
        found[("solution", run)] = _found(
            ended="finished",
            memory_kb=1500,
            time_ms=12 if sample else 20,
            output={"folder": "out/o"},
            log="built",
        )
        found[("compare", run)] = _found(
            ended="finished",
            memory_kb=1,
            time_ms=1,
            score=1 if sample else 0,
            verdict="accepted" if sample else "wrong_answer",
            output={"folder": "out/o"},
            log="",
        )
    for name, value in changes.items():
        step, _, run = name.partition("_")
        found[(step, EVERY[int(run[1:]) - 1] if run else None)] = value
    return {item: value for item, value in found.items() if value is not None}


def test_a_result_gives_each_run_its_reports_and_texts(islands: RunPlan) -> None:
    found = _graded(
        solution_r2=_found(
            "unfinished", ended="time_limit", memory_kb=900, time_ms=2000, log="built"
        ),
        compare_r2=None,
    )

    result = result_of(islands, "grading", frozenset(), found)

    assert violation(result, "result", "result_v6") is None
    assert all("state" not in run for run in result["runs"])
    assert result["runs"][0]["reports"] == {"memory_kb": 1500, "score": 1, "time_ms": 12}
    # Outcome reports are words kept inline.
    assert result["runs"][0]["outcomes"] == {"ended": "finished", "verdict": "accepted"}
    assert result["runs"][0]["texts"] == {}
    # A run whose program ran out of time stops there, with what it measured
    # and how it ended.
    assert result["runs"][1]["reports"] == {"memory_kb": 900, "time_ms": 2000}
    assert result["runs"][1]["outcomes"] == {"ended": "time_limit"}
    # A run the checker called wrong counts its reports as any other.
    assert result["runs"][2]["reports"] == {"memory_kb": 1500, "score": 0, "time_ms": 20}
    assert result["runs"][2]["outcomes"] == {"ended": "finished", "verdict": "wrong_answer"}
    log = found[("solution", R1)]
    assert isinstance(log, Found)
    assert result["once"]["texts"] == {"log": {"output": log.id, "name": "log"}}
    # Each batch step that compiles, the checker too, gives its outcome once.
    assert result["once"]["steps"] == {"solution": "finished", "compare": "finished"}
    assert all("log" not in run["texts"] for run in result["runs"])
    assert result["error"] is None and result["run_log"] is None


def test_a_skipped_run_and_a_fault_are_states(islands: RunPlan) -> None:
    found = _graded((R1,), solution_r2=Faulted("The step solution faulted: no JSON."))

    result = result_of(islands, "grading", frozenset({R1}), found)

    assert [(run["id"], run.get("state")) for run in result["runs"]] == [
        (R1, "skipped"),
        (R2, "system_error"),
        (R3, None),
        (R4, None),
    ]
    assert result["error"] == "The step solution faulted: no JSON."
    assert violation(result, "result", "result_v6") is None


def test_a_step_that_gave_nothing_is_a_system_error_but_a_stop_before_it_is_not(
    islands: RunPlan,
) -> None:
    missing = result_of(islands, "grading", frozenset(), _graded(compare_r1=None))
    stopped = _graded(
        **{f"solution_r{n}": _found("compile_error", log="error") for n in range(1, 5)},
        **{f"compare_r{n}": None for n in range(1, 5)},
    )

    assert missing["error"] == f"The step compare gave nothing for the run {R1}."
    result = result_of(islands, "grading", frozenset(), stopped)
    assert [run.get("state") for run in result["runs"]] == [None] * 4
    assert result["error"] is None


JUDGED_THEN = JUDGED.replace(
    "links: [entrant <-> judge]\noutputs:\n",
    """\
  - id: after
    use: unicon/exec
    with:
      program: ["${{ inputs.judge }}"]
      language: python
      memory_limit: 64
      data:
        facts: ${{ steps.judge.facts }}
links: [entrant <-> judge]
outputs:
  why: ${{ steps.judge.values_error }}
  after_ms: ${{ steps.after.time_ms }}
""",
)
JUDGED_THEN_TASK = JUDGED_TASK.replace("  time_limit: 1\n", "").replace(
    "scoring:", "runs:\n  - {time_limit: 1}\nscoring:"
)


def test_a_programs_values_error_stops_the_run_with_its_texts_kept() -> None:
    plan = planned(
        {"unicon/exec": exec_declaration()},
        JUDGED_THEN_TASK,
        JUDGED_THEN,
        {"request.yaml": JUDGED_THEN.encode()},
        JUDGED_PATHS,
        manifests={"judge/program.yaml": JUDGE_MANIFEST},
    ).plan
    assert plan is not None
    [run] = plan.runs
    program: dict[str, Any] = {
        "output": {"folder": "out/o"},
        "time_ms": 3,
        "wall_time_ms": 3,
        "memory_kb": 1,
        "ended": "finished",
        "ended_at": 3,
        "log": "",
        "facts": {"file": "out/facts.json"},
    }
    game = _found(
        **{f"entrant.{name}": value for name, value in program.items()},
        **{f"judge.{name}": value for name, value in program.items()},
        **{"judge.values_error": "moves does not hold"},
    )
    found: dict[Item, Found | Faulted] = {
        ("build-entrant+judge-judge", None): _found(log=""),
        ("build-after", None): _found(log=""),
        ("entrant+judge", run.id): game,
    }

    result = result_of(plan, "grading", frozenset(), found)

    assert result["error"] is None
    assert "state" not in result["runs"][0]
    assert result["runs"][0]["texts"] == {"why": {"output": game.id, "name": "judge.values_error"}}
    assert "after_ms" not in result["runs"][0]["reports"]


def test_a_values_error_stays_on_the_run_when_the_workflow_does_not_name_it() -> None:
    unnamed = JUDGED_THEN.replace("  why: ${{ steps.judge.values_error }}\n", "")
    plan = planned(
        {"unicon/exec": exec_declaration()},
        JUDGED_THEN_TASK,
        unnamed,
        {"request.yaml": unnamed.encode()},
        JUDGED_PATHS,
        manifests={"judge/program.yaml": JUDGE_MANIFEST},
    ).plan
    assert plan is not None
    [run] = plan.runs
    program: dict[str, Any] = {
        "output": {"folder": "out/o"},
        "time_ms": 3,
        "wall_time_ms": 3,
        "memory_kb": 1,
        "ended": "finished",
        "ended_at": 3,
        "log": "",
        "facts": {"file": "out/facts.json"},
    }
    game = _found(
        **{f"entrant.{name}": value for name, value in program.items()},
        **{f"judge.{name}": value for name, value in program.items()},
        **{"judge.values_error": "moves does not hold"},
    )
    found: dict[Item, Found | Faulted] = {
        ("build-entrant+judge-judge", None): _found(log=""),
        ("build-after", None): _found(log=""),
        ("entrant+judge", run.id): game,
    }

    result = result_of(plan, "grading", frozenset(), found)

    assert result["runs"][0]["texts"] == {
        "judge_values_error": {"output": game.id, "name": "judge.values_error"}
    }
    assert violation(result, "result", "result_v6") is None


def test_a_runs_states_are_the_ones_result_schema_lists() -> None:
    listed = json.loads(schema_text("result"))["$defs"]["run_result"]["properties"]["state"]
    assert set(get_args(RunState)) == set(listed["enum"])


def test_a_values_error_is_never_kept_under_an_output_the_workflow_names() -> None:
    """An entrant reads a run's texts by the names its run entry shows, so
    the judge's staff-only text is not kept under the workflow's output
    `judge_values_error`, which `after` gives and never gave here."""
    taken = JUDGED_THEN.replace(
        "  why: ${{ steps.judge.values_error }}\n",
        "  judge_values_error: ${{ steps.after.values_error }}\n",
    )
    plan = planned(
        {"unicon/exec": exec_declaration()},
        JUDGED_THEN_TASK,
        taken,
        {"request.yaml": taken.encode()},
        JUDGED_PATHS,
        manifests={"judge/program.yaml": JUDGE_MANIFEST},
    ).plan
    assert plan is not None
    [run] = plan.runs
    program: dict[str, Any] = {
        "output": {"folder": "out/o"},
        "time_ms": 3,
        "wall_time_ms": 3,
        "memory_kb": 1,
        "ended": "finished",
        "ended_at": 3,
        "log": "",
        "facts": {"file": "out/facts.json"},
    }
    game = _found(
        **{f"entrant.{name}": value for name, value in program.items()},
        **{f"judge.{name}": value for name, value in program.items()},
        **{"judge.values_error": "moves does not hold"},
    )
    found: dict[Item, Found | Faulted] = {
        ("build-entrant+judge-judge", None): _found(log=""),
        ("build-after", None): _found(log=""),
        ("entrant+judge", run.id): game,
    }

    result = result_of(plan, "grading", frozenset(), found)

    assert result["runs"][0]["texts"] == {}


def test_a_compile_error_from_a_batch_step_ends_every_run_and_is_told_once(
    islands: RunPlan,
) -> None:
    """The entrant's code is compiled once by the batch step `solution`: on
    `compile_error` every item ends so and nothing after it runs. The result
    gives the compile error once under `once`, which
    the compiled fact reads, and the log once, from the batch's first item,
    never in a run's own texts; each run tells it ended so by its own item."""
    first = _found("compile_error", log="error: expected ';'")
    found = _graded(
        **{
            f"solution_r{n}": _found("compile_error", log="error: expected ';'")
            for n in range(1, 5)
        },
        **{f"compare_r{n}": None for n in range(1, 5)},
    )
    found[("solution", R1)] = first

    result = result_of(islands, "grading", frozenset(), found)

    assert violation(result, "result", "result_v6") is None
    assert [(run["id"], run.get("state"), run["reports"]) for run in result["runs"]] == [
        (run, None, {}) for run in EVERY
    ]
    assert result["once"]["steps"] == {"solution": "compile_error"}
    assert result["once"]["texts"] == {"log": {"output": first.id, "name": "log"}}
    ended = [found[("solution", run)] for run in EVERY]
    assert all(
        isinstance(item, Found) and item.outputs["outcome"] == "compile_error" for item in ended
    )
    # A program that never ran has no ending of its own.
    assert [(run["outcomes"], run["texts"]) for run in result["runs"]] == [({}, {})] * 4
    assert result["error"] is None


def test_an_outcome_a_batch_step_gives_per_item_is_not_told_once(islands: RunPlan) -> None:
    """A crash of one item is that run's alone: the step's once outcome
    stays finished."""
    found = _graded(solution_r1=_found("unfinished", ended="crashed", log="built"), compare_r1=None)

    result = result_of(islands, "grading", frozenset(), found)

    assert [run.get("state") for run in result["runs"]] == [None] * 4
    assert result["runs"][0]["reports"] == {}
    assert result["once"]["steps"] == {"solution": "finished", "compare": "finished"}


def test_a_64_kb_text_on_a_thousand_runs_stays_under_the_cap(islands: RunPlan) -> None:
    runs = tuple(
        RunEntry(id=f"r{n}", key={"input": f"tests/{n}.in"}, early=True) for n in range(1000)
    )
    first: dict[str, PipelineStep] = {}
    for held in islands.pipeline("grading"):
        first.setdefault(held.step, held)
    grading = tuple(
        held.model_copy(
            update={
                "runs": None if held.runs is None else tuple(run.id for run in runs),
            }
        )
        for step, held in first.items()
    )
    why = ReportEntry(step="compare", output="values_error")
    plan = islands.model_copy(
        update={
            "runs": runs,
            "pipelines": {**islands.pipelines, "grading": grading},
            "reports": {**islands.reports, "why": why},
        }
    )
    text = "x" * 64 * 1024
    found: dict[Item, Found | Faulted] = {("build-compare", None): _found(log="")}
    for run in runs:
        found[("solution", run.id)] = _found(ended="finished", memory_kb=1, time_ms=1, log=text)
        found[("compare", run.id)] = _found(
            ended="finished", memory_kb=1, time_ms=1, values_error=text, log=""
        )

    result = result_of(plan, "grading", frozenset(), found)

    assert len(json.dumps(result).encode()) < RESULT_MAX
    assert result["runs"][999]["texts"]["why"]["name"] == "values_error"


# The fake store


async def test_the_fake_stores_links_allow_reading_one_object_for_a_while() -> None:
    clock = FakeClock()
    store = FakeObjects(clock)
    await store.write("results/a", io.BytesIO(b"a"))
    store.objects["results/b"] = b"b"
    get = store.get_url("results/a", expires_in=timedelta(minutes=15))

    assert store.get(get) == b"a"
    with pytest.raises(Forbidden):
        store.put(get, b"replaced")
    with pytest.raises(Forbidden):
        store.get(get.replace("results/a", "results/b").split("?")[0] + "?signature=wrong")
    with pytest.raises(NotFound):
        store.get(store.get_url("results/none", expires_in=timedelta(minutes=15)))
    clock.advance(timedelta(minutes=15, seconds=1))
    with pytest.raises(Forbidden):
        store.get(get)


def _with_mean(
    changes: Mapping[Item, Found | Faulted | None] = {},
) -> dict[Item, Found | Faulted]:
    """Every run of the plan with a value's program graded, as `_graded`
    grades them, the program reporting a mean of 0.5, but what `changes`
    gives."""
    found = _graded()
    found[("build-mean", None)] = _found(log="")
    found[("exec-mean", None)] = _found(
        mean=Decimal("0.5"), memory_kb=1, time_ms=3, output={"folder": "out/o"}, log=""
    )
    for item, value in changes.items():
        if value is None:
            found.pop(item, None)
        else:
            found[item] = value
    return found


def test_a_values_program_runs_in_the_score_run_and_its_number_goes_in_values(
    mean: RunPlan,
) -> None:
    order = step_order(mean, "grading")

    assert "exec-mean" not in order and "build-mean" not in order
    assert step_order(mean, "score") == ("exec-mean",)
    assert chain_of(mean, order, mean.held_runs(), R3) == [
        ("solution", R3),
        ("compare", R3),
    ]
    result = result_of(mean, "grading", frozenset(), _with_mean())
    assert "values" not in result
    score = score_of(mean, _with_mean())
    assert (score["values"], score["error"]) == ({"mean": Decimal("0.5")}, None)
    assert violation(result, "result", "result_v6") is None
    assert violation({**result, "values": {"mean": 1}}, "result", "result_v6") is not None
    assert [run["id"] for run in result["runs"]] == list(EVERY)
    assert result["error"] is None


@pytest.mark.parametrize(
    ("program", "error"),
    [
        (Faulted("The step exec-mean faulted: no JSON."), "The step exec-mean faulted: no JSON."),
        (None, "The step exec-mean gave nothing."),
    ],
)
def test_a_programs_step_that_faulted_or_gave_nothing_is_the_score_runs_error(
    mean: RunPlan, program: Faulted | None, error: str
) -> None:
    score = score_of(mean, _with_mean({("exec-mean", None): program}))

    assert (score["values"], score["missing"]) == ({}, {})
    assert score["error"] == error


@pytest.mark.parametrize(
    ("program", "why"),
    [
        (
            _found("unfinished", ended="crashed", memory_kb=1, time_ms=3),
            "The program of mean ended crashed.",
        ),
        (
            _found(memory_kb=1, time_ms=3, values_error="mean is 2, above at_most 1"),
            "The program of mean gave no values: mean is 2, above at_most 1",
        ),
        (_found(memory_kb=1, time_ms=3), "The program of mean wrote no mean."),
    ],
)
def test_a_program_that_gave_no_number_gives_its_value_nothing_with_why(
    mean: RunPlan, program: Found, why: str
) -> None:
    score = score_of(mean, _with_mean({("exec-mean", None): program}))

    assert score == {"values": {}, "missing": {"mean": why}, "error": None}
    # A value given nothing is missing, not waiting for staff.
    assert unreported(score, ["mean"]) == frozenset()


def test_a_save_check_needs_no_fault_every_step_done_once_finished_and_each_check_passed() -> None:
    runs = [{}, {"state": "skipped"}]

    assert all_passed({"runs": runs, "once": {"steps": {"build-mean": "finished"}}})
    assert not all_passed({"runs": runs, "once": {"steps": {"build-mean": "compile_error"}}})
    assert not all_passed({"runs": [{"state": "system_error"}]})
    assert not all_passed({"runs": runs, "checks": [{"passed": True}, {"passed": False}]})
    assert not all_passed(None)


def test_a_value_its_program_gave_no_number_waits() -> None:
    graded = {"runs": [{}, {"state": "system_error"}], "error": "x"}

    assert unreported({**graded, "values": {"a": 1}}, ["a", "b"]) == {"b"}
    assert unreported({"runs": [], "error": None}, ["a"]) == {"a"}
    assert unreported(None, ["a"]) == {"a"}


def test_a_checks_entry_takes_its_score_runs_numbers_and_why_one_has_none() -> None:
    entry: dict[str, Any] = {"runs": [], "error": None}
    score = {"values": {"mean": 1}, "missing": {"spread": "The program of spread wrote no x."}}

    assert with_score(entry, score, "faulted") == {
        "runs": [],
        "values": {"mean": 1},
        "missing": {"spread": "The program of spread wrote no x."},
        "error": "faulted",
    }

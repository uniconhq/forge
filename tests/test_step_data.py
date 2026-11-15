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
from typing import Any

import pytest

from forge.adapters.objects.fake import FakeObjects
from forge.domain.clock import FakeClock
from forge.domain.contracts import violation
from forge.domain.errors import Forbidden, NotFound
from forge.domain.plan_basics import RESULT_MAX
from forge.domain.run_plan import PipelineStep, RunEntry, RunPlan
from forge.domain.run_task import canonical
from forge.domain.run_task.show_rules import run_id_of
from forge.domain.step_data import (
    UPLOADS_MAX,
    Fault,
    Faulted,
    Found,
    Item,
    StepArtifact,
    Upload,
    all_accepted,
    chain_of,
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
    MEAN,
    MEAN_MANIFEST,
    MEAN_PATHS,
    deployed,
    mirrored,
)

SHA = "0" * 64
GRADING = uuid.UUID("0199a2c1-6b7e-7c3a-9f10-5d2e4b8a6c31")


def _planned(task: str, paths: frozenset[str], **kw: Any) -> RunPlan:
    primitives = {
        "unicon/exec@v4": mirrored("exec"),
    }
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


OUTPUTS = ("outputs.json", b'{"schema_version": 6, "outputs": {"outcome": "accepted"}}')
MB = 1024 * 1024
CEILING = 2048 * MB


# Artifacts


def test_an_artifact_gives_its_outputs_and_files_under_out() -> None:
    found = _read(_zipped(OUTPUTS, ("out/r1/output", b"3\n")))

    assert found.outputs == {"schema_version": 6, "outputs": {"outcome": "accepted"}}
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

    assert len(_read(content, items=2).files) == 2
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
            "outputs": {"outcome": "accepted", "memory_kb": 1, "time_ms": 1, "log": ""} | outputs,
        }
        for run in runs
    ]
    return {"schema_version": 6, "batch": entries}


def test_a_batch_answers_some_of_its_runs(islands: RunPlan) -> None:
    uploads = {"out/r1": Upload(SHA, 1), "out/r2": Upload(SHA, 2)}
    document = {
        "schema_version": 6,
        "batch": [
            {
                "run": run,
                "outputs": {
                    "outcome": "accepted",
                    "output": {"file": f"out/{run}"},
                    "memory_kb": 1,
                    "time_ms": 1,
                    "log": "",
                },
            }
            for run in ("r2", "r1")
        ],
    }

    found = read_outputs(document, islands.steps["solution"], ["r1", "r2", "r3"], uploads)

    assert [(item.run, item.files) for item in found] == [
        ("r2", {"out/r2": Upload(SHA, 2)}),
        ("r1", {"out/r1": Upload(SHA, 1)}),
    ]


@pytest.mark.parametrize(
    ("document", "fault"),
    [
        ("not an object", "contract"),
        ({"schema_version": 5, "outputs": {"outcome": "accepted"}}, "contract"),
        ({"schema_version": 6, "error": "No isolate."}, "The step failed: No isolate."),
        ({"schema_version": 6, "verdict": "accepted"}, "contract"),
        (_batch("r1", "r1", outcome="wrong_answer"), "one twice"),
        (_batch("r3", outcome="wrong_answer"), "does not do"),
        (_batch("r1", "r2", outcome="great"), "no outcome"),
        (_batch("r1", "r2", outcome="accepted"), "leave out output"),
        (_batch("r1", "r2", output={"file": "out/missing"}), "did not upload"),
        (_batch("r1", "r2", output={"file": "in/x"}), "not a file"),
        (_batch("r1", "r2", outcome="wrong_answer", score=1), "declares no output score"),
        (_batch("r1", "r2", outcome="wrong_answer", memory_kb="a lot"), "not a number"),
        ({"schema_version": 6, "outputs": {"outcome": "accepted"}}, "no batch"),
        (_batch("r1", "r2", outcome="wrong_answer", message="a \x00 byte"), "NUL"),
        ({"schema_version": 6, "outputs": {"outcome\x00": "accepted"}}, "NUL"),
        ({"schema_version": 6, "error": "a \x00 byte"}, "NUL"),
    ],
)
def test_an_outputs_json_that_is_not_the_steps_outputs_is_a_fault(
    islands: RunPlan, document: object, fault: str
) -> None:
    with pytest.raises(Fault, match=fault):
        read_outputs(document, islands.steps["solution"], ["r1", "r2"], {})


def test_a_file_an_output_names_must_be_one_a_job_can_place(islands: RunPlan) -> None:
    uploads = {
        path: Upload(SHA, 1)
        for path in ("out/r1", "out/my file", "out/extras/-x", "out/extras/ok", "out/a b")
    }

    def read(**outputs: Any) -> list[Any]:
        document = _batch("r1", outcome="wrong_answer", **outputs)
        return read_outputs(document, islands.steps["solution"], ["r1"], uploads)

    with pytest.raises(Fault, match="'out/my file', which a job cannot place"):
        read(output={"file": "out/my file"})
    with pytest.raises(Fault, match="'out/extras/-x', which a job cannot place"):
        read(extras={"folder": "out/extras"})
    [item] = read(output={"file": "out/r1"})
    assert item.files == {"out/r1": Upload(SHA, 1)}


# The pipeline left


def test_a_step_with_nothing_to_do_is_left_out_and_the_rest_keep_their_order(
    islands: RunPlan,
) -> None:
    """#630: the steps run in their order, so leaving one out keeps it."""
    early = islands.pipeline("grading")

    assert [held.name for held in early] == ["solution", "compare"]
    assert [held.name for held in without(early, ["solution"])] == ["compare"]
    assert [held.name for held in without(early, ["compare"])] == ["solution"]
    assert without(early, ["solution", "compare"]) == ()


# Result version 6


def _found(outcome: str = "accepted", **outputs: Any) -> Found:
    return Found(str(uuid.uuid4()), {"outcome": outcome, **outputs})


def _id(test: str) -> str:
    return run_id_of(canonical({"input": f"{test}.in", "answer": f"{test}.ans"}))


EVERY = R1, R2, R3, R4 = tuple(map(_id, ["samples/1", "samples/2", "tests/3", "tests/4"]))


def _graded(
    skip: tuple[str, ...] = (), /, **changes: Found | Faulted | None
) -> dict[Item, Found | Faulted]:
    """Every run of islands but `skip` graded, each accepted, the samples
    scoring 1 in 12 ms and the tests 0 in 20 ms, but what `changes` gives,
    as `<step>_<run>`, the run by its place as r1 to r4: none takes the
    item out."""
    found: dict[Item, Found | Faulted | None] = {("build-compare", None): _found(log="")}
    for run in EVERY:
        if run in skip:
            continue
        sample = run in (R1, R2)
        found[("solution", run)] = _found(
            memory_kb=1500, time_ms=12 if sample else 20, output={"file": "out/o"}, log="built"
        )
        found[("compare", run)] = _found(
            memory_kb=1,
            time_ms=1,
            score=1 if sample else 0,
            output={"file": "out/o"},
            message="Right.",
            log="",
        )
    for name, value in changes.items():
        step, _, run = name.partition("_")
        found[(step, EVERY[int(run[1:]) - 1] if run else None)] = value
    return {item: value for item, value in found.items() if value is not None}


def test_a_result_gives_each_run_its_verdict_and_reports(islands: RunPlan) -> None:
    found = _graded(compare_r2=_found("wrong_answer"))

    result = result_of(islands, "grading", frozenset(), found)

    assert violation(result, "result", "result_v6") is None
    assert [(run["id"], run["verdict"], run["passed"]) for run in result["runs"]] == [
        (R1, "accepted", 1),
        (R2, "wrong_answer", 0),
        (R3, "accepted", 1),
        (R4, "accepted", 1),
    ]
    assert result["runs"][0]["reports"] == {"memory_kb": 1500, "score": 1, "time_ms": 12}
    assert result["runs"][1]["reports"] == {"memory_kb": 1500, "time_ms": 12}
    log = found[("solution", R1)]
    assert isinstance(log, Found)
    assert result["once"]["texts"] == {"log": {"output": log.id, "name": "log"}}
    # Each batch step that compiles, the checker too, gives its outcome once.
    assert result["once"]["outcomes"] == {"solution": "accepted", "compare": "accepted"}
    assert all("log" not in run["texts"] for run in result["runs"])
    assert result["error"] is None and result["run_log"] is None


def test_a_skipped_run_and_a_fault_are_verdicts(islands: RunPlan) -> None:
    found = _graded((R1,), solution_r2=Faulted("The step solution faulted: no JSON."))

    result = result_of(islands, "grading", frozenset({R1}), found)

    assert [(run["id"], run["verdict"]) for run in result["runs"]] == [
        (R1, "skipped"),
        (R2, "system_error"),
        (R3, "accepted"),
        (R4, "accepted"),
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
    assert [run["verdict"] for run in result["runs"]] == ["compile_error"] * 4
    assert result["error"] is None


def test_staff_texts_are_kept_once_per_item_this_pipeline_did(islands: RunPlan) -> None:
    found = _graded(compare_r1=_found(score=0, memory_kb=1, time_ms=1, staff_message="Look."))

    result = result_of(islands, "grading", frozenset(), found)

    [staff] = result["staff"]
    assert (staff["step"], staff["run"], staff["staff_message"]["name"]) == (
        "compare",
        R1,
        "staff_message",
    )
    assert result_of(islands, "save", frozenset(), found)["staff"] == []


def test_a_compile_error_from_a_batch_step_is_every_runs_verdict_and_told_once(
    islands: RunPlan,
) -> None:
    """The entrant's code is compiled once by the batch step `solution`: on
    `compile_error` every item ends so and nothing after it runs. The result
    gives each run that verdict, the compile error once under `once`, which
    the compiled fact reads, and the log once, from the batch's first item,
    never in a run's own texts."""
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
    assert [(run["id"], run["verdict"], run["passed"]) for run in result["runs"]] == [
        (run, "compile_error", 0) for run in EVERY
    ]
    assert result["once"]["outcomes"] == {"solution": "compile_error"}
    assert result["once"]["texts"] == {"log": {"output": first.id, "name": "log"}}
    assert all(run["texts"] == {} for run in result["runs"])
    assert result["error"] is None


def test_an_outcome_a_batch_step_gives_per_item_is_not_told_once(islands: RunPlan) -> None:
    """A runtime error of one item is that run's alone: the step's once
    outcome stays accepted."""
    found = _graded(solution_r1=_found("runtime_error", log="built"), compare_r1=None)

    result = result_of(islands, "grading", frozenset(), found)

    assert [run["verdict"] for run in result["runs"]] == [
        "runtime_error",
        "accepted",
        "accepted",
        "accepted",
    ]
    assert result["once"]["outcomes"] == {"solution": "accepted", "compare": "accepted"}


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
                "name": step,
                "runs": None if held.runs is None else tuple(run.id for run in runs),
            }
        )
        for step, held in first.items()
    )
    plan = islands.model_copy(
        update={"runs": runs, "pipelines": {**islands.pipelines, "grading": grading}}
    )
    text = "x" * 64 * 1024
    found: dict[Item, Found | Faulted] = {("build-compare", None): _found(log="")}
    for run in runs:
        found[("solution", run.id)] = _found(memory_kb=1, time_ms=1, label=text, log=text)
        found[("compare", run.id)] = _found(score=1, memory_kb=1, time_ms=1, message=text, log="")

    result = result_of(plan, "grading", frozenset(), found)

    assert len(json.dumps(result).encode()) < RESULT_MAX
    assert result["runs"][999]["message"]["name"] == "message"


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
        mean=Decimal("0.5"), memory_kb=1, time_ms=3, output={"file": "out/o"}, log=""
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
    assert [run["id"] for run in result["runs"]] == list(EVERY)
    assert result["error"] is None


@pytest.mark.parametrize(
    ("program", "error"),
    [
        (Faulted("The step exec-mean faulted: no JSON."), "The step exec-mean faulted: no JSON."),
        (None, "The step exec-mean gave nothing."),
        (_found("runtime_error", memory_kb=1, time_ms=3), "The step exec-mean gave nothing."),
        (_found(memory_kb=1, time_ms=3), "The step exec-mean gave nothing."),
    ],
)
def test_a_program_that_faulted_or_gave_no_number_is_the_score_runs_error(
    mean: RunPlan, program: Found | Faulted | None, error: str
) -> None:
    score = score_of(mean, _with_mean({("exec-mean", None): program}))

    assert score["values"] == {}
    assert score["error"] == error


def test_a_save_check_needs_every_step_done_once_accepted() -> None:
    runs = [{"verdict": "accepted"}, {"verdict": "skipped"}]

    assert all_accepted({"runs": runs, "once": {"outcomes": {"build-mean": "accepted"}}})
    assert not all_accepted({"runs": runs, "once": {"outcomes": {"build-mean": "compile_error"}}})
    assert not all_accepted({"runs": [{"verdict": "wrong_answer"}]})
    assert not all_accepted(None)


def test_a_value_its_program_gave_no_number_waits() -> None:
    accepted = {"runs": [{"verdict": "accepted"}, {"verdict": "wrong_answer"}], "error": "x"}

    assert unreported({**accepted, "values": {"a": 1}}, ["a", "b"]) == {"b"}
    assert unreported({"runs": [], "error": None}, ["a"]) == {"a"}
    assert unreported(None, ["a"]) == {"a"}


def test_a_checks_entry_takes_its_score_runs_numbers_and_staff_lines() -> None:
    graded = {"step": "solution", "run": "r1", "log": {}}
    program = {"step": "exec-mean", "run": None}
    entry = {"staff": [graded], "error": None}
    score = {"values": {"mean": 1}, "staff": [program], "error": None}

    assert with_score(entry, score, "faulted") == {
        "staff": [graded, program],
        "values": {"mean": 1},
        "error": "faulted",
    }

"""What a task's step hands back in its run (SIMPLER-CORE.md 11.6, 11.9),
in the words the services read it with: its artifact, what its
`outputs.json` must be, and result version 6.

**A step's artifact**, `out-<step path>`, is a zip of its `outputs.json`
and its files under `out/`, or of the one file `skipped` for a step left
with no run. It is read within caps scaled by the step's items: each file
at most the step's `output_mb`, its files together that for each item, at
most `UPLOADS_MAX` files for each item, and `outputs.json` `OUTPUTS_MB` for
each item, and the whole never past
the deployment's ceiling, zipped or not. It is read from a file, each of its files
read through once for its hash and size and again as it is kept, never
held whole. Each name is safe (no
empty, `.` or `..` segment, no `\\`, none alike but for case), each entry
a plain file, stored or deflated, read no larger than it says. Its files
are kept under `results/<grading>/steps/<step>/`, so nothing a primitive
or an entrant names reaches outside the step's own prefix.

**An `outputs.json`** is read against the primitive contract's
`outputs_file`, at version 6, then against the step: a step done per run
answers with a batch, each run once and only runs the step does, a step
done once answers with `outputs`, every output is one the step declares, of its type,
outcome among them, an outcome one of the words it lists, a required one
present once the item `finished` with its values read, and every file or
folder it names one the step uploaded, each name in its path one a job may
place (`NAME`), and no text holding a NUL, which the database keeps in no
text. Anything else, an `error` included, is a fault of the step: nothing
it wrote is kept. A `values_error`, whoever's program gave it, is no
fault: it is a fact of that run, kept as a text even when the workflow
does not name it, so staff can read why. An entrant reads only texts a
run entry names.

**Result version 6** is built when a pipeline has ended. Each run goes
through every step of the pipeline it reads, in the plan's order, done
once or for that run, until an item that did not finish cleanly: whose
outcome is not `finished`, or which gave a `values_error` for any
program. Its `state` is
`skipped` when a part it is made from was not given, and `system_error`
when a step faulted or gave nothing for it with no earlier step stopping
it, which names the first such in `error`; a run its steps graded has
none. Its number reports and its outcome reports, each a word, sit in the
result; every text report is named by the stored output that holds it and
its name, `{"output": <id>, "name": <name>}`, so a 64 KB text on each of a
thousand runs leaves the result small. Reports of steps done once go in
`once` on the grading whose pipeline ran the step, with the outcome each
of those steps returned (`steps`), which the `compiled` fact reads. So do
the outputs and outcomes a step done per run gives the same for every item
of its batch (`once_outputs`, `once_outcomes`), such as a compile log and a
`compile_error`, read from the first item it gave in the pipeline, and
`finished` when that item's outcome is not one of them; those outputs are
not each run's reports too.

**A save's checks** (SIMPLER-CORE.md 9.6) are graded in its pipeline by
each check's copies of the steps graded per submission: a check's run goes
through the steps done at the save and its own check's copies, and no
grading's run through any copy. The save's result keeps each check's
runs, steps done once and values' numbers under `checks`, its steps named
as the workflow names them, for its expectations to be read against
(`run_results.check_failing`).

**A value's program** is no step of any run's: it runs in the score run
(`score_of`), reading a grading's runs whole, each run's id, key, state,
number reports and outcome reports, and writes the value's number, which the score row's
result keeps under `values`, and a save's check entry too (`with_score`).
A program that did not finish, gave a `values_error` or wrote no number
gives its value nothing, kept with the reason under `missing`; only a
program's step that faulted or gave nothing is a fault of the score run,
named in its `error`, never a run's.
"""

import hashlib
import re
import stat
import zipfile
import zlib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import IO, Any, Literal

from forge.domain import exact_json
from forge.domain.blocks.evaluate import SYSTEM_ERROR
from forge.domain.contracts import violation
from forge.domain.run_plan import (
    FINISHED,
    PipelineKind,
    PipelineStep,
    RunPlan,
    RunStep,
    builds_packages,
)

RESULT_VERSION = 6
"""The result a task's pipeline makes, `result.schema.json`'s version 6."""
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
"""One segment of a path the job places a file at."""
UPLOAD_PATH = re.compile(r"out(/(?!\.\.?(/|$))[^/\x00-\x1f\x7f]+)+")
UPLOADS_MAX = 1024
"""The most files one item of a step may upload."""
UPLOAD_PATH_MAX = 1024
"""The most bytes of an upload's path, in UTF-8."""
OUTPUTS_FILE = "outputs.json"
SKIPPED_FILE = "skipped"
OUTPUTS_MB = 1
"""What a step's `outputs.json` may take, per item."""
ENTRY_HEADERS = 2 * UPLOAD_PATH_MAX + 128
"""The most a zip's headers take per entry: its name twice and the rest."""
MB = 1024 * 1024
CHUNK = MB
VALUES_ERROR = "values_error"
"""exec's output saying why a program given a manifest gave no values."""
SKIPPED = "skipped"
OUTCOME = "outcome"
RunState = Literal["skipped", "system_error"]
"""A run's state in a result, none for a run its steps graded: `skipped`
when a part it is made from was not given, `system_error` when a step
faulted or gave nothing for it."""


def results_key(grading: object, step: str, path: str) -> str:
    """Where one file a step uploaded is kept in the results store."""
    return f"results/{grading}/steps/{step}/{path}"


def runs_file(result: Mapping[str, Any]) -> bytes:
    """The runs file of a grading's result, which a value's program reads:
    each run's id, key, state, number reports and outcome reports."""
    kept = ("id", "key", "state", "reports", "outcomes")
    runs = [{name: run[name] for name in kept if name in run} for run in result["runs"]]
    return exact_json.dumps({"runs": runs}).encode()


def skipped_runs(plan: RunPlan, inputs: Mapping[str, Any]) -> frozenset[str]:
    """The runs a version 6 submission's `inputs` skips: each made from a
    part of an entrant input that was not given."""
    return frozenset(
        run.id
        for run in plan.runs
        if any(
            isinstance(value, dict)
            and set(value) == {"part"}
            and str(value["part"]) not in (inputs.get(name) or {}).get("parts", {})
            for name, value in run.key.items()
        )
    )


def step_order(plan: RunPlan, kind: PipelineKind) -> tuple[str, ...]:
    """The steps a `kind` pipeline reads, in order: its own alone. A grading
    reads nothing of the save's, which holds only the planner's builds and
    the checks' copies (#655), nor of the score run's, which holds the
    values' programs."""
    return tuple(dict.fromkeys(held.step for held in plan.pipeline(kind)))


def chain_of(
    plan: RunPlan,
    order: Sequence[str],
    held: Mapping[str, frozenset[str]],
    run: str,
    check: int | None = None,
) -> list[Item]:
    """The items a run goes through, in `order`: each workflow step done
    once, and each done for it; never a value's program's. A grading's run
    goes through no check's copy; check `check`'s run through the steps
    done at the save but those that build packages, and that check's
    copies."""
    return [
        (step, None if plan.steps[step].once else run)
        for step in order
        if plan.steps[step].value is None
        and _of_check(plan.steps[step], check)
        and (check is None or not builds_packages(step))
        and (plan.steps[step].once or run in held.get(step, ()))
    ]


def _of_check(step: RunStep, check: int | None) -> bool:
    """Whether a run of check `check`, or of the grading itself for none,
    goes through `step`."""
    return step.check is None or (check is not None and step.check.index == check)


def origin(plan: RunPlan, step: str) -> str:
    """The workflow step a step stands for: the one a check's copy copies,
    else itself."""
    found = plan.steps[step].check
    return found.of if found is not None else step


def holds(plan: RunPlan, kind: PipelineKind, step: str, run: str | None) -> bool:
    """Whether a `kind` pipeline does `step` for `run`, or the step once."""
    return any(
        held.step == step and (held.runs is None or run in held.runs)
        for held in plan.pipeline(kind)
    )


def without(steps: Sequence[PipelineStep], left_out: Iterable[str]) -> tuple[PipelineStep, ...]:
    """The pipeline with the steps named in `left_out` taken out, the rest in
    their order."""
    gone = set(left_out)
    return tuple(held for held in steps if held.step not in gone)


def output_type(step: RunStep, name: str) -> tuple[str, bool] | None:
    """The type of a step's output `name`, and whether it may be left out,
    or none when the step declares no such output."""
    if name in step.outputs:
        return step.outputs[name], False
    if f"{name}?" in step.outputs:
        return step.outputs[f"{name}?"], True
    return None


# Uploads


@dataclass(frozen=True, slots=True)
class Upload:
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class StepArtifact:
    """What a step's artifact holds: its `outputs.json`, read as JSON, and
    each of its files' hash and size by path, each read again from
    `archive` with `open`; or only that it was `skipped`."""

    outputs: object = None
    files: Mapping[str, Upload] = field(default_factory=dict)
    skipped: bool = False
    archive: zipfile.ZipFile | None = None

    def open(self, path: str) -> IO[bytes]:
        """One of its files, to read through."""
        assert self.archive is not None
        return self.archive.open(path)


def zip_cap(item_mb: int, items: int, ceiling: int | None) -> int:
    """The most bytes a step's artifact may be, zipped, never past
    `ceiling`, the deployment's."""
    found = (item_mb + OUTPUTS_MB) * MB * max(items, 1) + _entries(items) * ENTRY_HEADERS
    return found if ceiling is None else min(found, ceiling)


def read_artifact(
    file: IO[bytes], *, item_mb: int, items: int, ceiling: int | None
) -> StepArtifact:
    """A step's artifact, zipped, in `file`, which it reads from until its
    files are kept, unpacked never past `ceiling`. `Fault` for one that
    breaks a rule of the module's."""
    try:
        archive = zipfile.ZipFile(file)
    except zipfile.BadZipFile, ValueError, OSError:
        raise Fault("The step's artifact is not a zip.") from None
    entries = archive.infolist()
    if len(entries) > _entries(items):
        raise Fault(f"A step uploads at most {UPLOADS_MAX} files for each item.")
    written = (item_mb + OUTPUTS_MB) * MB * max(items, 1)
    if ceiling is not None:
        written = min(written, ceiling)
    if sum(entry.file_size for entry in entries) > written:
        raise Fault("The uploads are over what the step may write.")
    names: set[str] = set()
    small: dict[str, bytes] = {}
    read: dict[str, Upload] = {}
    for entry in entries:
        name = _entry_name(entry)
        if name.casefold() in names:
            raise Fault(f"The step's artifact holds {name} twice.")
        names.add(name.casefold())
        if entry.is_dir():
            continue
        if name in (SKIPPED_FILE, OUTPUTS_FILE):
            parts: list[bytes] = []
            _entry(archive, entry, name, OUTPUTS_MB * MB * max(items, 1), parts.append)
            small[name] = b"".join(parts)
            continue
        cap = item_mb * MB if name.startswith("out/") else OUTPUTS_MB * MB * max(items, 1)
        digest = hashlib.sha256()
        size = _entry(archive, entry, name, cap, digest.update)
        read[name] = Upload(digest.hexdigest(), size)
    skipped = small.pop(SKIPPED_FILE, None) is not None
    outputs = small.pop(OUTPUTS_FILE, None)
    for path in read:
        if len(
            path.encode("utf-8", "surrogatepass")
        ) > UPLOAD_PATH_MAX or not UPLOAD_PATH.fullmatch(path):
            raise Fault("A step uploads files under out/ only.")
    if sum(each.size for each in read.values()) > item_mb * MB * max(items, 1):
        raise Fault("The uploads are over what the step may write.")
    if skipped:
        if outputs is not None or read:
            raise Fault("A step left with no run uploads nothing else.")
        return StepArtifact(skipped=True)
    if outputs is None:
        raise Fault(f"The step's artifact holds no {OUTPUTS_FILE}.")
    try:
        document = exact_json.loads(outputs)
    except UnicodeDecodeError, ValueError, RecursionError:
        raise Fault(f"{OUTPUTS_FILE} is not JSON.") from None
    return StepArtifact(document, read, archive=archive)


def _entries(items: int) -> int:
    """The most entries a step's artifact holds: its uploads, and its
    `outputs.json` and `skipped`."""
    return UPLOADS_MAX * max(items, 1) + 2


def _entry_name(entry: zipfile.ZipInfo) -> str:
    name = entry.filename
    segments = name.removesuffix("/").split("/") if entry.is_dir() else name.split("/")
    if (
        name != entry.orig_filename
        or "\\" in name
        or any(segment in ("", ".", "..") for segment in segments)
    ):
        raise Fault(f"The step's artifact names {name!r}, which is not a safe path.")
    return name


def _entry(
    archive: zipfile.ZipFile,
    entry: zipfile.ZipInfo,
    name: str,
    cap: int,
    each: Callable[[bytes], object],
) -> int:
    """One entry's content, handed to `each` in chunks, read no further
    than `cap` and what it says; its size."""
    if stat.S_ISLNK(entry.external_attr >> 16):
        raise Fault(f"The step's artifact holds {name} as a link.")
    if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or entry.flag_bits & 1:
        raise Fault(f"The step's artifact holds {name} neither stored nor deflated.")
    if entry.file_size > cap:
        raise Fault(f"The upload {name} is over {cap} bytes.")
    size = 0
    try:
        with archive.open(entry) as opened:
            while size <= entry.file_size and (
                chunk := opened.read(min(CHUNK, entry.file_size + 1 - size))
            ):
                size += len(chunk)
                each(chunk)
    except zipfile.BadZipFile, zlib.error, EOFError, OSError:
        raise Fault(f"The step's artifact does not read at {name}.") from None
    if size != entry.file_size:
        raise Fault(f"The upload {name} is not the size it says.")
    return size


# outputs.json


@dataclass(frozen=True, slots=True)
class ItemOutputs:
    """What a step wrote for one item: its run, none for a step done once
    or one holding a single run's item, its outputs, and the uploads they
    name, by path."""

    run: str | None
    outputs: dict[str, Any]
    files: dict[str, Upload] = field(default_factory=dict)


class Fault(Exception):
    """What a step wrote is no outputs: why, in a sentence for staff."""


def read_outputs(
    document: object,
    step: RunStep,
    runs: Collection[str] | None,
    uploads: Mapping[str, Upload],
) -> list[ItemOutputs]:
    """Each item's outputs in `document`, the `outputs.json` of a step done
    once, for none, or for some of `runs`. `Fault` for one that is not the
    step's outputs, an `error` included."""
    if _holds_nul(document):
        raise Fault("outputs.json holds a NUL character.")
    broken = violation(document, "primitive", "outputs_file")
    if broken is not None:
        raise Fault(f"outputs.json does not keep the contract {broken}")
    assert isinstance(document, dict)
    if "error" in document:
        raise Fault(f"The step failed: {document['error']}")
    if runs is not None:
        given = document.get("batch")
        if given is None:
            raise Fault("outputs.json holds no batch for a step done per run.")
        answered = [entry["run"] for entry in given]
        if len(set(answered)) != len(answered) or not set(answered) <= set(runs):
            raise Fault("outputs.json answers a run the step does not do, or one twice.")
        pairs: list[tuple[str | None, Any]] = [(entry["run"], entry["outputs"]) for entry in given]
    else:
        if "outputs" not in document:
            raise Fault("outputs.json holds a batch for a step done once.")
        pairs = [(None, document["outputs"])]
    return [ItemOutputs(run, given, _files(step, given, uploads)) for run, given in pairs]


def _holds_nul(document: object) -> bool:
    """Whether a text anywhere in `document`, a name included, holds a NUL,
    which the database keeps in no text."""
    left = [document]
    while left:
        value = left.pop()
        if isinstance(value, str):
            if "\x00" in value:
                return True
        elif isinstance(value, dict):
            left.extend(value)
            left.extend(value.values())
        elif isinstance(value, list):
            left.extend(value)
    return False


def _files(
    step: RunStep, outputs: Mapping[str, Any], uploads: Mapping[str, Upload]
) -> dict[str, Upload]:
    if OUTCOME not in outputs:
        raise Fault("An item's outputs give no outcome.")
    files: dict[str, Upload] = {}
    for name, value in outputs.items():
        declared = output_type(step, name)
        if declared is None:
            raise Fault(f"The step declares no output {name}.")
        kind = declared[0]
        if not _of_type(kind, value):
            raise Fault(f"The output {name} is not a {kind}.")
        if kind == OUTCOME and value not in (step.words or {}).get(name, ()):
            raise Fault(f"The output {name} is {value}, a word it does not list.")
        if kind == "file":
            if value["file"] not in uploads:
                raise Fault(f"The output {name} names a file the step did not upload.")
            named = {value["file"]: uploads[value["file"]]}
        elif kind == "folder":
            under = value["folder"].rstrip("/") + "/"
            named = {path: found for path, found in uploads.items() if path.startswith(under)}
        else:
            continue
        for path in named:
            if not all(NAME.fullmatch(segment) for segment in path.split("/")):
                raise Fault(f"The output {name} names {path!r}, which a job cannot place.")
        files.update(named)
    if finished(outputs):
        missing = [
            name.rstrip("?")
            for name in step.outputs
            if not name.endswith("?") and name not in outputs
        ]
        if missing:
            raise Fault(f"A finished item's outputs leave out {missing[0]}.")
    return files


def finished(outputs: Mapping[str, Any]) -> bool:
    """Whether an item finished cleanly: its outcome `finished`, and no
    `values_error` nor `<program>.values_error`. A run goes on to later steps
    only past such an item."""
    return outputs[OUTCOME] == FINISHED and not any(
        name.split(".")[-1] == VALUES_ERROR for name in outputs
    )


def _of_type(kind: str, value: object) -> bool:
    match kind:
        case "text" | "outcome":
            return isinstance(value, str)
        case "number":
            return isinstance(value, int | Decimal) and not isinstance(value, bool)
        case "boolean":
            return isinstance(value, bool)
        case "file" | "folder":
            return (
                isinstance(value, dict)
                and set(value) == {kind}
                and isinstance(value[kind], str)
                and value[kind].startswith("out/")
            )
    return False


# Result version 6


@dataclass(frozen=True, slots=True)
class Found:
    """One item's stored outputs: the row that holds them, and what they
    are."""

    id: str
    outputs: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Faulted:
    """A step that faulted for an item, and why."""

    reason: str


Item = tuple[str, str | None]
"""A workflow step and the run it is done for, none for a step done once."""


def result_of(
    plan: RunPlan,
    kind: PipelineKind,
    skipped: frozenset[str],
    found: Mapping[Item, Found | Faulted],
) -> dict[str, Any]:
    """Result version 6 of a `kind` pipeline from what each item it reads
    gave, `found`, an item missing from it having given nothing; for a
    save's pipeline, with what each check's runs got (`checks`), each
    check's `passed` and `failing` left for its expectations to fill
    (`run_results.check_failing`); or, when a step that builds packages
    did not finish, each such step's log (`packages`) and no check, as a
    check's programs cannot run without them."""
    graded = _graded(plan, kind, skipped, found, None)
    result: dict[str, Any] = {
        "schema_version": RESULT_VERSION,
        "runs": graded["runs"],
        "once": graded["once"],
        "error": graded["error"],
        "run_log": None,
    }
    packages = [
        str(got.outputs["log"])
        for step in step_order(plan, kind)
        if builds_packages(step)
        and isinstance(got := found.get((step, None)), Found)
        and not finished(got.outputs)
    ]
    checks = plan.checks() if kind == "save" else ()
    if packages:
        result["packages"] = packages
    elif checks:
        result["checks"] = [
            {
                **{
                    key: value
                    for key, value in _graded(plan, kind, frozenset(), found, index).items()
                    if key in ("runs", "once", "error")
                },
                "passed": False,
                "failing": [],
            }
            for index in checks
        ]
    return result


def _graded(
    plan: RunPlan,
    kind: PipelineKind,
    skipped: frozenset[str],
    found: Mapping[Item, Found | Faulted],
    check: int | None,
) -> dict[str, Any]:
    """The runs, the steps done once, the values' numbers and the first
    error of the grading a `kind` pipeline did, or of check `check`'s within
    a save's, its steps named as the workflow names them."""
    order = step_order(plan, kind)
    runs: list[dict[str, Any]] = []
    error: str | None = None
    held = plan.held_runs()
    shown = {*plan.reports, *(name for run in plan.runs for name in run.key)}
    for run in plan.runs:
        chain = chain_of(plan, order, held, run.id, check)
        entry: dict[str, Any] = {"id": run.id, "key": run.key}
        if run.id in skipped:
            runs.append({**entry, "state": SKIPPED, "reports": {}, "outcomes": {}, "texts": {}})
            continue
        reached: list[Item] = []
        for item in chain:
            got = found.get(item)
            if not isinstance(got, Found):
                entry["state"] = SYSTEM_ERROR
                if error is None:
                    error = got.reason if isinstance(got, Faulted) else _nothing(item)
                break
            reached.append(item)
            if not finished(got.outputs):
                break
        reports, words, texts = _reports(
            plan, found, [item for item in reached if item[1] is not None]
        )
        for item in reached:
            got = found.get(item)
            if isinstance(got, Found):
                _keep_values_error(texts, got, shown)
        runs.append({**entry, "reports": reports, "outcomes": words, "texts": texts})
    once_items = [
        (step, None)
        for step in order
        if plan.steps[step].once
        and holds(plan, kind, step, None)
        and _counted(plan, (step, None), check)
    ]
    batched = [
        first
        for step in order
        if (plan.steps[step].once_outputs or plan.steps[step].once_outcomes)
        and _counted(plan, (step, None), check)
        and (first := _first(plan, kind, step, found)) is not None
    ]
    once_reports, once_words, once_texts = _reports(plan, found, [*once_items, *batched], once=True)
    steps = {
        origin(plan, step): got.outputs[OUTCOME]
        for step, _ in once_items
        if isinstance(got := found.get((step, None)), Found)
    }
    for first in batched:
        got = found[first]
        assert isinstance(got, Found)
        given = got.outputs[OUTCOME]
        once_outcomes = plan.steps[first[0]].once_outcomes or ()
        steps[origin(plan, first[0])] = given if given in once_outcomes else FINISHED
    values: dict[str, Any] = {}
    missing: dict[str, str] = {}
    for step, _ in once_items:
        value = plan.steps[step].value
        if value is None or value.report is None:
            continue
        got = found.get((step, None))
        if isinstance(got, Found) and finished(got.outputs) and value.report in got.outputs:
            values[value.name] = got.outputs[value.report]
        elif isinstance(got, Found):
            missing[value.name] = _no_number(value.name, value.report, got.outputs)
        elif error is None:
            error = got.reason if isinstance(got, Faulted) else _nothing((step, None))
    return {
        "runs": runs,
        "once": {
            "reports": once_reports,
            "outcomes": once_words,
            "texts": once_texts,
            "steps": steps,
        },
        "values": values,
        "missing": missing,
        "error": error,
    }


def _first(
    plan: RunPlan, kind: PipelineKind, step: str, found: Mapping[Item, Found | Faulted]
) -> Item | None:
    """The first item of a step done per run that a `kind` pipeline holds
    and that gave its outputs, in the order its batch holds them; none when
    none did."""
    for held in plan.pipeline(kind):
        if held.step != step:
            continue
        for run in held.runs or ():
            if isinstance(found.get((step, run)), Found):
                return step, run
    return None


def _counted(plan: RunPlan, item: Item, check: int | None) -> bool:
    """Whether the result of the grading, or of check `check`, keeps what
    `item` gave of its own: a check's of its copies alone, the grading's of
    no copy."""
    found = plan.steps[item[0]].check
    return found is None if check is None else found is not None and found.index == check


def score_of(plan: RunPlan, found: Mapping[Item, Found | Faulted]) -> dict[str, Any]:
    """What a score run gave from what each value's program gave, `found`:
    each value's number, why each value its program gave no number has
    none (`missing`), and the first program's step's fault, none when
    every one ran."""
    graded = _graded(plan, "score", frozenset(), found, None)
    return {key: graded[key] for key in ("values", "missing", "error")}


def with_score(
    entry: Mapping[str, Any], score: Mapping[str, Any], error: str | None
) -> dict[str, Any]:
    """A check's entry in a save's result with its score run's numbers, why
    each value it gave no number has none (`missing`), which the check's
    sentences read and the save's result then drops, and `error`."""
    return {
        **entry,
        "values": dict(score["values"]),
        "missing": dict(score["missing"]),
        "error": error,
    }


def unreported(result: Mapping[str, Any] | None, values: Iterable[str]) -> frozenset[str]:
    """Those of `values` that a score row's result, none while no score row
    ended, neither gives a number nor says why it has none: still to come,
    or failed and waiting for staff."""
    given = {**((result or {}).get("values") or {}), **((result or {}).get("missing") or {})}
    return frozenset(name for name in values if name not in given)


def all_passed(result: Mapping[str, Any] | None) -> bool:
    """Whether result version 6 has no run a step faulted for, every step
    done once it ran, a value's program's compile among them, `finished`,
    and each check got what it expects: what a save's checking needs for
    its publication to take over."""
    if result is None:
        return False
    steps = (result.get("once") or {}).get("steps") or {}
    return (
        all(run.get("state") != SYSTEM_ERROR for run in result.get("runs", ()))
        and all(outcome == FINISHED for outcome in steps.values())
        and all(check.get("passed") is True for check in result.get("checks", ()))
    )


def _no_number(name: str, report: str, outputs: Mapping[str, Any]) -> str:
    """Why a value's program that ran gave the value no number."""
    if VALUES_ERROR in outputs:
        return f"The program of {name} gave no values: {outputs[VALUES_ERROR]}"
    if outputs[OUTCOME] != FINISHED:
        return f"The program of {name} ended {outputs.get('ended', outputs[OUTCOME])}."
    return f"The program of {name} wrote no {report}."


def _nothing(item: Item) -> str:
    step, run = item
    return f"The step {step} gave nothing" + (f" for the run {run}." if run else ".")


def _text(found: Found, name: str) -> dict[str, str]:
    return {"output": found.id, "name": name}


def _keep_values_error(texts: dict[str, Any], found: Found, shown: Collection[str]) -> None:
    """A program's `values_error` stays on the run even when the workflow
    does not name it, so staff can read why it gave no value. It is never
    kept under a name a run entry may show an entrant (`shown`), so they do
    not reach it. One the workflow already names is left as that name."""
    named = {ref["name"] for ref in texts.values()}
    for name in found.outputs:
        if name.split(".")[-1] != VALUES_ERROR:
            continue
        # A text's name in the result is one word. A program output's dot
        # becomes an underscore, and the ref still names the output.
        key = name.replace(".", "_")
        if name in named or key in shown:
            continue
        texts[key] = _text(found, name)


def _reports(
    plan: RunPlan,
    found: Mapping[Item, Found | Faulted],
    items: Sequence[Item],
    *,
    once: bool = False,
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
    """The report entries the steps of `items` wrote: numbers and outcome
    words as they are, texts named. An output a step done per run gives the
    same for every item is read from an item of it only for the reports
    given `once`, and every other output only for the rest."""
    reports: dict[str, Any] = {}
    words: dict[str, str] = {}
    texts: dict[str, Any] = {}
    for name, entry in sorted(plan.reports.items()):
        for step, run in items:
            got = found.get((step, run))
            if (
                origin(plan, step) != entry.step
                or not isinstance(got, Found)
                or entry.output not in got.outputs
                or (run is not None and plan.steps[step].gives_once(entry.output) != once)
            ):
                continue
            declared = output_type(plan.steps[step], entry.output)
            if declared is not None and declared[0] == "number":
                reports[name] = got.outputs[entry.output]
            elif declared is not None and declared[0] == OUTCOME:
                words[name] = got.outputs[entry.output]
            elif declared is not None and declared[0] == "text":
                texts[name] = _text(got, entry.output)
    return reports, words, texts

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from forge.domain import exact_json
from forge.domain.run_plan.models import EntrantEntry, RunPlan, RunStep
from forge.domain.run_plan.records import PIPELINES, RELEASE_MOVED

Given = str | Mapping[str, str]
"""A digest of what a step is given: one for a step done once, one per run
for a step done per run."""


@dataclass(frozen=True, slots=True)
class Compared:
    """What a later save compares of a plan, which a publication's
    `task.yaml` keeps in place of each step's inputs: a digest of each
    step's inputs, the task files a grading depends on, and those only the
    values' programs read."""

    given: Mapping[str, Given]
    task_paths: tuple[str, ...]
    program_files: frozenset[str]


def compared_of(plan: RunPlan) -> Compared:
    return Compared(
        {name: _given(step) for name, step in plan.steps.items()},
        plan.task_paths(),
        frozenset(_program_files(plan)),
    )


def compared_record(compared: Compared) -> dict[str, Any]:
    return {
        "given": {name: _plain(given) for name, given in compared.given.items()},
        "task_paths": list(compared.task_paths),
        "program_files": sorted(compared.program_files),
    }


def compared_from(record: Mapping[str, Any]) -> Compared:
    return Compared(
        dict(record["given"]), tuple(record["task_paths"]), frozenset(record["program_files"])
    )


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What a publication's grading depends on: its plan and what a save
    compares of it, none when it does not plan again, and a digest of each
    data file the plan names, by its path.
    """

    plan: RunPlan | None
    data: Mapping[str, str]
    compared: Compared | None


# What a save changes


def run_plan_changes(before: Snapshot | None, after: Snapshot) -> tuple[str, ...]:
    """What changed in a task's plan between the previous publication and
    this one, in words a person reads, for the save's summary only: the
    workflow's version and files, each step added, removed or given other
    inputs, a release moving a primitive's image in place, runs added or
    removed, a task file a step is given, and what is shown during the
    contest, before a release or while one stands, moving which runs are
    early, graded first. Empty for a first publication.
    What a regrade reruns is not decided from this list.
    """
    return _changes(before, after, programs=True)


def scores_only(before: Snapshot | None, after: Snapshot, changed: Sequence[str]) -> bool:
    """Whether `changed`, what the save changes, is all in the values'
    programs: their steps and the files only they read. Such a save scores
    the task's submissions again instead of grading them again."""
    return bool(changed) and set(changed).isdisjoint(_changes(before, after, programs=False))


def _changes(before: Snapshot | None, after: Snapshot, *, programs: bool) -> tuple[str, ...]:
    """`run_plan_changes`, leaving the values' programs out unless `programs`."""
    if before is None:
        return ()
    new, old = after.plan, before.plan
    assert new is not None and after.compared is not None
    if old is None or before.compared is None:
        return ("The way the task grades changed.",)
    changes: list[str] = []
    if old.workflow.ref != new.workflow.ref:
        changes.append(f"The workflow changed from {old.workflow.ref} to {new.workflow.ref}.")
    elif old.workflow.commit != new.workflow.commit:
        changes.append(f"The workflow {new.workflow.ref} moved to another commit.")
    changes += _compared(old.workflow.files, new.workflow.files, "The workflow's file {}")
    old_inner = {pin.ref: pin for pin in old.inner_workflows}
    new_inner = {pin.ref: pin for pin in new.inner_workflows}
    for ref in sorted(set(old_inner) | set(new_inner)):
        if ref not in old_inner:
            changes.append(f"The workflow {ref} is now used.")
        elif ref not in new_inner:
            changes.append(f"The workflow {ref} is no longer used.")
        elif old_inner[ref].commit != new_inner[ref].commit:
            changes.append(f"The workflow {ref} moved to another commit.")
        else:
            changes += _compared(
                old_inner[ref].files, new_inner[ref].files, f"The workflow {ref}'s file {{}}"
            )
    # A check's copy grades no submission, so it changes nothing here.
    graded_old = [name for name, step in old.steps.items() if _compared_step(step, programs)]
    graded_new = [name for name, step in new.steps.items() if _compared_step(step, programs)]
    for step_id in [*graded_new, *(each for each in graded_old if each not in graded_new)]:
        was, now = old.steps.get(step_id), new.steps.get(step_id)
        if was is None:
            changes.append(f"The step {step_id} was added.")
        elif now is None:
            changes.append(f"The step {step_id} was removed.")
        elif was.primitive != now.primitive:
            changes.append(f"The step {step_id} now uses {now.primitive}.")
        elif was.image != now.image:
            changes.append(f"A release updated {now.primitive.partition('/')[2]} in place.")
        elif not _same(before.compared.given.get(step_id), after.compared.given.get(step_id)):
            changes.append(f"The inputs of the step {step_id} changed.")
    runs_before = {run.id: run for run in old.runs}
    runs_after = {run.id: run for run in new.runs}
    added = [run for run in runs_after if run not in runs_before]
    removed = [run for run in runs_before if run not in runs_after]
    if added:
        changes.append(f"{_counted(added)} added.")
    if removed:
        changes.append(f"{_counted(removed)} removed.")
    changes += _sizes(old, new)
    only = set() if programs else before.compared.program_files | after.compared.program_files
    changes += _compared(
        {path: each for path, each in before.data.items() if path not in only},
        {path: each for path, each in after.data.items() if path not in only},
        "The file {}",
    )
    moved = any(
        runs_before[run].early != runs_after[run].early for run in runs_before if run in runs_after
    )
    if moved:
        changes.append("What is shown during the contest moved, so other runs are graded first.")
    released_before = {run.id: run.early for run in old.for_split(True).runs}
    released_after = {run.id: run.early for run in new.for_split(True).runs}
    if not moved and any(
        released_before[run] != released_after[run]
        for run in released_before
        if run in released_after
    ):
        changes.append(RELEASE_MOVED)
    return tuple(dict.fromkeys(changes))


def pin_moved(before: Snapshot | None, after: Snapshot) -> bool:
    """Whether a save moves the workflow's pin (SIMPLER-CORE.md 11.8): the
    task names another version or another workflow than the previous
    publication's plan, or the same at another commit. A first
    publication, or one that does not plan again, moves none."""
    if before is None or before.plan is None:
        return False
    old, new = before.plan, after.plan
    assert new is not None
    if (old.workflow.ref, old.workflow.commit) != (new.workflow.ref, new.workflow.commit):
        return True
    old_pins = {pin.ref: pin.commit for pin in old.inner_workflows}
    new_pins = {pin.ref: pin.commit for pin in new.inner_workflows}
    return old_pins != new_pins


def steps_run_again(before: Snapshot | None, after: Snapshot) -> tuple[str, ...]:
    """The steps a submission graded under the previous publication runs
    again under this one, in the order its pipeline runs them, for the
    save's effect: every step of the grading's pipeline and its score run's,
    since no grading reuses another's (#625). A step done at the save runs
    once, at the save, and is left out. None for a first publication.
    """
    if before is None:
        return ()
    assert after.plan is not None
    held = (*after.plan.pipeline("grading"), *after.plan.pipeline("score"))
    return tuple(dict.fromkeys(each.step for each in held))


def _compared_step(step: RunStep, programs: bool) -> bool:
    return step.check is None and (programs or step.value is None)


def _program_files(plan: RunPlan) -> set[str]:
    """The task files only the values' programs read."""
    read: dict[bool, set[str]] = {True: set(), False: set()}
    for kind in PIPELINES:
        for held in plan.pipeline(kind):
            read[plan.steps[held.step].value is not None] |= plan.files_read(held).task
    return read[True] - read[False]


def _digest(inputs: Mapping[str, Any]) -> str:
    return hashlib.sha256(exact_json.dumps(inputs).encode()).hexdigest()[:16]


def _given(step: RunStep) -> Given:
    if step.items is None:
        return _digest(step.inputs or {})
    return {run: _digest(item.inputs) for run, item in step.items.items()}


def _plain(given: Given) -> str | dict[str, str]:
    return given if isinstance(given, str) else dict(given)


def _same(was: Given | None, now: Given | None) -> bool:
    """Whether a step is given the same, each run's compared only among the
    runs both hold: a run added or removed is no change of the step's
    inputs."""
    if isinstance(was, Mapping) and isinstance(now, Mapping):
        return all(was[run] == now[run] for run in was.keys() & now.keys())
    return was == now


def _compared(before: Mapping[str, object], after: Mapping[str, object], named: str) -> list[str]:
    found: list[str] = []
    for key in sorted(before.keys() | after.keys()):
        if key not in before:
            found.append(f"{named.format(key)} was added.")
        elif key not in after:
            found.append(f"{named.format(key)} was removed.")
        elif before[key] != after[key]:
            found.append(f"{named.format(key)} changed.")
    return found


def _sizes(before: RunPlan, after: RunPlan) -> list[str]:
    """A part's largest size that moved. A title is not a change, so a
    titles-only save says nothing here.
    """
    found: list[str] = []
    for name in sorted(set(before.entrant) | set(after.entrant)):
        was, now = before.entrant.get(name), after.entrant.get(name)
        if was is None or now is None:
            continue
        count = max(_count(was), _count(now))
        old_sizes = _part_sizes(was, count)
        new_sizes = _part_sizes(now, count)
        if old_sizes == new_sizes:
            continue
        if was.parts is None and now.parts is None:
            found.append(f"The largest size of {name} changed.")
            continue
        for index, (old_size, new_size) in enumerate(zip(old_sizes, new_sizes, strict=True)):
            if old_size != new_size:
                found.append(f"The largest size of part {index + 1} of {name} changed.")
    return found


def _count(entry: EntrantEntry) -> int:
    if entry.part_details:
        return len(entry.part_details)
    return 1 if entry.max_size is not None else 0


def _part_sizes(entry: EntrantEntry, count: int) -> tuple[int | None, ...]:
    """Each part's size, `count` long. An entry with no part details gives
    its one size to every part, which is what a reader that knows nothing
    of parts uses. A shorter list of parts is filled out so a save that
    adds a part can say which one moved.
    """
    if entry.part_details:
        sizes: list[int | None] = [part.max_size for part in entry.part_details]
    elif entry.max_size is not None:
        sizes = [entry.max_size] * count
    else:
        sizes = []
    sizes.extend([None] * (count - len(sizes)))
    return tuple(sizes)


def _counted(runs: Sequence[str]) -> str:
    if len(runs) == 1:
        return f"The run {runs[0]} was"
    return f"The runs {', '.join(runs)} were"

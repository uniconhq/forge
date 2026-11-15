"""A task planned from its request over its files (SIMPLER-CORE.md 8 to
11): its workflow read and expanded, the task checked against it, its runs
planned, and the facts forge's files are built with. A save adds its own
refusals (`Refusals`). A publication is planned the same way from its
files when it is read (`published_at`), and kept for this process.
"""

import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from forge.domain.blocks.catalogue import EXEC
from forge.domain.blocks.evaluate import blocks_in
from forge.domain.ci_files.facts import size_problems, task_facts
from forge.domain.ci_files.main_file import WorkflowUse, workflow_repo
from forge.domain.ci_files.task_file import TaskFacts
from forge.domain.content import FileSet, WrittenEdit, blob_id, named_by
from forge.domain.definitions import TaskDefinition, task_of
from forge.domain.environment import PLATFORMS, Environment, EnvironmentLock
from forge.domain.errors import Forbidden, NotFound
from forge.domain.grading import run_machine
from forge.domain.identity import PLATFORM, Identity
from forge.domain.ids import TaskId, VersionId, WorkflowId
from forge.domain.primitives import PrimitiveDeclaration
from forge.domain.run_plan import (
    PROGRAM_USES,
    Compared,
    FileFact,
    RunPlan,
    compared_of,
    files_named,
    plan_runs,
)
from forge.domain.run_plan.environment_plan import languages_of, with_environment
from forge.domain.run_plan.models import PinnedWorkflow
from forge.domain.run_task import RunsFile, RunTask, check_run_task, manifest_files
from forge.domain.run_workflow import WorkflowFiles, check_run_workflow
from forge.domain.uploads import may_be_pointer, upload_info
from forge.domain.workflow_definition import (
    RunWorkflow,
    WorkflowRef,
    parse_workflow_ref,
    run_workflow_of,
)
from forge.domain.yaml_models import InvalidDefinition, Path, Problem, path_text
from forge.runtime.context import Context
from forge.services import names, primitives, task_files
from forge.services.workflow_boxes import (
    Expanded,
    expand,
    files_at,
    primitive_use,
    version_at,
)


@dataclass(frozen=True, slots=True)
class Checked:
    """What checking a state found: the task's settings, its runs
    (`run_task`), its plan (`run_plan`) and the facts its files are built
    with when it is valid, and every problem when it is not, with which
    workflow each workflow name it uses is, by the forge's own id for it.
    `hiding` warns about earlier exposure.
    """

    definition: TaskDefinition | None
    errors: tuple[Problem, ...]
    workflows: Mapping[str, str] = field(default_factory=dict)
    run_task: RunTask | None = None
    run_plan: RunPlan | None = None
    hiding: tuple[str, ...] = ()
    facts: TaskFacts | None = None


@dataclass(frozen=True, slots=True)
class Published:
    """A publication as forge reads it, planned from its files: its plan,
    what a later save compares of it, and what its check found of its runs."""

    plan: RunPlan
    compared: Compared
    runs: RunsFile


class Refusals(Protocol):
    """What a save refuses beside the plan: workflow names that moved,
    versions withdrawn, the latest publication's runs kept (a problem when
    they cannot be worked out), whether anyone submitted, what the task's
    contest asks of it, and what it hides again."""

    async def moved(self, definition: TaskDefinition, pins: Mapping[str, str]) -> list[Problem]: ...

    async def withdrawn(self, pinned: Mapping[str, str]) -> list[Problem]: ...

    async def previous(self) -> RunsFile | Problem | None: ...

    async def submitted(self) -> bool: ...

    async def asks(self, definition: TaskDefinition) -> list[Problem]: ...

    async def hiding(self, definition: TaskDefinition, run_task: RunTask) -> list[str]: ...


async def plan(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    request: Mapping[str, Any],
    *,
    refusals: Refusals | None = None,
    lock: EnvironmentLock | None = None,
) -> Checked:
    """Plan the task `request` over the files at `head` with `written` over
    them, reading what it needs as `as_`, in the order of TASK-FORMAT.md
    section 2. Every problem carries its path in the request, or
    the folder or file it is about. `lock` is one just prepared, over the one
    `task.yaml` holds at `head`.
    """
    try:
        definition = task_of(request)
    except InvalidDefinition as invalid:
        return Checked(None, tuple(invalid.errors))
    opened = await _workflow(ctx, as_, definition.workflow)
    found, pins, problems = opened.found, opened.pins, opened.problems
    if refusals is not None:
        problems.extend(await refusals.moved(definition, pins))
    if found is None or problems:
        return Checked(definition, tuple(problems), pins)
    if lock is None:
        held = (await task_files.read_at(ctx, task, head.version)).lock
        lock = EnvironmentLock.model_validate(held) if held is not None else None
    return await _check_runs(
        ctx, as_, task, request, definition, found, pins, head, written, refusals, lock
    )


def _unopened(ref: WorkflowRef) -> Problem:
    return Problem(
        path=("workflow",),
        message=f"Unicon cannot open the workflow {ref}: there is no such version. Check its "
        "name and version.",
    )


async def _content(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    path: str,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
) -> bytes | None:
    """A file's content in the state: the save's when it writes the file,
    otherwise the head's, or none when neither has it or the save removes
    it.
    """
    if path in written:
        return written[path].content
    if path not in head.tokens:
        return None
    return (await ctx.forge.content.read_file(as_, task, path, at=head.version)).content


@dataclass(frozen=True, slots=True)
class _Found:
    """A workflow as read, its request, the forge's id for it, the commit
    its version stood at when it was read, which every later read of its
    files in the same check is pinned to, and each primitive step's image
    its `main.yml` pins.
    """

    definition: RunWorkflow
    request: dict[str, Any]
    workflow: WorkflowId
    at: VersionId
    images: dict[str, str]


@dataclass(frozen=True, slots=True)
class _Opened:
    """The workflow a task names, none when it cannot be read or is in an
    old form, with the problem saying so, and which workflow its name is,
    by the forge's own id for it.
    """

    found: _Found | None
    pins: dict[str, str]
    problems: list[Problem]


async def _workflow(ctx: Context, as_: Identity, ref: WorkflowRef) -> _Opened:
    """The workflow `ref` names, its version resolved once to a commit and
    its request read there as `as_`.
    """
    workflow = await names.workflow_id(ctx, ref)
    try:
        at = await ctx.forge.workflows.workflow_version(as_, workflow, ref.version)
        pins = {f"{ref.owner}/{ref.name}": await ctx.forge.workflows.workflow_key(workflow)}
    except NotFound, Forbidden:
        return _Opened(None, {}, [_unopened(ref)])
    request, images = await version_at(ctx, as_, workflow, at)
    definition = run_workflow_of(request)
    return _Opened(_Found(definition, request, workflow, at, images), pins, [])


async def _primitives(
    ctx: Context, as_: Identity, definition: TaskDefinition, *, reading: bool
) -> tuple[dict[str, PrimitiveDeclaration], tuple[Problem, ...]]:
    """The declarations a value's `exec` program is compiled and run with
    (`PROGRAM_USES`) when a value has one, read at their versions as `as_`,
    and a problem at `scoring` for each that cannot be read, is not a
    primitive, or does not validate.
    """
    found: dict[str, PrimitiveDeclaration] = {}
    problems: list[Problem] = []
    if any(blocks_in(tree, EXEC) for tree in definition.scoring.values.values()):
        for use in PROGRAM_USES:
            declaration, problem = await primitives.declaration(
                ctx, as_, parse_workflow_ref(use), reading=reading
            )
            if problem is not None:
                problems.append(
                    Problem(
                        path=("scoring",),
                        message=f"A value's exec program cannot run: {problem}",
                    )
                )
            elif declaration is not None:
                found[use] = declaration
    return found, tuple(problems)


async def _task_facts(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    present: set[str],
    named: Iterable[str],
) -> dict[str, FileFact]:
    """The size and git blob id of each task file `named` names, a
    folder's files each by itself, an upload's size its own: a file the
    save writes from what it writes, and the head's from its listing, so
    the plan pins every file a step is given by its content. Of the head's,
    only a file the size of a pointer, or of no size listed, is read.
    """
    paths = sorted({path for entry in named for path in named_by(present, entry)})
    facts: dict[str, FileFact] = {}
    listed: list[str] = []
    for path in paths:
        if path not in written:
            listed.append(path)
        elif (content := written[path].content) is not None:
            facts[path] = _fact_of(content)
    unsized = [
        path for path in listed if path not in head.sizes or may_be_pointer(head.sizes.get(path))
    ]
    blobs = (
        await ctx.forge.content.read_blobs(as_, task, {head.tokens[path] for path in unsized})
        if unsized
        else {}
    )
    for path in listed:
        token = head.tokens[path]
        if token in blobs:
            facts[path] = _fact_of(blobs[token])
        else:
            facts[path] = FileFact(size=head.sizes[path], blob=token)
    return facts


async def _workflow_facts(
    ctx: Context,
    as_: Identity,
    workflow: WorkflowId,
    at: VersionId,
    files: WorkflowFiles,
    named: Iterable[str],
) -> dict[str, FileFact]:
    """The size and git blob id of each workflow file `named` names at the
    commit the workflow was read at, as `_task_facts` gives a task file's:
    from the manifests the check holds or the listing, and only a file the
    size of a pointer, or of no size listed, read.
    """
    facts: dict[str, FileFact] = {}
    for path in sorted({path for entry in named for path in named_by(files.paths, entry)}):
        content = files.manifests.get(path)
        size = files.sizes.get(path)
        if content is None and size is not None and not may_be_pointer(size):
            facts[path] = FileFact(size=size, blob=files.tokens[path])
            continue
        if content is None:
            found = await ctx.forge.workflows.read_workflow_at(as_, workflow, at, path)
            content = found.content
        facts[path] = _fact_of(content)
    return facts


def _fact_of(content: bytes) -> FileFact:
    """A file's size, an upload's own from its pointer, and git blob id."""
    info = upload_info(content)
    return FileFact(size=info.size if info is not None else len(content), blob=blob_id(content))


def _workflow_problem(ref: WorkflowRef, problem: Problem) -> Problem:
    where = f" ({path_text(problem['path'])})" if problem["path"] else ""
    return Problem(
        path=("workflow",),
        message=f"The workflow {ref} has a problem{where}: {problem['message']} "
        "Choose another version of it, or ask its owner to fix it.",
    )


_INNER_BAD = re.compile(r"^`([^`]+)`: (.*)$", re.DOTALL)


def _repo(workflow: WorkflowId, at: VersionId) -> WorkflowUse:
    return WorkflowUse(workflow_repo(workflow), str(at))


def _cannot_run(
    definition: TaskDefinition, workflow: RunWorkflow, expanded: Expanded
) -> list[Problem]:
    """A `use:` expand could not read, in the words a task's check has
    always given: the workflow, the step, and what was wrong. A box that
    did open is not one of these, and neither is a primitive that did. The
    same `use:` is named once, on the first step that writes it.
    """
    opened = {pin.use for pin in expanded.pins}
    tried: set[str] = set()
    problems: list[Problem] = []
    for index, step in enumerate(workflow.steps):
        use = str(step.use)
        if use in tried:
            continue
        tried.add(use)
        if use in expanded.primitives or use in opened:
            continue
        at: Path = ("steps", index, "use")
        said = next((problem for problem in expanded.problems if problem["path"] == at), None)
        if said is None:
            continue
        problems.append(
            Problem(
                path=("workflow",),
                message=(
                    f"In the workflow {definition.workflow}, the step {step.id} cannot run: "
                    f"{said['message']}"
                ),
            )
        )
    # A primitive inside a box is named on the flat path, which is how expand
    # writes that problem. The outer step itself did open.
    said_inner: set[str] = set()
    for problem in expanded.problems:
        match = _INNER_BAD.match(problem["message"])
        if match is None or match.group(1) in said_inner:
            continue
        said_inner.add(match.group(1))
        problems.append(
            Problem(
                path=("workflow",),
                message=(
                    f"In the workflow {definition.workflow}, the step {match.group(1)} "
                    f"cannot run: {match.group(2)}"
                ),
            )
        )
    return problems


async def _check_runs(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    request: Mapping[str, Any],
    definition: TaskDefinition,
    read: _Found,
    pins: dict[str, str],
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    refusals: Refusals | None,
    lock: EnvironmentLock | None,
) -> Checked:
    """The task's check (SIMPLER-CORE.md 8 and 9): its workflow checked
    again at the commit it was `read` at, as making the
    version did, then the task against it (`check_run_task`), each manifest
    the task gives read from the saved state, with a save's `refusals`
    between; then its plan (`plan_runs`, SIMPLER-CORE.md 11),
    pinned to that commit, with the size and hash of every file a step is
    given, and the facts its files are built with.
    """
    workflow = read.definition
    reading = refusals is None
    machine = run_machine(ctx.settings.slot_sizes)
    if reading:
        # A publication still reads once the slots shrink; its grading's start refuses it.
        machine = replace(machine, memory_mb=sys.maxsize)
    expanded = await expand(
        ctx, as_, workflow, own=read.workflow, own_images=read.images, reading=reading
    )
    if expanded.flat is None:
        return Checked(
            definition,
            tuple(_workflow_problem(definition.workflow, problem) for problem in expanded.problems),
            pins,
        )
    unrun = _cannot_run(definition, workflow, expanded) or [
        Problem(
            path=("workflow",),
            message=(
                f"In the workflow {definition.workflow}, the step {step} runs an image the "
                "platform has withdrawn. Use a version of the workflow saved after the fix."
            ),
        )
        for step, image in expanded.images.items()
        if not reading and ctx.settings.withdraws(image)
    ]
    if unrun:
        return Checked(definition, tuple(unrun), pins)
    flat = expanded.flat
    for pin in expanded.pins:
        pins[pin.use.rsplit("@", 1)[0]] = pin.key
    if refusals is not None:
        withdrawn = await refusals.withdrawn(
            {
                str(definition.workflow): pins[str(definition.workflow).rsplit("@", 1)[0]],
                **{pin.use: pin.key for pin in expanded.pins},
            },
        )
        if withdrawn:
            return Checked(definition, tuple(withdrawn), pins)
        moved = await refusals.moved(definition, pins)
        if moved:
            return Checked(definition, tuple(moved), pins)
    programs, unresolved = await _primitives(ctx, as_, definition, reading=reading)
    if unresolved:
        return Checked(definition, unresolved, pins)
    primitives = {**expanded.primitives, **programs}
    ref = definition.workflow
    try:
        files = await files_at(ctx, as_, read.workflow, read.at, workflow)
    except NotFound, Forbidden:
        return Checked(definition, (_unopened(ref),), pins)
    resolved = check_run_workflow(
        flat.workflow,
        primitives,
        files,
        inner_files=expanded.inner_files,
        boxes=flat.boxes,
        flat=bool(flat.boxes),
    )
    workflow = flat.workflow
    problems = [_workflow_problem(ref, problem) for problem in resolved.problems]
    if problems:
        return Checked(definition, tuple(problems), pins)
    present = _present(head, written)
    manifests = {
        path: content
        for path in sorted(manifest_files(definition, resolved) & present)
        if (content := await _content(ctx, as_, task, path, head, written)) is not None
    }
    previous = await refusals.previous() if refusals is not None else None
    if isinstance(previous, dict):
        return Checked(definition, (previous,), pins)
    found = check_run_task(
        definition,
        workflow,
        resolved,
        present,
        manifests,
        previous=previous,
        submitted=refusals is not None and await refusals.submitted(),
        secrets=frozenset(),
        machine=machine,
    )
    problems = list(found.problems)
    if refusals is not None:
        problems += await refusals.asks(definition)
    if problems:
        return Checked(definition, tuple(problems), pins)
    assert found.task is not None, "check_run_task gives a task whenever it finds nothing wrong"
    named = files_named(workflow, found.task)
    inners: list[PinnedWorkflow] = []
    for index, pin in enumerate(expanded.pins, start=1):
        inners.append(
            PinnedWorkflow(
                ref=pin.use,
                id=str(pin.workflow),
                commit=str(pin.at),
                files=await _workflow_facts(
                    ctx,
                    as_,
                    pin.workflow,
                    pin.at,
                    expanded.inner_files[index],
                    named.inner.get(index, ()),
                ),
            )
        )
    planned = plan_runs(
        definition,
        workflow,
        resolved,
        found.task,
        ref=str(ref),
        workflow_id=str(read.workflow),
        commit=str(read.at),
        task_files=await _task_facts(ctx, as_, task, head, written, present, named.task),
        workflow_files=await _workflow_facts(
            ctx, as_, read.workflow, read.at, files, named.workflow
        ),
        inner_workflows=tuple(inners),
        images=expanded.images,
        machine=machine,
        programs={use: primitives[use] for use in PROGRAM_USES if use in primitives},
    )
    if planned.plan is None:
        return Checked(definition, tuple(planned.problems), pins)
    asked = (definition.environment or Environment()).covering(
        languages_of(planned.plan, found.task.entrant)
    )
    locked = matching(lock, asked)
    plan = with_environment(planned.plan, locked, found.task.entrant) if locked else planned.plan
    hiding = await refusals.hiding(definition, found.task) if refusals is not None else []
    own = _repo(read.workflow, read.at)
    facts = task_facts(
        plan,
        found.task,
        workflow=own,
        declarations=read.request.get("inputs") or {},
        pins=(
            own,
            *(_repo(pin.workflow, pin.at) for pin in expanded.pins),
        ),
        uses={use: primitive_use(declaration) for use, declaration in primitives.items()},
        lock=locked,
        results_origin=ctx.forge.objects.link_origin(),
    )
    oversized = size_problems(facts, definition)
    if oversized:
        return Checked(definition, tuple(oversized), pins)
    return Checked(definition, (), pins, found.task, plan, tuple(hiding), facts)


async def published_at(ctx: Context, task: TaskId, at: VersionId) -> Published:
    """The publication at `at`, planned from its files as its save planned
    them, kept for this process. `ValueError` for one that no longer plans."""

    async def work() -> Published:
        found = await task_files.read_at(ctx, task, at)
        head = await ctx.forge.content.list_files(PLATFORM, task, at=at)
        lock = EnvironmentLock.model_validate(found.lock) if found.lock is not None else None
        checked = await plan(ctx, PLATFORM, task, head, {}, found.request, lock=lock)
        if checked.run_plan is None or checked.run_task is None:
            raise ValueError(f"the publication at {at} does not plan: {checked.errors}")
        return Published(
            checked.run_plan, compared_of(checked.run_plan), checked.run_task.runs_file()
        )

    return await ctx.memo.remembered(f"published.{task}.{at}", task_files.KEPT, work)


def matching(lock: EnvironmentLock | None, asked: Environment | None) -> EnvironmentLock | None:
    """`lock` when it is prepared for exactly what `asked` asks."""
    if asked is None or lock is None:
        return None
    expected = asked.requirements()
    if set(lock.platforms) != set(PLATFORMS):
        return None
    for languages in lock.platforms.values():
        if set(languages) != set(expected):
            return None
        if any(
            not entry.conda or entry.asked != expected[language]
            for language, entry in languages.items()
        ):
            return None
    return lock


def _present(head: FileSet, written: Mapping[str, WrittenEdit]) -> set[str]:
    """Every file of the state a save leaves: the head's and the save's,
    without the ones it removes.
    """
    removed = {path for path, edit in written.items() if edit.content is None}
    return {*head.tokens, *written} - removed

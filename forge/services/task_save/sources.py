import hashlib
from collections.abc import Mapping

from sqlalchemy import exists, select

from forge.db.tables import Grading
from forge.db.tables.gradings import FRONT
from forge.domain.content import ConflictToken, FileSet, WrittenEdit, has_path
from forge.domain.definitions import TaskDefinition
from forge.domain.errors import NotFound
from forge.domain.grading import GradingStatus
from forge.domain.identity import Identity
from forge.domain.ids import PublicationId, TaskId
from forge.domain.publication_record import Publication
from forge.domain.run_plan import RunPlan, Snapshot, compared_of
from forge.domain.run_task import RunsFile
from forge.domain.yaml_models import Problem
from forge.runtime.context import Context
from forge.services import entrant_view, planning, task_files, workflows
from forge.services.planning import Checked
from forge.services.task_save.records import CHANGED_CONTENT


async def _runs_file_of(ctx: Context, task: TaskId, publication: Publication) -> RunsFile | None:
    """What the publication's check found of its runs, none when its files
    do not read."""
    try:
        return (await planning.published_at(ctx, task, publication.version)).runs
    except ValueError:
        return None


async def _plan_of(ctx: Context, task: TaskId, publication: Publication) -> RunPlan | None:
    """The publication's plan, none when its files do not read."""
    try:
        return (await planning.published_at(ctx, task, publication.version)).plan
    except ValueError:
        return None


async def _submitted(ctx: Context, task: TaskId) -> bool:
    """Whether anyone has submitted to the task."""
    return bool(await ctx.db.scalar(select(exists().where(Grading.task_id == task, FRONT))))


async def _graded_under(ctx: Context, task: TaskId) -> set[str]:
    """The publications a graded submission of the task ran under: once
    there is one, T7 and T10 hold.
    """
    # Only entrant submissions count; filter staff test submissions when feature 13 adds them.
    return set(
        (
            await ctx.db.scalars(
                select(Grading.publication_id)
                .where(Grading.task_id == task, Grading.status == GradingStatus.DONE, FRONT)
                .distinct()
            )
        ).all()
    )


async def _definition_of(
    ctx: Context, task: TaskId, publication: Publication
) -> TaskDefinition | None:
    """The publication's settings, none when they do not check."""
    return await task_files.definition_at(ctx, task, publication.version)


async def _moved_workflows(
    ctx: Context, task: TaskId, definition: TaskDefinition, pins: Mapping[str, str]
) -> list[Problem]:
    """A problem at each workflow name the publication the task is graded on
    used for another workflow than the one it names now.
    """
    publications = await entrant_view.live(ctx, task)
    pinned = publications[-1].workflows if publications else {}
    problems: list[Problem] = []
    for name in sorted(pinned):
        if name not in pins or pins[name] == pinned[name]:
            continue
        problems.append(
            Problem(
                path=("workflow",),
                message=(
                    f"{name} is now a different workflow from the one this task was published "
                    "with, as happens when its owner is renamed and someone else takes the name. "
                    "Give the workflow you mean under its owner's current name."
                ),
            )
        )
    return problems


async def _yanked_workflows(ctx: Context, task: TaskId, pinned: Mapping[str, str]) -> list[Problem]:
    """Refuse only references newly pinned to a withdrawn version."""
    marks = await workflows.yanks_of(ctx, list(pinned.values()))
    if not marks:
        return []
    allowed: set[tuple[str, str]] = set()
    publications = await ctx.forge.workspaces.list_publications(task)
    if publications:
        latest = publications[-1]
        plan = await _plan_of(ctx, task, latest)
        for pin in () if plan is None else (plan.workflow, *plan.inner_workflows):
            name = pin.ref.rsplit("@", 1)[0]
            key = latest.workflows.get(name)
            if key is not None:
                allowed.add((key, pin.ref.rsplit("@", 1)[1]))
    problems: list[Problem] = []
    for ref, key in pinned.items():
        version = ref.rsplit("@", 1)[1]
        mark = marks.get(key, {}).get(version)
        if mark is not None and (key, version) not in allowed:
            problems.append(
                Problem(
                    path=("workflow",),
                    message=(
                        f"{ref} is not for new tasks. Its owner stopped new use of this "
                        f"version: {mark.reason}"
                    ),
                )
            )
    return problems


async def _published_snapshot(
    ctx: Context, as_: Identity, task: TaskId, latest: Publication
) -> tuple[Snapshot, FileSet]:
    """What the latest publication's grading depends on, and its files."""
    files = await ctx.forge.content.list_files(as_, task, at=latest.version)
    try:
        found = await planning.published_at(ctx, task, latest.version)
    except ValueError:
        return Snapshot(plan=None, data={}, compared=None), files
    data = {
        path: str(token)
        for each in found.compared.task_paths
        for path, token in _under(files, each).items()
    }
    return Snapshot(plan=found.plan, data=data, compared=found.compared), files


def _under(files: FileSet, path: str) -> Mapping[str, ConflictToken]:
    """The files `path` names in `files`: the one file, or every file under a
    folder.
    """
    if path.endswith("/"):
        return files.under(path)
    return {path: files.tokens[path]} if path in files.tokens else {}


async def _saved_snapshot(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    checked: Checked,
    published: FileSet,
) -> Snapshot:
    """What the saved state's grading would depend on. A data file the save
    does not write compares by its token at the head; one it writes compares
    by the token it had at the publication when its content is the same, and
    otherwise by a digest of its content that no token equals; one it
    removes is not there, so the comparison names it removed.
    """
    plan = checked.run_plan
    assert plan is not None
    compared = compared_of(plan)
    data: dict[str, str] = {}
    for named in compared.task_paths:
        for path, token in _under(head, named).items():
            if path not in written:
                data[path] = str(token)
        for path, edit in written.items():
            if edit.content is not None and has_path((path,), named):
                data[path] = await _digest(ctx, as_, task, path, edit.content, published)
    return Snapshot(plan=plan, data=data, compared=compared)


async def _digest(
    ctx: Context, as_: Identity, task: TaskId, path: str, content: bytes, published: FileSet
) -> str:
    if path in published.tokens:
        before = await ctx.forge.content.read_file(as_, task, path, at=published.version)
        if before.content == content:
            return str(before.token)
    return f"{CHANGED_CONTENT}{hashlib.sha256(content).hexdigest()}"


async def _number_of(ctx: Context, task: TaskId, publication: PublicationId) -> int:
    for found in await ctx.forge.workspaces.list_publications(task):
        if found.id == publication:
            return found.number
    raise NotFound(f"the publication {publication} of {task} is not listed")

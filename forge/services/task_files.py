"""A task's files read back through forge's reader (Open question 28):
the request they were built from, at any version of the task."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from forge.domain.ci_files.main_file import LOCK_FILE
from forge.domain.ci_files.task_file import (
    FORGE_PATHS,
    GRADE_PATH,
    Pinned,
    ReadTask,
    pinned_use,
    read_task,
)
from forge.domain.content import ConflictToken, FileSet, joint_token
from forge.domain.definitions import TASK_FILE, TaskDefinition, task_of
from forge.domain.identity import PLATFORM, Identity
from forge.domain.ids import TaskId, VersionId, WorkflowId
from forge.domain.port_values import natural
from forge.domain.roles import Role, task_scope
from forge.domain.yaml_models import InvalidDefinition
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import names, workflow_boxes
from forge.services.access import Organiser, require

KEPT = timedelta(hours=1)
"""How long this process keeps a version's files as read: a commit never
changes, so the time only bounds what is held."""


def request_token(head: FileSet) -> ConflictToken:
    """The token the request is read with: one for forge's files together,
    so a save over another's change to any of them is a conflict."""
    return joint_token({path: head.tokens.get(path, "") for path in FORGE_PATHS})


async def files_at(ctx: Context, as_: Identity, task: TaskId, at: VersionId) -> dict[str, bytes]:
    """Forge's files of the task at `at`."""
    listing = await ctx.forge.content.list_files(as_, task, at=at)
    return {
        path: (await ctx.forge.content.read_file(as_, task, path, at=at)).content
        for path in FORGE_PATHS
        if path in listing.tokens
    }


async def _pinned(ctx: Context, grade: bytes | None) -> Pinned | None:
    """The workflow `grade.yml` calls: its reference, named by the first
    version that stands at its commit, and its inputs as declared there."""
    use = pinned_use(grade)
    if use is None:
        return None
    workflow = WorkflowId(use.workflow)
    at = VersionId(use.sha)
    versions = await ctx.forge.workflows.versions_at(PLATFORM, workflow, at)
    if not versions:
        raise ValueError(f"no version of {workflow} stands at {at}")
    owner, _, name = workflow.partition("/")
    owner = (await names.names_of(ctx, [owner])).get(owner, owner)
    request = await workflow_boxes.request_at(ctx, PLATFORM, workflow, at)
    return Pinned(f"{owner}/{name}@{min(versions, key=natural)}", request.get("inputs") or {})


async def read_at(ctx: Context, task: TaskId, at: VersionId) -> ReadTask:
    """The task's files at `at` read back, kept for this process."""

    async def read() -> ReadTask:
        files = await files_at(ctx, PLATFORM, task, at)
        grade = files.get(GRADE_PATH)
        return read_task(
            files.get(TASK_FILE), files.get(LOCK_FILE), grade, await _pinned(ctx, grade)
        )

    return await ctx.memo.remembered(f"task_files.{task}.{at}", KEPT, read)


async def definition_at(ctx: Context, task: TaskId, at: VersionId) -> TaskDefinition | None:
    """The task's settings at `at`, none for a draft's that do not check."""
    try:
        return task_of((await read_at(ctx, task, at)).request)
    except InvalidDefinition:
        return None


@dataclass(frozen=True, slots=True)
class TaskRequest:
    """The task request at the head, as its editor reads it, with the token
    a save gives back and the version it was read at."""

    request: dict[str, Any]
    token: ConflictToken
    version: VersionId


@action
async def read(ctx: Context, organiser: Organiser, task: TaskId) -> TaskRequest:
    """The task's request at its head. Needs the observer role at the task."""
    require(organiser, task_scope(task), Role.OBSERVER)
    head = await ctx.forge.content.list_files(organiser.identity, task)
    found = await read_at(ctx, task, head.version)
    return TaskRequest(found.request, request_token(head), head.version)

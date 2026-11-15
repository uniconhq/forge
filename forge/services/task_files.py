"""A task's files read back through forge's reader (Open question 28):
the request they were built from, at any version of the task."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from forge.domain.ci_files.facts import Published, published
from forge.domain.ci_files.task_file import FORGE_PATHS, LOCK_FILE, ReadTask, read_task
from forge.domain.content import ConflictToken, FileSet, joint_token
from forge.domain.definitions import TASK_FILE, TaskDefinition, task_of
from forge.domain.identity import PLATFORM, Identity
from forge.domain.ids import TaskId, VersionId
from forge.domain.roles import Role, task_scope
from forge.domain.yaml_models import InvalidDefinition
from forge.runtime.actions import action
from forge.runtime.context import Context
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


async def read_at(ctx: Context, task: TaskId, at: VersionId) -> ReadTask:
    """The task's files at `at` read back, kept for this process."""

    async def read() -> ReadTask:
        files = await files_at(ctx, PLATFORM, task, at)
        return read_task(files.get(TASK_FILE), files.get(LOCK_FILE))

    return await ctx.memo.remembered(f"task_files.{task}.{at}", KEPT, read)


async def published_at(ctx: Context, task: TaskId, at: VersionId) -> Published:
    """The publication at `at` as its files hold it: its plan and what its
    check found of its runs, never planned again. `ValueError` for files
    that do not read, or hold no plan."""
    found = await read_at(ctx, task, at)
    return published(found.plan, found.runs, found.released)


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

from collections.abc import Collection, Mapping
from typing import Any

from forge.domain.ci_files.task_file import TaskFacts, build_task
from forge.domain.content import ConflictToken, FileSet, WrittenEdit
from forge.domain.definitions import CONTEST_FILE, ContestDefinition, parse_contest
from forge.domain.errors import NotFound
from forge.domain.identity import PLATFORM, Identity
from forge.domain.ids import TaskId, VersionId
from forge.domain.release import has_started
from forge.domain.roles import contest_id_of, task_scope
from forge.domain.uploads import ATTRIBUTES_FILE, attributes_text, may_be_pointer, upload_info
from forge.domain.yaml_models import InvalidDefinition, Problem
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import task_files
from forge.services.access import Organiser
from forge.services.task_save.records import Draft

log = get_logger(__name__)


async def _contest(ctx: Context, task: TaskId) -> ContestDefinition | None:
    """The settings of the task's contest, read as the platform, since an
    organiser of the task alone may not read the contest; none when they do
    not read.
    """
    contest = contest_id_of(task_scope(task))
    try:
        found = await ctx.forge.content.read_file(PLATFORM, contest, CONTEST_FILE)
        return parse_contest(found.content)
    except NotFound, InvalidDefinition:
        return None


async def _contest_running(ctx: Context, task: TaskId) -> bool:
    """Whether the task's contest has started and is not archived."""
    contest = await _contest(ctx, task)
    return contest is not None and has_started(contest, ctx.now)


async def _built(
    ctx: Context, task: TaskId, head: FileSet, request: Mapping[str, Any], facts: TaskFacts
) -> dict[str, WrittenEdit]:
    """Forge's files built from `request` and `facts`, each that differs from
    the head's, and a removal of each the request no longer has."""
    files = await task_files.files_at(ctx, PLATFORM, task, head.version)
    return {
        path: WrittenEdit(content, head.tokens.get(path))
        for path, content in build_task(request, facts).items()
        if content != files.get(path)
    }


async def _write(
    ctx: Context,
    organiser: Organiser,
    task: TaskId,
    head: FileSet,
    written: Mapping[str, WrittenEdit],
    message: str,
) -> VersionId:
    """Write the save's files, forge's built ones among them, as one change,
    and return its version; with nothing to write, the head is the version.
    The platform writes it, the only account a task's files are written by
    at the forge (#443), with the organiser as its author, so the history is
    theirs; `save` has checked they may.
    """
    files: dict[str, bytes | None] = {path: edit.content for path, edit in written.items()}
    if not files:
        return head.version
    expected: dict[str, ConflictToken | None] = {path: edit.token for path, edit in written.items()}
    listing = await _listing(ctx, task, head, files)
    if listing is not None:
        files[ATTRIBUTES_FILE] = listing.content
        expected[ATTRIBUTES_FILE] = listing.token
    return await ctx.forge.content.save_files(
        PLATFORM, task, files, expected=expected, message=message, author=organiser.user.id
    )


async def _listing(
    ctx: Context, task: TaskId, head: FileSet, files: Mapping[str, bytes | None]
) -> WrittenEdit | None:
    """The task's `ATTRIBUTES_FILE` for a change writing `files` over
    `head`, naming every upload the task holds after it, so a job's checkout
    of the task gets the files themselves and not their pointers; a removal
    when it names none. None when the list stays the same and the change
    writes no upload, since the forge stores an upload written while the
    list names its path as a pointer to its pointer, and the list is taken
    out and put back around the files only when the change carries it.
    """
    kept = [
        path
        for path in head.tokens
        if path not in files
        and path != ATTRIBUTES_FILE
        and (path not in head.sizes or may_be_pointer(head.sizes[path]))
    ]
    held = ATTRIBUTES_FILE in head.tokens
    read = [*kept, ATTRIBUTES_FILE] if held else kept
    tokens = [head.tokens[path] for path in read]
    blobs = await ctx.forge.content.read_blobs(PLATFORM, task, tokens) if tokens else {}
    contents: dict[str, bytes] = {}
    for path in read:
        found = blobs.get(head.tokens[path])
        if found is None:
            found = (
                await ctx.forge.content.read_file(PLATFORM, task, path, at=head.version)
            ).content
        contents[path] = found
    uploads = [path for path in kept if upload_info(contents[path]) is not None]
    uploaded = [
        path
        for path, content in files.items()
        if content is not None and upload_info(content) is not None
    ]
    listed = attributes_text([*uploads, *uploaded]) if uploads or uploaded else None
    if listed == contents.get(ATTRIBUTES_FILE) and not uploaded:
        return None
    return WrittenEdit(listed, head.tokens.get(ATTRIBUTES_FILE))


async def _landed_under(
    ctx: Context,
    as_: Identity,
    task: TaskId,
    head: FileSet,
    version: VersionId,
    written: Collection[str],
) -> bool:
    """Whether the change at `version` sits on something other than `head`:
    a file this save did not write differs from the head it checked, so
    another save landed between the check and the write. The list of
    uploads is left out, since the change itself writes it whenever it
    changes (`_listing`).
    """
    after = await ctx.forge.content.list_files(as_, task, at=version)
    return any(
        head.tokens.get(path) != after.tokens.get(path)
        for path in head.tokens.keys() | after.tokens.keys()
        if path not in written and path != ATTRIBUTES_FILE
    )


def _draft(
    organiser: Organiser,
    task: TaskId,
    version: VersionId,
    errors: tuple[Problem, ...],
    held_back: tuple[str, ...],
) -> Draft:
    log.info(
        "publications.draft",
        task=task,
        version=version,
        errors=len(errors),
        held_back=len(held_back),
        user_id=organiser.user.id,
    )
    return Draft(version, errors, held_back)

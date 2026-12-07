"""A contest's or a task's files, read through the port as the organiser
doing it, so the forge's own permission check stays underneath the
platform's for every read, and written by the platform with the organiser as
the change's author, so the history of each file is theirs. A contest's and
a task's files are written by the platform alone at the forge (#443): no
role there writes them, so everything that changes them comes through the
package, an organiser's edits through here and `publications.save`, and the
checks here are the only gate for those. Reading
needs the observer role at the place and writing the manager role.

Every write carries the token the file was read with, and a file that has
moved since is `Conflict`, with nothing written. A write to a contest's
`contest.yaml` is validated first and refused whole when it is not valid,
or when it moves a task's timeline behind what rows already did, or opens
the contest while a task it lists is not published or its statement is not
written (`timelines.check_contest`),
or when a leaderboard breaks the leaderboard check, reads what a task it reads does not
give, or chooses by a mark, the hold's `from` leaves the contest or is set
to a time passed, or a task's marks fall below what a row holds
(`leaderboards.check_contest`), and a manager's change to one of its
admin-only keys is refused naming each. One that is written answers with
what the check notes beside the version (`Written`). A
write to a task is a save of the task, which publishes it when it is valid
(`publications.save`). A contest's rollback is not an undo: the file as it
was at the chosen version is written back as a new change through the same
write, so the history stays whole.

A file the organiser uploaded is held in the commit as a pointer to its
bytes in the forge's large-file store, and is read and listed as an upload,
with the size and digest of what it holds, so it is never opened as text;
it is changed by uploading it again (`write_upload`). Every read names a
version holding the file as read, and `download` opens the door to any file
of a task at such a version, typed or uploaded, for the proxy to stream it
to the organiser from the forge's store whatever its size.
"""

import uuid
from dataclasses import dataclass, replace

from forge.domain.ci_files.task_file import forge_writes
from forge.domain.content import (
    SMALL_FILE,
    Change,
    ConflictToken,
    Edit,
    EntryKind,
    File,
    TreeEntry,
    Uploaded,
    check_path,
    check_written_path,
    in_ci_folder,
    start_of,
)
from forge.domain.contest_changes import contest_changes
from forge.domain.definitions import (
    CONTEST_FILE,
    ContestDefinition,
    admin_only_changes,
    admin_only_refusal,
    parse_contest,
)
from forge.domain.errors import AdminOnly, ConfirmationRequired, Conflict, NotFound, PortError
from forge.domain.identity import PLATFORM
from forge.domain.ids import ContestId, TaskId, VersionId, is_commit
from forge.domain.release import has_started
from forge.domain.roles import Role, ScopeKind, holds, scope_of_place, task_scope
from forge.domain.uploads import (
    Door,
    may_be_pointer,
    refuse_pointer,
    upload_info,
)
from forge.domain.yaml_models import InvalidDefinition, mapping_or_empty
from forge.log import get_logger
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import entrant_view, leaderboards, places, task_save, timelines
from forge.services.access import Organiser, require
from forge.services.task_save import Draft, Published
from forge.services.task_save.records import Preparing

log = get_logger(__name__)

Place = ContestId | TaskId

NO_SUCH_VERSION = "The task has no such version."


@dataclass(frozen=True, slots=True)
class Written:
    """A contest's file written: the version the change made, and, for
    `contest.yaml`, each leaderboard's notes on the tasks it covers, such as one
    that counts nothing from a task; the organisers' reading of the leaderboards
    carries the same notes beside each.
    """

    version: VersionId
    notes: tuple[str, ...] = ()


@action
async def read(
    ctx: Context, organiser: Organiser, place: Place, path: str, at: VersionId | None = None
) -> File:
    """One file at the latest version, or at `at`, with the token a write
    presents back, saying so when it is an upload: its content is then the
    pointer, and the file's own bytes are in the forge's large-file store.
    """
    require(organiser, scope_of_place(place), Role.OBSERVER)
    found = await ctx.forge.content.read_file(organiser.identity, place, check_path(path), at=at)
    return replace(found, upload=upload_info(found.content))


@action
async def download(
    ctx: Context, organiser: Organiser, task: TaskId, path: str, at: VersionId
) -> Door:
    """Where one file of the task is read whole at the version `at`, a
    commit's id as a file read gives it, and what to present there as the
    organiser, for the proxy to fetch it and stream it to them: a typed file
    and an upload alike, an upload as the bytes its pointer names, whatever
    its size. Any file of the task, forge's included, which an observer
    reads anyway. Needs the observer role reaching the task; `InvalidPath`
    for a path that is not plain and `NotFound` for a version that is not a
    commit's id, which the forge would read as a name. Whether the file is
    there at that version is the forge's to answer when the proxy asks.
    """
    require(organiser, task_scope(task), Role.OBSERVER)
    if not is_commit(at):
        raise NotFound(NO_SUCH_VERSION)
    door = await ctx.forge.content.media_door(organiser.identity, task, check_path(path), at=at)
    log.info("files.download_opened", task=task, user_id=organiser.user.id)
    return door


@action
async def tree(
    ctx: Context, organiser: Organiser, place: Place, path: str = ""
) -> tuple[TreeEntry, ...]:
    """The files and folders directly under `path`, each file that is an
    upload with the size and digest of what it holds, and each small text
    file with its `start` (M67), so a folder of a hundred tests is one
    listing per test and not one read per file. Every file of at most
    `SMALL_FILE` bytes is read, all of them in one batch (`read_blobs`):
    that tells a typed file from an upload, whose pointer is never shown as
    its start, and gives a typed one's start when it is text. A larger file
    is never read, and nor is a pointer-sized one the batch did not answer
    for, which is read alone to tell (`uploads.may_be_pointer`). Each
    entry forge writes itself is marked `forge`, by the rule a write is
    refused with.
    """
    require(organiser, scope_of_place(place), Role.OBSERVER)
    folder = check_path(path) if path else ""
    entries = await ctx.forge.content.list_tree(organiser.identity, place, folder)
    small = {
        ConflictToken(entry.token)
        for entry in entries
        if entry.kind is EntryKind.FILE
        and entry.token is not None
        and entry.size is not None
        and entry.size <= SMALL_FILE
    }
    blobs = await ctx.forge.content.read_blobs(organiser.identity, place, small) if small else {}
    ours = forge_writes if scope_of_place(place).kind is ScopeKind.TASK else in_ci_folder
    found: list[TreeEntry] = []
    for listed in entries:
        entry = replace(listed, forge=ours(listed.path))
        content = blobs.get(ConflictToken(entry.token)) if entry.token is not None else None
        if content is None:
            found.append(await _with_upload(ctx, organiser, place, entry))
            continue
        upload = upload_info(content)
        found.append(
            replace(entry, upload=upload)
            if upload is not None
            else replace(entry, start=start_of(content))
        )
    return tuple(found)


async def _with_upload(
    ctx: Context, organiser: Organiser, place: Place, entry: TreeEntry
) -> TreeEntry:
    if entry.kind is not EntryKind.FILE or not may_be_pointer(entry.size):
        return entry
    try:
        found = await ctx.forge.content.read_file(organiser.identity, place, entry.path)
    except NotFound:
        return entry
    return replace(entry, upload=upload_info(found.content))


@action
async def history(
    ctx: Context, organiser: Organiser, place: Place, path: str | None = None
) -> tuple[Change, ...]:
    """Every change to the place, or to one file in it, newest first, each
    with who made it, by id and username, and when. A version's author is
    named whether or not they still hold a role at the place, since a
    history that cannot name its authors is no true record; only those who
    may read the history read the names in it, and no other route names a
    user by id. The forge names most authors itself, as the history comes;
    one it gives an id for and no name is looked up once.
    """
    require(organiser, scope_of_place(place), Role.OBSERVER)
    changes = await ctx.forge.content.history(
        organiser.identity, place, check_path(path) if path is not None else None
    )
    unnamed = dict.fromkeys(
        change.author_id
        for change in changes
        if change.author_id is not None and change.author is None
    )
    if not unnamed:
        return changes
    await ctx.let_go()
    names: dict[int, str | None] = {}
    for author in unnamed:
        try:
            names[author] = (await ctx.forge.identity.find_user(author)).username
        except PortError:
            names[author] = None
    return tuple(
        replace(change, author=names[change.author_id]) if change.author_id in names else change
        for change in changes
    )


@action
async def write(
    ctx: Context,
    organiser: Organiser,
    place: Place,
    path: str,
    content: bytes,
    expected: ConflictToken | None,
    *,
    message: str | None = None,
    confirm: bool = False,
    asked: str | None = None,
    keep_as_draft: bool = False,
) -> Written | Published | Draft | Preparing:
    """Write one file, `expected` being the token it was read with or none
    for a new file. A contest's file comes back as the version written, with
    its leaderboards' notes; a task's as the save's publication or draft,
    `confirm`, `asked` and `keep_as_draft` doing what they do for a save.
    """
    scope = scope_of_place(place)
    require(organiser, scope, Role.MANAGER)
    check_written_path(path)
    if scope.kind is ScopeKind.TASK:
        return await task_save.save(
            ctx,
            organiser,
            TaskId(place),
            {path: Edit(content, expected)},
            confirm=confirm,
            asked=asked,
            keep_as_draft=keep_as_draft,
            message=message,
        )
    return await _write_contest(
        ctx, organiser, ContestId(place), path, content, expected, message, confirm, asked
    )


async def _write_contest(
    ctx: Context,
    organiser: Organiser,
    contest: ContestId,
    path: str,
    content: bytes,
    expected: ConflictToken | None,
    message: str | None,
    confirm: bool,
    asked: str | None,
) -> Written:
    scope = scope_of_place(contest)
    refuse_pointer(path, content)
    notes: list[str] = []
    if path == CONTEST_FILE:
        after = parse_contest(content)
        await timelines.hold_rules(ctx, contest)
        try:
            current = await ctx.forge.content.read_file(organiser.identity, contest, path)
        except NotFound:
            current = None
        before = current.content if current is not None else None
        basis = (
            current.version
            or (await ctx.forge.content.list_files(organiser.identity, contest)).version
            if current is not None
            else (await ctx.forge.content.list_files(organiser.identity, contest)).version
        )
        if confirm and asked is not None and asked != basis:
            raise Conflict(
                "The contest changed since this question was asked. Reload it and save again."
            )
        if not holds(organiser.grants, scope, Role.ADMIN):
            keys = admin_only_changes(
                "contest", mapping_or_empty(before), mapping_or_empty(content)
            )
            if keys:
                log.info("files.refused", place=contest, keys=keys, user_id=organiser.user.id)
                raise AdminOnly(admin_only_refusal(scope.name, keys), keys=keys)
        standing = await _last_read(ctx, organiser, contest, before)
        timeline = await timelines.check_contest(ctx, contest, standing, after)
        problems = timeline.problems
        checked = await leaderboards.check_contest(ctx, contest, standing, after)
        problems += checked.problems
        notes = checked.notes
        if problems:
            raise InvalidDefinition(CONTEST_FILE, problems)
        hiding = (*timeline.hiding, *checked.hiding)
        if not confirm:
            changes = (
                contest_changes(standing, after)
                if standing is not None and has_started(standing, ctx.now)
                else ()
            )
            if changes or hiding:
                raise ConfirmationRequired(
                    " ".join(["This save asks first.", *changes, "Save it?"]),
                    hiding=tuple(hiding),
                    changes=list(changes),
                    asked=str(basis),
                )
    version = await ctx.forge.content.write_file(
        PLATFORM,
        contest,
        path,
        content,
        message=message or f"Update {path}",
        expected=expected,
        author=organiser.user.id,
    )
    if path == CONTEST_FILE:
        entrant_view.forget_contests(ctx)
        # A task put back by hand gets its places as `put_back` makes them.
        for entry in after.tasks:
            old = standing.entry(entry.id) if standing is not None else None
            if old is not None and old.withdrawn and not entry.withdrawn:
                places.ahead_at(ctx, TaskId(f"{contest}/{entry.id}"))
    log.info("files.written", place=contest, path=path, version=version, user_id=organiser.user.id)
    return Written(version, tuple(notes))


@action
async def rollback(
    ctx: Context,
    organiser: Organiser,
    contest: ContestId,
    path: str,
    version: VersionId,
    expected: ConflictToken | None,
    *,
    message: str | None = None,
    confirm: bool = False,
    asked: str | None = None,
) -> Written:
    """Write a contest's file as it was at `version` back as a new change,
    as `write` does, `expected` being the token of the file as it is now.
    `NotFound` when the file was not there at that version.
    """
    require(organiser, scope_of_place(contest), Role.MANAGER)
    check_written_path(path)
    old = await ctx.forge.content.read_file(organiser.identity, contest, path, at=version)
    written = await _write_contest(
        ctx,
        organiser,
        contest,
        path,
        old.content,
        expected,
        message or f"Roll back {path} to {version}",
        confirm,
        asked,
    )
    log.info("files.rolled_back", place=contest, path=path, to=version, user_id=organiser.user.id)
    return written


SETTINGS_LOOKED_BACK = 50
"""How many earlier versions of `contest.yaml` a save looks back through for
settings that read, when the ones it replaces do not."""


async def _last_read(
    ctx: Context, organiser: Organiser, contest: ContestId, before: bytes | None
) -> ContestDefinition | None:
    """The contest's settings a save is checked against (C2, #438): the
    ones it replaces, or, when those do not read, the latest earlier
    version's that do, since what entrants already have does not depend on
    whether yesterday's file reads; none for a contest whose settings never
    read, or a new file.
    """
    found = _parsed(before)
    if found is not None or before is None:
        return found
    changes = await ctx.forge.content.history(organiser.identity, contest, CONTEST_FILE)
    for change in changes[1 : SETTINGS_LOOKED_BACK + 1]:
        try:
            older = await ctx.forge.content.read_file(
                organiser.identity, contest, CONTEST_FILE, at=change.version
            )
        except NotFound:
            continue
        found = _parsed(older.content)
        if found is not None:
            return found
    return None


def _parsed(content: bytes | None) -> ContestDefinition | None:
    """The contest's settings as they stood, or none when they did not read."""
    if content is None:
        return None
    try:
        return parse_contest(content)
    except InvalidDefinition:
        return None


@action
async def write_upload(
    ctx: Context,
    organiser: Organiser,
    task: TaskId,
    path: str,
    upload: uuid.UUID,
    expected: ConflictToken | None,
    *,
    message: str | None = None,
    confirm: bool = False,
    asked: str | None = None,
    keep_as_draft: bool = False,
) -> Published | Draft | Preparing:
    """Put a file the organiser uploaded into the task at `path`, as a save
    like any other: the commit carries the pointer to it beside the
    organiser's other files and the compiled plans, so a task is never half
    changed. The bytes went to the forge before this, through the upload
    door (`services.uploads.task_file_slot`).

    Only a task takes one. A contest's files are the ones people type, and
    nothing it holds is large enough to need the store.
    """
    require(organiser, task_scope(task), Role.MANAGER)
    check_written_path(path)
    return await task_save.save(
        ctx,
        organiser,
        task,
        {path: Edit(Uploaded(upload), expected)},
        confirm=confirm,
        asked=asked,
        keep_as_draft=keep_as_draft,
        message=message,
    )

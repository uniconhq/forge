"""Contest and task content: the places that hold the files defining them,
made and kept protected as the platform, as workflows are kept too, and the
files themselves, read as the caller and written by the platform alone, with
the organiser who saved named as each change's author (#443), and a conflict
check on every write.
"""

from collections.abc import Collection, Mapping
from typing import Protocol

from forge.domain.content import Change, ConflictToken, File, Files, FileSet, TreeEntry
from forge.domain.identity import Identity
from forge.domain.ids import ContestId, OrgId, TaskId, VersionId
from forge.domain.uploads import Door
from forge.port.uploads import WorkflowPlace

ContentPlace = ContestId | TaskId


class ContentPort(Protocol):
    async def create_contest(self, org: OrgId, key: str, files: Files) -> ContestId:
        """Make the contest filed under `key` in the org with its starter
        files, as the platform, and nothing else: `secure` gives it its roles
        and its protection. `Conflict` when the key is taken.
        """
        ...

    async def create_task(self, contest: ContestId, key: str, files: Files) -> TaskId:
        """Make the task filed under `key` in the contest with its starter
        files, as the platform, and nothing else: `secure` gives it its roles
        and its protection. `Conflict` when the key is taken.
        """
        ...

    async def secure(self, place: ContentPlace | WorkflowPlace) -> int:
        """Give the place what keeps it right, as the platform: its files
        are written by the platform alone, so no role at the forge changes
        them there (#443), and its history cannot be rewritten. A contest and
        a task are reached by the roles of their contest and, for a task, of
        the task itself. A task and a workflow can be changed only through
        the platform, and all their versions are reserved for it; the CI runs
        at a task and never at a workflow. Each is checked first and only
        what is missing is put back, so this can be run again. Returns how
        many it had to put back.
        """
        ...

    async def delete_place(self, place: ContentPlace) -> None:
        """Remove the contest or task, as the platform: its files and history
        and the roles of its own that `secure` made. A contest's roles reach
        its tasks too, so this is for a contest with no tasks. A place not
        there changes nothing, and a deletion that fails leaves the place
        with the roles it had.
        """
        ...

    async def exists(self, place: ContentPlace) -> bool:
        """Whether the contest or task is there, read as the platform."""
        ...

    async def may_write(self, place: ContentPlace, user_id: int) -> bool:
        """Whether the person currently has write access at the forge.

        Every write naming an author checks this permission in the adapter,
        so callers cannot omit the check. Platform writes without an author
        need no permission check.
        """
        ...

    async def list_contests(self, as_: Identity, org: OrgId) -> tuple[ContestId, ...]:
        """Every contest in the org the identity may read."""
        ...

    async def list_tasks(self, as_: Identity, contest: ContestId) -> tuple[TaskId, ...]:
        """Every task in the contest the identity may read."""
        ...

    async def read_file(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId | None = None
    ) -> File:
        """One file at the latest version, or at `at`. `NotFound` when there is
        no such file; `Forbidden` when the identity may not read it.
        """
        ...

    async def read_media(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId, max_size: int
    ) -> bytes:
        """One file's bytes at a version, an upload's included: for a file
        kept in the large-file store, the bytes its pointer names and never
        the pointer. `NotFound` when there is no such file; `Rejected` when
        it is larger than `max_size` bytes, read no further.
        """
        ...

    async def media_door(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId
    ) -> Door:
        """Where one file's bytes at a version are read whole, an upload's
        as the bytes its pointer names, and what to present there as `as_`,
        for the proxy to fetch them from and stream to the person. Nothing is
        read here: the forge checks `as_` may read the file, and that it is
        there, when the proxy asks.
        """
        ...

    async def write_file(
        self,
        as_: Identity,
        place: ContentPlace,
        path: str,
        content: bytes,
        *,
        message: str,
        expected: ConflictToken | None,
        author: int | None = None,
    ) -> VersionId:
        """Write one file and return the version it made. `expected` is the
        token the file was read with, or none to create it; `Conflict` when
        the file has changed since, or exists when none was expected.
        `author`, a person by the forge's id for them, is who the change is
        recorded as made by when the platform writes it for them.
        """
        ...

    async def save_files(
        self,
        as_: Identity,
        place: ContentPlace,
        files: Mapping[str, bytes | None],
        *,
        expected: Mapping[str, ConflictToken | None],
        message: str,
        author: int | None = None,
    ) -> VersionId:
        """Write every file in `files` as one change, as `as_`, and return the
        version it made; a file given as none is removed. `expected` holds
        the token each file was read with, and none, or no entry, for a file
        the change creates. `Conflict`, with nothing written, when any of
        them has changed since or exists when none was expected. `author`
        is who the change is recorded as made by, as for `write_file`.
        Every file is written as given, a pointer as the pointer. When the
        change carries the list of large files
        (`forge.domain.uploads.ATTRIBUTES_FILE`), that list applies to none
        of this change's files, and a change that writes a pointer carries
        the list, since one written while the list names its path is stored
        as a pointer to the pointer.
        """
        ...

    async def list_files(
        self, as_: Identity, place: ContentPlace, *, at: VersionId | None = None
    ) -> FileSet:
        """Every file in the place at the latest version, or at `at`, with
        the version that is and each file's token.
        """
        ...

    async def list_tree(
        self, as_: Identity, place: ContentPlace, path: str = ""
    ) -> tuple[TreeEntry, ...]:
        """The entries directly under `path`, each file with its token."""
        ...

    async def read_blobs(
        self, as_: Identity, place: ContentPlace, tokens: Collection[ConflictToken]
    ) -> Mapping[ConflictToken, bytes]:
        """The content of each file the place holds, by its token, as its
        commit holds it, an upload as its pointer, in as few calls as the
        forge allows; a token the place does not hold is left out. Meant for
        small files: each is read whole.
        """
        ...

    async def history(
        self, as_: Identity, place: ContentPlace, path: str | None = None
    ) -> tuple[Change, ...]:
        """Every change to the place, or to one path in it, newest first."""
        ...

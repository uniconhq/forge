"""The content area in memory. A contest or task is made bare, as at a real
forge, and `secure` attaches its roles and its protection; a person reaches
it through an org role, or through a contest or task role once attached. A
scope's three roles are attached together, and `secure` counts each.
"""

from collections.abc import Collection, Mapping
from dataclasses import replace
from urllib.parse import quote

from forge.adapters.git.fake.state import Repo, State, token_of
from forge.adapters.git.fake.uploads import FakeUploads, repo_of
from forge.adapters.ids import (
    CONTEST,
    EVERY_TAG,
    TASK,
    ContestRef,
    TaskRef,
    location,
    parse_contest,
    parse_workflow,
)
from forge.domain.content import (
    Change,
    ConflictToken,
    EntryKind,
    File,
    Files,
    FileSet,
    TreeEntry,
)
from forge.domain.errors import Conflict, Forbidden, NotFound, Rejected
from forge.domain.identity import PLATFORM, Identity
from forge.domain.ids import ContestId, OrgId, TaskId, VersionId
from forge.domain.roles import Role, Scope
from forge.domain.uploads import Door
from forge.port.content import ContentPlace
from forge.port.uploads import TaskPlace, WorkflowPlace

TASK_DEPTH = 2
"""How many slashes a task's id holds: `<org>/<contest>/<task>`."""


class FakeContent:
    def __init__(self, state: State, uploads: FakeUploads) -> None:
        self._state = state
        self._uploads = uploads
        self._doors: dict[str, tuple[Identity, ContentPlace, str, VersionId]] = {}

    async def create_contest(self, org: OrgId, key: str, files: Files) -> ContestId:
        self._state.record("create_contest", PLATFORM, org=org, key=key)
        self._state.check_up()
        self._state.org(org)
        ref = ContestRef(org, key)
        self._state.create_repo(PLATFORM, org, ref.repo, files, scope=Scope(org, key))
        return ref.id

    async def create_task(self, contest: ContestId, key: str, files: Files) -> TaskId:
        self._state.record("create_task", PLATFORM, contest=contest, key=key)
        self._state.check_up()
        parent = parse_contest(contest)
        ref = TaskRef(parent.org, parent.contest, key)
        self._state.create_repo(
            PLATFORM, ref.org, ref.repo, files, scope=Scope(ref.org, ref.contest, ref.task)
        )
        return ref.id

    async def secure(self, place: ContentPlace | WorkflowPlace) -> int:
        self._state.record("secure", PLATFORM, place=place)
        self._state.check_up()
        if isinstance(place, WorkflowPlace):
            ref = parse_workflow(place.workflow)
            return _every_ref(self._state.repo(ref.owner, ref.repo))
        repo = self._state.repo(*location(place))
        assert repo.scope is not None
        put_back = 0
        for scope in repo.scope.lineage()[1:]:
            if scope not in repo.teams:
                repo.teams.add(scope)
                put_back += len(Role)
        if repo.scope.task is None:
            return put_back + _locked(repo)
        return put_back + _every_ref(repo) + _actions_on(repo)

    async def delete_place(self, place: ContentPlace) -> None:
        self._state.record("delete_place", PLATFORM, place=place)
        self._state.check_up()
        owner, name = location(place)
        repo = self._state.repos.pop((owner, name), None)
        org = self._state.orgs.get(owner)
        if repo is None or repo.scope is None or org is None:
            return
        for role in Role:
            org.roles.pop((repo.scope, role), None)

    async def exists(self, place: ContentPlace) -> bool:
        self._state.record("exists", PLATFORM, place=place)
        self._state.check_up()
        try:
            self._state.repo(*location(place))
        except NotFound:
            return False
        return True

    async def may_write(self, place: ContentPlace, user_id: int) -> bool:
        self._state.record("may_write", PLATFORM, place=place, user_id=user_id)
        self._state.check_up()
        return self._state.may_write(user_id, self._state.repo(*location(place)))

    async def list_contests(self, as_: Identity, org: OrgId) -> tuple[ContestId, ...]:
        self._state.record("list_contests", as_, org=org)
        self._state.check_up()
        self._state.org(org)
        return tuple(
            ContestRef(org, repo.name.removesuffix(f".{CONTEST}")).id
            for repo in self._readable(as_, org)
            if repo.name.endswith(f".{CONTEST}")
        )

    async def list_tasks(self, as_: Identity, contest: ContestId) -> tuple[TaskId, ...]:
        self._state.record("list_tasks", as_, contest=contest)
        self._state.check_up()
        parent = parse_contest(contest)
        found = []
        for repo in self._readable(as_, parent.org):
            parts = repo.name.split(".")
            if len(parts) == 3 and parts[0] == parent.contest and parts[2] == TASK:
                found.append(TaskRef(parent.org, parent.contest, parts[1]).id)
        return tuple(found)

    async def read_file(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId | None = None
    ) -> File:
        self._state.record("read_file", as_, place=place, path=path, at=at)
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_read(as_, repo)
        files = self._state.files_at(repo, at)
        if path not in files:
            raise NotFound(f"{path} is not in {place}")
        return File(
            path=path,
            content=files[path],
            token=token_of(files[path]),
            version=VersionId(at) if at is not None else _last_change(repo, path),
        )

    async def media_door(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId
    ) -> Door:
        self._state.record("media_door", as_, place=place, path=path, at=at)
        self._state.check_up()
        owner, name = location(place)
        address = f"/api/v1/repos/{owner}/{name}/media/{quote(path)}?ref={at}"
        self._doors[address] = (as_, place, path, at)
        return Door(path=address, authorization=f"fake {address}")

    async def fetch(self, door: Door) -> bytes:
        """What the proxy gets for a door `media_door` opened: the file's
        bytes at the version, an upload's as the bytes its pointer names,
        read as the person the door was opened for, as Forgejo checks it.
        """
        as_, place, path, at = self._doors[door.path]
        if door.authorization != f"fake {door.path}":
            raise Forbidden("not the credential this door was opened with")
        return await self.read_media(as_, place, path, at=at, max_size=2**63)

    async def read_media(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId, max_size: int
    ) -> bytes:
        self._state.record("read_media", as_, place=place, path=path, at=at)
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_read(as_, repo)
        files = self._state.files_at(repo, at)
        if path not in files:
            raise NotFound(f"{path} is not in {place}")
        content = files[path]
        if place.count("/") == TASK_DEPTH:
            # The object's bytes for a pointer the task holds, as Forgejo's
            # media endpoint gives them, and the file itself otherwise.
            content = self._uploads.resolve(repo_of(TaskPlace(TaskId(place))), content)
        if len(content) > max_size:
            raise Rejected(f"{path} is larger than {max_size} bytes")
        return content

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
        self._state.record(
            "write_file", as_, place=place, path=path, expected=expected, author=author
        )
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_write(as_, repo)
        if author is not None and not self._state.may_write(author, repo):
            raise Forbidden("You no longer have write access to this task at the forge.")
        _check(repo, {path: expected})
        return VersionId(
            self._state.commit(repo, {path: content}, message, self._author(as_, author))
        )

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
        self._state.record(
            "save_files",
            as_,
            place=place,
            paths=sorted(files),
            expected=dict(expected),
            author=author,
        )
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_write(as_, repo)
        if author is not None and not self._state.may_write(author, repo):
            raise Forbidden("You no longer have write access to this task at the forge.")
        _check(repo, {path: expected.get(path) for path in files})
        for path, content in files.items():
            if content is None and path not in repo.files:
                raise NotFound(f"{path} is not in {place}")
        return VersionId(self._state.commit(repo, files, message, self._author(as_, author)))

    def _author(self, as_: Identity, author: int | None) -> int | None:
        """Who a change is recorded as made by: `author` when the platform
        writes it for them, otherwise whoever makes it.
        """
        made_by = self._state.author(as_)
        return author if made_by is None and author is not None else made_by

    async def list_files(
        self, as_: Identity, place: ContentPlace, *, at: VersionId | None = None
    ) -> FileSet:
        self._state.record("list_files", as_, place=place, at=at)
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_read(as_, repo)
        files = self._state.files_at(repo, at)
        return FileSet(
            version=VersionId(at if at is not None else repo.head),
            tokens={path: token_of(content) for path, content in files.items()},
            sizes={path: len(content) for path, content in files.items()},
        )

    async def list_tree(
        self, as_: Identity, place: ContentPlace, path: str = ""
    ) -> tuple[TreeEntry, ...]:
        self._state.record("list_tree", as_, place=place, path=path)
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_read(as_, repo)
        prefix = f"{path.rstrip('/')}/" if path else ""
        seen: dict[str, TreeEntry] = {}
        for file_path in sorted(repo.files):
            if not file_path.startswith(prefix):
                continue
            rest = file_path[len(prefix) :]
            if "/" in rest:
                directory = prefix + rest.split("/", 1)[0]
                seen.setdefault(directory, TreeEntry(directory, EntryKind.DIRECTORY))
            else:
                seen[file_path] = TreeEntry(
                    file_path,
                    EntryKind.FILE,
                    len(repo.files[file_path]),
                    version=_last_change(repo, file_path),
                    token=token_of(repo.files[file_path]),
                )
        if path and not seen:
            raise NotFound(f"{path} is not in {place}")
        return tuple(seen.values())

    async def read_blobs(
        self, as_: Identity, place: ContentPlace, tokens: Collection[ConflictToken]
    ) -> Mapping[ConflictToken, bytes]:
        self._state.record("read_blobs", as_, place=place, tokens=sorted(tokens))
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_read(as_, repo)
        held = {
            token_of(content): content
            for files in (*repo.snapshots.values(), repo.files)
            for content in files.values()
        }
        return {token: held[token] for token in tokens if token in held}

    async def history(
        self, as_: Identity, place: ContentPlace, path: str | None = None
    ) -> tuple[Change, ...]:
        self._state.record("history", as_, place=place, path=path)
        self._state.check_up()
        repo = self._state.repo(*location(place))
        self._state.require_read(as_, repo)
        return tuple(
            replace(change, author=self._login_of(change.author_id))
            for change in reversed(repo.history)
            if path is None or path in repo.touched.get(change.version, set())
        )

    def _login_of(self, user_id: int | None) -> str | None:
        """An author's username as Forgejo's commits name it, from the account
        it has now, or none for an account it no longer has.
        """
        found = self._state.users.get(user_id) if user_id is not None else None
        return found.username if found is not None else None

    def _readable(self, as_: Identity, org: str) -> list[Repo]:
        user_id = self._state.author(as_)
        return sorted(
            (
                repo
                for (owner, _), repo in self._state.repos.items()
                if owner == org and (user_id is None or self._state.may_read(user_id, repo))
            ),
            key=lambda repo: repo.name,
        )


def _check(repo: Repo, expected: Mapping[str, ConflictToken | None]) -> None:
    """Refuse the write when any file has moved since it was read, or exists
    when it was expected not to.
    """
    for path, token in expected.items():
        current = repo.tokens.get(path)
        if token is None and current is not None:
            raise Conflict(f"{path} already exists")
        if token is not None and token != current:
            raise Conflict(f"{path} has changed since it was read")


def _last_change(repo: Repo, path: str) -> VersionId:
    """The latest version that changed `path`, as Forgejo names the commit
    a file was last changed in; the head for a file a test put in place
    without a change.
    """
    changed = (
        change.version
        for change in reversed(repo.history)
        if path in repo.touched.get(change.version, set())
    )
    return next(changed, VersionId(repo.head))


def _locked(repo: Repo) -> int:
    """How many of history kept and files the platform's alone `secure` put back."""
    put_back = (not repo.rewrites_refused) + (not repo.platform_only)
    repo.rewrites_refused = repo.platform_only = True
    return put_back


def _every_ref(repo: Repo) -> int:
    """How many of every branch, the default one among them, and every tag
    the platform's alone `secure` put back."""
    put_back = (not repo.every_branch_platform_only) + (EVERY_TAG not in repo.reserved)
    repo.every_branch_platform_only = repo.rewrites_refused = repo.platform_only = True
    repo.reserved.add(EVERY_TAG)
    return put_back


def _actions_on(repo: Repo) -> int:
    put_back = not repo.actions
    repo.actions = True
    return put_back

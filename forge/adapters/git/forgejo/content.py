"""The content area over Forgejo: contest and task repositories under their
org, made bare and then secured, read through the contents API as the
calling identity and written through it as the platform, with the organiser
who saved as the commit's author and committer. Securing a repository
protects its branches so only the platform's account may push or merge to
them and nobody may force-push: a contest's default branch, and a task's and
a workflow's every branch, with one `**` rule, and every tag of theirs
reserved for the platform account. A contest and a task also get the role
teams of the contest and, for a task, of the task itself. A task's Actions
are turned on; a workflow's stay off as the host makes a repository, since
a called workflow runs without them. Each is checked first and only what is
missing is made or put back.
Deleting one removes its own role teams and then the repository, and makes
the teams again when the repository stays.
"""

from collections.abc import Collection, Mapping

from forge.adapters.git.forgejo.repos import Repos
from forge.adapters.git.forgejo.teams import Teams
from forge.adapters.git.forgejo.users import Users
from forge.adapters.ids import (
    CONTEST,
    EVERY_TAG,
    TASK,
    ContestRef,
    TaskRef,
    location,
    parse_contest,
    parse_task,
    parse_workflow,
)
from forge.domain.content import Change, ConflictToken, File, Files, FileSet, TreeEntry
from forge.domain.errors import Forbidden, PortError
from forge.domain.identity import PLATFORM, Identity, User
from forge.domain.ids import ContestId, OrgId, TaskId, VersionId
from forge.domain.roles import Scope
from forge.domain.uploads import Door
from forge.port.content import ContentPlace
from forge.port.uploads import WorkflowPlace

EVERY_BRANCH = "**"
"""Forgejo globs branch rules with `/` as separator, so `*` misses `x/y` (P30)."""


class ForgejoContent:
    def __init__(self, repos: Repos, teams: Teams, users: Users) -> None:
        self._repos = repos
        self._teams = teams
        self._users = users

    async def create_contest(self, org: OrgId, key: str, files: Files) -> ContestId:
        ref = ContestRef(org, key)
        await self._repos.create(PLATFORM, org, ref.repo, files, private=True)
        return ref.id

    async def create_task(self, contest: ContestId, key: str, files: Files) -> TaskId:
        parent = parse_contest(contest)
        ref = TaskRef(parent.org, parent.contest, key)
        await self._repos.create(PLATFORM, parent.org, ref.repo, files, private=True)
        return ref.id

    async def secure(self, place: ContentPlace | WorkflowPlace) -> int:
        if isinstance(place, WorkflowPlace):
            ref = parse_workflow(place.workflow)
            return await self._lock(ref.owner, ref.repo)
        owner, name = location(place)
        scope = _scope(place)
        put_back = await self._teams.attach_scope(scope, name)
        if scope.task is None:
            return put_back + await self._repos.protect_branch(owner, name, platform_only=True)
        return put_back + await self._lock(owner, name) + await self._repos.actions_on(owner, name)

    async def _lock(self, owner: str, name: str) -> int:
        """Every branch and every tag the platform's alone."""
        return await self._repos.protect_branch(
            owner, name, platform_only=True, rule=EVERY_BRANCH
        ) + await self._repos.reserve_versions(owner, name, EVERY_TAG)

    async def delete_place(self, place: ContentPlace) -> None:
        """The place's own role teams first, the reverse of the order they
        were made in, then its repository, which takes its protections and
        its attachment to the teams of the contest above it. When the
        repository is not deleted, its teams are made again with the members
        they had, so a removal that fails gives the place back with its role
        holders.
        """
        owner, name = location(place)
        scope = _scope(place)
        held = await self._teams.scope_members(scope)
        await self._teams.delete_scope(scope)
        try:
            await self._repos.delete(owner, name)
        except PortError:
            await self._teams.restore_scope(scope, name, held)
            raise

    async def exists(self, place: ContentPlace) -> bool:
        return await self._repos.exists(*location(place))

    async def may_write(self, place: ContentPlace, user_id: int) -> bool:
        return await self._may_write(place, await self._users.find(user_id))

    async def _may_write(self, place: ContentPlace, user: User) -> bool:
        owner, name = location(place)
        return await self._repos.permission_of(owner, name, user.username) in {
            "write",
            "admin",
            "owner",
        }

    async def list_contests(self, as_: Identity, org: OrgId) -> tuple[ContestId, ...]:
        names = sorted(
            str(repo["name"]) for repo in await self._repos.named_with(org, f".{CONTEST}", as_)
        )
        return tuple(
            ContestRef(org, name.removesuffix(f".{CONTEST}")).id
            for name in names
            if name.endswith(f".{CONTEST}") and name.count(".") == 1
        )

    async def list_tasks(self, as_: Identity, contest: ContestId) -> tuple[TaskId, ...]:
        parent = parse_contest(contest)
        found = []
        repos = await self._repos.named_with(parent.org, f".{TASK}", as_)
        for repo in sorted(str(repo["name"]) for repo in repos):
            parts = repo.split(".")
            if len(parts) == 3 and parts[0] == parent.contest and parts[2] == TASK:
                found.append(TaskRef(parent.org, parent.contest, parts[1]).id)
        return tuple(found)

    async def read_file(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId | None = None
    ) -> File:
        owner, name = location(place)
        return await self._repos.read_file(as_, owner, name, path, at=at)

    async def read_media(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId, max_size: int
    ) -> bytes:
        owner, name = location(place)
        return await self._repos.read_raw(as_, owner, name, path, at=at, max_size=max_size)

    async def media_door(
        self, as_: Identity, place: ContentPlace, path: str, *, at: VersionId
    ) -> Door:
        owner, name = location(place)
        return await self._repos.media_door(as_, owner, name, path, at=at)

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
        owner, name = location(place)
        return await self._repos.write_file(
            as_,
            owner,
            name,
            path,
            content,
            message=message,
            expected=expected,
            author=await self._author(place, author),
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
        owner, name = location(place)
        return await self._repos.commit_files(
            as_,
            owner,
            name,
            files,
            expected=expected,
            message=message,
            author=await self._author(place, author),
        )

    async def _author(self, place: ContentPlace, user_id: int | None) -> User | None:
        """The person a change the platform writes names as its author, read
        as the platform. Check their current permission at this boundary so
        every write naming an author gets the same check, with one user lookup.
        """
        if user_id is None:
            return None
        user = await self._users.find(user_id)
        if not await self._may_write(place, user):
            raise Forbidden("You no longer have write access to this task at the forge.")
        return user

    async def list_files(
        self, as_: Identity, place: ContentPlace, *, at: VersionId | None = None
    ) -> FileSet:
        owner, name = location(place)
        return await self._repos.file_set(as_, owner, name, at)

    async def list_tree(
        self, as_: Identity, place: ContentPlace, path: str = ""
    ) -> tuple[TreeEntry, ...]:
        owner, name = location(place)
        return await self._repos.tree(as_, owner, name, path)

    async def read_blobs(
        self, as_: Identity, place: ContentPlace, tokens: Collection[ConflictToken]
    ) -> Mapping[ConflictToken, bytes]:
        owner, name = location(place)
        return await self._repos.blobs(as_, owner, name, tokens)

    async def history(
        self, as_: Identity, place: ContentPlace, path: str | None = None
    ) -> tuple[Change, ...]:
        owner, name = location(place)
        return await self._repos.history(as_, owner, name, path)


def _scope(place: ContentPlace) -> Scope:
    if place.count("/") == 1:
        contest = parse_contest(ContestId(place))
        return Scope(contest.org, contest.contest)
    task = parse_task(TaskId(place))
    return Scope(task.org, task.contest, task.task)

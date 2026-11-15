"""The workflow and primitive areas in memory."""

from collections.abc import Mapping
from urllib.parse import quote

from forge.adapters.git.fake.state import Repo, State, token_of
from forge.adapters.git.fake.uploads import FakeUploads
from forge.adapters.ids import (
    PLATFORM_ORG,
    PRIMITIVE,
    PROTECTED_PREFIXES,
    WORKFLOW,
    WorkflowRef,
    parse_workflow,
    primitive_repo,
)
from forge.domain.content import ConflictToken, File, Files, FileSet, WrittenEdit
from forge.domain.errors import Conflict, Forbidden, NotFound, Rejected
from forge.domain.identity import PLATFORM, Identity
from forge.domain.ids import PrimitiveId, VersionId, WorkflowId
from forge.domain.roles import Role, Scope
from forge.domain.uploads import Door
from forge.domain.workflows import Primitive, Workflow

DECLARATION = "primitive.yaml"


class FakeWorkflows:
    def __init__(self, state: State, uploads: FakeUploads) -> None:
        self._state = state
        self._uploads = uploads
        self._doors: dict[str, tuple[Identity, WorkflowId, VersionId, str]] = {}

    async def require_workflow_write(self, as_: Identity, workflow: WorkflowId) -> None:
        self._state.record("require_workflow_write", as_, workflow=workflow)
        self._state.check_up()
        self._state.require_write(as_, self._repo(workflow), code=False)

    async def all_workflows(self) -> tuple[Workflow, ...]:
        self._state.record("all_workflows", PLATFORM)
        self._state.check_up()
        return tuple(
            _workflow(repo) for repo in self._state.repos.values() if repo.marked == WORKFLOW
        )

    async def search_workflows(
        self,
        as_: Identity,
        *,
        q: str,
        scope: str | None,
        page: int,
        limit: int,
        org: str | None = None,
    ) -> tuple[tuple[Workflow, ...], int | None]:
        self._state.record(
            "search_workflows", as_, q=q, scope=scope, page=page, limit=limit, org=org
        )
        self._state.check_up()
        user_id = self._state.author(as_)
        username = self._state.username(user_id) if user_id is not None else None
        orgs = {
            name
            for name in self._state.orgs
            if user_id is None
            or any(user_id in members for members in self._state.orgs[name].roles.values())
        }
        if org is not None:
            orgs &= {org}
        candidates = [
            repo
            for repo in self._state.repos.values()
            if (user_id is None or self._state.may_read(user_id, repo))
            and (scope != "mine" or repo.owner == username)
            and (scope != "orgs" or repo.owner in orgs)
        ]
        if q:
            candidates = [
                repo
                for repo in candidates
                if q.lower() in f"{repo.name} {repo.description}".lower()
            ]
        else:
            candidates = [repo for repo in candidates if repo.marked == WORKFLOW]
        candidates.sort(
            key=lambda repo: (
                repo.history[-1].at if repo.history else self._state.clock.now(),
                repo.id,
            ),
            reverse=True,
        )
        groups = (
            [
                [repo for repo in candidates if repo.owner == owner]
                for owner in self._state.orgs
                if owner in orgs
            ]
            if scope == "orgs"
            else [candidates]
        )
        per_owner = max(1, limit // len(groups)) if groups else limit
        offset = (page - 1) * per_owner
        batch = [repo for group in groups for repo in group[offset : offset + per_owner]]
        return tuple(_workflow(repo) for repo in batch if repo.marked == WORKFLOW), (
            page + 1 if any(offset + per_owner < len(group) for group in groups) else None
        )

    async def set_workflow_description(self, workflow: WorkflowId, description: str) -> None:
        self._state.record("set_workflow_description", PLATFORM, workflow=workflow)
        self._state.check_up()
        self._repo(workflow).description = description

    async def create_workflow(
        self, as_: Identity, owner: str, name: str, files: Files
    ) -> WorkflowId:
        """Made as the platform in the owner's name, as Forgejo does: a
        person's own they own, and an org's the org's roles reach. The files
        are written as the platform with `as_` as their author.
        """
        self._state.record("create_workflow", as_, owner=owner, name=name)
        ref = WorkflowRef(owner, name)
        scope = Scope(owner) if owner in self._state.orgs else None
        try:
            repo = self._state.create_repo(
                PLATFORM, owner, ref.repo, {}, scope=scope, marked=WORKFLOW
            )
        except Conflict:
            # One of the name without the mark is a create that stopped before
            # the end, which Forgejo's create finishes.
            existing = self._state.repo(owner, ref.repo)
            if existing.marked is None:
                existing.marked = WORKFLOW
            raise
        repo.private = False
        if files:
            self._state.commit(repo, files, "Create", self._state.author(as_))
        return ref.id

    async def create_workflow_version(
        self, as_: Identity, workflow: WorkflowId, version: str, at: VersionId | None = None
    ) -> None:
        self._state.record(
            "create_workflow_version", as_, workflow=workflow, version=version, at=at
        )
        if version.startswith(PROTECTED_PREFIXES):
            raise Forbidden(f"{version} is reserved for protected versions")
        repo = self._repo(workflow)
        self._author(as_, repo)
        if at is not None and at not in repo.snapshots:
            raise NotFound(f"{workflow} has no commit {at}")
        self._state.create_version(PLATFORM, repo, version, at=at)

    async def read_workflow_draft(
        self, as_: Identity, workflow: WorkflowId, path: str
    ) -> tuple[VersionId, File]:
        self._state.record("read_workflow_draft", as_, workflow=workflow, path=path)
        self._state.check_up()
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        if path not in repo.files:
            raise NotFound(f"{path} is not in {workflow}")
        content = repo.files[path]
        return VersionId(repo.head), File(path=path, content=content, token=repo.tokens[path])

    async def workflow_files(self, as_: Identity, workflow: WorkflowId, at: VersionId) -> FileSet:
        self._state.record("workflow_files", as_, workflow=workflow, at=at)
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        files = self._state.files_at(repo, at)
        return FileSet(
            version=at,
            tokens={path: token_of(content) for path, content in files.items()},
            sizes={path: len(content) for path, content in files.items()},
        )

    async def workflow_version(
        self, as_: Identity, workflow: WorkflowId, version: str
    ) -> VersionId:
        self._state.record("workflow_version", as_, workflow=workflow, version=version)
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        if version not in repo.versions:
            raise NotFound(f"{workflow} has no version {version}")
        return VersionId(repo.versions[version])

    async def versions_at(
        self, as_: Identity, workflow: WorkflowId, at: VersionId
    ) -> tuple[str, ...]:
        self._state.record("versions_at", as_, workflow=workflow, at=at)
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        return tuple(name for name, sha in repo.versions.items() if sha == at)

    async def read_workflow_at(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str
    ) -> File:
        self._state.record("read_workflow_at", as_, workflow=workflow, at=at, path=path)
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        files = self._state.files_at(repo, at)
        if path not in files:
            raise NotFound(f"{path} at {at} is not in {workflow}")
        return File(path=path, content=files[path], token=token_of(files[path]))

    async def write_workflow_file(
        self,
        as_: Identity,
        workflow: WorkflowId,
        path: str,
        content: bytes,
        *,
        expected: ConflictToken | None,
        message: str,
    ) -> File:
        self._state.record("write_workflow_file", as_, workflow=workflow, path=path)
        self._state.check_up()
        repo = self._repo(workflow)
        author = self._author(as_, repo)
        if repo.tokens.get(path) != expected:
            raise Conflict(f"{path} in {workflow} has changed since it was read")
        self._state.commit(repo, {path: content}, message, author)
        return File(path=path, content=content, token=repo.tokens[path])

    async def write_workflow_files(
        self,
        as_: Identity,
        workflow: WorkflowId,
        changes: Mapping[str, WrittenEdit],
        *,
        message: str,
    ) -> VersionId:
        self._state.record("write_workflow_files", as_, workflow=workflow)
        self._state.check_up()
        repo = self._repo(workflow)
        author = self._author(as_, repo)
        for path, edit in changes.items():
            if repo.tokens.get(path) != edit.token:
                raise Conflict(f"{path} in {workflow} has changed since it was read")
        return VersionId(
            self._state.commit(
                repo, {path: edit.content for path, edit in changes.items()}, message, author
            )
        )

    async def read_workflow_media(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str, *, max_size: int
    ) -> bytes:
        self._state.record(
            "read_workflow_media", as_, workflow=workflow, at=at, path=path, max_size=max_size
        )
        file = await self.read_workflow_at(as_, workflow, at, path)
        ref = parse_workflow(workflow)
        content = self._uploads.resolve(f"{ref.owner}/{ref.repo}", file.content)
        if len(content) > max_size:
            raise Rejected(f"{path} is larger than {max_size} bytes")
        return content

    async def read_workflow_media_prefix(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str, *, size: int
    ) -> bytes:
        self._state.record(
            "read_workflow_media_prefix", as_, workflow=workflow, at=at, path=path, size=size
        )
        file = await self.read_workflow_at(as_, workflow, at, path)
        ref = parse_workflow(workflow)
        return self._uploads.resolve(f"{ref.owner}/{ref.repo}", file.content)[:size]

    async def workflow_media_door(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str
    ) -> Door:
        self._state.record("workflow_media_door", as_, workflow=workflow, at=at, path=path)
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        ref = parse_workflow(workflow)
        address = f"/api/v1/repos/{ref.owner}/{ref.repo}/media/{quote(path)}?ref={at}"
        self._doors[address] = (as_, workflow, at, path)
        return Door(path=address, authorization=f"fake {address}")

    async def fetch(self, door: Door) -> bytes:
        """What the proxy gets for a door `workflow_media_door` opened: the
        file's bytes at the commit, an upload's as the bytes its pointer
        names, read as the person the door was opened for, as Forgejo checks it.
        """
        as_, workflow, at, path = self._doors[door.path]
        if door.authorization != f"fake {door.path}":
            raise Forbidden("not the credential this door was opened with")
        return await self.read_workflow_media(as_, workflow, at, path, max_size=2**63)

    async def read_workflow_file(
        self, as_: Identity, workflow: WorkflowId, version: str, path: str
    ) -> File:
        self._state.record("read_workflow_file", as_, workflow=workflow, version=version, path=path)
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        files = self._state.version_files(repo, version) if version in repo.versions else {}
        if path not in files:
            raise NotFound(f"{path} at {version} is not in {workflow}")
        return File(path=path, content=files[path], token=token_of(files[path]))

    async def search_public_workflows(self, query: str) -> tuple[Workflow, ...]:
        self._state.record("search_public_workflows", PLATFORM, query=query)
        return tuple(
            _workflow(repo)
            for repo in self._state.repos.values()
            if repo.marked == WORKFLOW and query in repo.name
        )

    async def star_workflow(self, as_: Identity, workflow: WorkflowId) -> None:
        self._state.record("star_workflow", as_, workflow=workflow)
        repo = self._repo(workflow)
        self._state.require_read(as_, repo)
        author = self._state.author(as_)
        if author is not None:
            repo.stars.add(author)

    async def copy_workflow(
        self, as_: Identity, source: WorkflowId, version: str, owner: str, name: str
    ) -> WorkflowId:
        self._state.record(
            "copy_workflow", as_, source=source, version=version, owner=owner, name=name
        )
        origin = self._repo(source)
        self._state.require_read(as_, origin)
        files = dict(self._state.version_files(origin, version))
        return await self.create_workflow(as_, owner, name, files)

    async def workflows_owned_by(self, user_id: int) -> tuple[Workflow, ...]:
        self._state.record("workflows_owned_by", PLATFORM, user_id=user_id)
        username = self._state.username(user_id)
        return tuple(
            _workflow(repo)
            for repo in self._state.repos.values()
            if repo.marked == WORKFLOW and repo.owner == username
        )

    async def describe_workflow(self, as_: Identity, workflow: WorkflowId) -> Workflow:
        self._state.record("describe_workflow", as_, workflow=workflow)
        self._state.check_up()
        repo = self._repo(workflow)
        try:
            self._state.require_read(as_, repo)
        except Forbidden:
            raise NotFound(f"no workflow {workflow}") from None
        return _workflow(repo)

    async def workflows_readable_by(self, as_: Identity) -> tuple[Workflow, ...]:
        self._state.record("workflows_readable_by", as_)
        self._state.check_up()
        user_id = self._state.author(as_)

        def reached(repo: Repo) -> bool:
            # The person's own and their orgs'; anyone else's is the
            # marketplace's.
            if user_id is None:
                return True
            return repo.owner.lower() == self._state.username(user_id).lower() or self._state.holds(
                user_id, repo, Role.OBSERVER
            )

        return tuple(
            _workflow(repo)
            for repo in self._state.repos.values()
            if repo.marked == WORKFLOW and reached(repo)
        )

    async def workflow_key(self, workflow: WorkflowId) -> str:
        self._state.record("workflow_key", PLATFORM, workflow=workflow)
        self._state.check_up()
        return str(self._repo(workflow).id)

    def _author(self, as_: Identity, repo: Repo) -> int | None:
        """`as_` as the author of a change the platform writes for them, once
        they may write the workflow; none for the platform.
        """
        self._state.require_write(as_, repo, code=False)
        return self._state.author(as_)

    def _repo(self, workflow: WorkflowId) -> Repo:
        """The workflow's repository, which carries the workflow mark;
        `NotFound` for one that does not.
        """
        ref = parse_workflow(workflow)
        repo = self._state.repo(ref.owner, ref.repo)
        if repo.marked != WORKFLOW:
            raise NotFound(f"{workflow} is not a workflow")
        return repo


class FakePrimitives:
    def __init__(self, state: State) -> None:
        self._state = state

    def add(self, name: str, versions: Mapping[str, bytes]) -> None:
        """Seed a primitive the way bootstrap does, one declaration per
        version, beside the versions it holds already.
        """
        try:
            repo = self._state.create_repo(
                PLATFORM, PLATFORM_ORG, primitive_repo(PrimitiveId(name)), {}, marked=PRIMITIVE
            )
        except Conflict:
            repo = self._state.repo(PLATFORM_ORG, primitive_repo(PrimitiveId(name)))
        repo.private = False
        for version, declaration in versions.items():
            self._state.commit(repo, {DECLARATION: declaration}, version, None)
            self._state.create_version(PLATFORM, repo, version)

    async def list_primitives(self) -> tuple[Primitive, ...]:
        self._state.record("list_primitives", PLATFORM)
        return tuple(
            Primitive(
                id=PrimitiveId(repo.name.removesuffix(f".{PRIMITIVE}")),
                name=repo.name.removesuffix(f".{PRIMITIVE}"),
                versions=tuple(repo.versions),
            )
            for repo in self._state.repos.values()
            if repo.marked == PRIMITIVE
        )

    async def read_declaration(self, as_: Identity, primitive: PrimitiveId, version: str) -> bytes:
        self._state.record("read_declaration", as_, primitive=primitive, version=version)
        self._state.check_up()
        repo = self._state.repo(PLATFORM_ORG, primitive_repo(primitive))
        self._state.require_read(as_, repo)
        files = self._state.version_files(repo, version) if version in repo.versions else {}
        if DECLARATION not in files:
            raise NotFound(f"{primitive} has no declaration at {version}")
        return files[DECLARATION]


def _workflow(repo: Repo) -> Workflow:
    name = repo.name.removesuffix(f".{WORKFLOW}")
    return Workflow(
        id=WorkflowRef(repo.owner, name).id,
        key=str(repo.id),
        owner=repo.owner,
        name=name,
        stars=len(repo.stars),
        versions=tuple(repo.versions),
        description=repo.description,
    )

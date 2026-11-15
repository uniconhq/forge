"""The workflow area over Forgejo. A workflow is a public repository carrying
the workflow topic. A version is a tag, and a copy is a new repository made
from the source tree at a version.

Only the platform may create a repository at the forge, so the platform
makes the workflow's: under the person's own name through the administrator's
endpoint, which leaves them its owner, or in the org, where the org's three
role teams already cover every repository, admin and manager with `write`
and observer with `read`. The platform sets the mark, and `ForgejoContent`'s
`secure` locks it. Its files and versions are written by the platform once
the forge has said, to the person's own credential, that they may write the
workflow, with the person named as each commit's author.
"""

from collections.abc import Mapping
from typing import Any

from forge.adapters.git.forgejo.repos import DEFAULT_BRANCH, Repos
from forge.adapters.git.forgejo.users import Users
from forge.adapters.ids import (
    PROTECTED_PREFIXES,
    WORKFLOW,
    WorkflowRef,
    parse_workflow,
)
from forge.domain.content import ConflictToken, File, Files, FileSet, WrittenEdit
from forge.domain.errors import Conflict, Forbidden, NotFound
from forge.domain.identity import PLATFORM, AsUser, Identity, Platform, User
from forge.domain.ids import VersionId, WorkflowId, is_commit
from forge.domain.uploads import Door
from forge.domain.workflows import Workflow

WORKFLOW_TOPIC = "unicon-workflow"


class ForgejoWorkflows:
    def __init__(self, repos: Repos, users: Users) -> None:
        self._repos = repos
        self._users = users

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
        filters: list[dict[str, Any]] = [{}]
        if scope == "mine":
            filters = [{"uid": int((await self._users.me(as_))["id"]), "exclusive": "true"}]
        elif scope == "orgs":
            orgs = await self._users.orgs_of(as_)
            if org is not None:
                orgs = [
                    entry
                    for entry in orgs
                    if str(entry["username"]).lower() == org.lower()
                    or str(entry.get("name", "")).lower() == org.lower()
                ]
            filters = [{"uid": int(entry["id"]), "exclusive": "true"} for entry in orgs]
        if not filters:
            return (), None
        per_owner = max(1, limit // len(filters))
        found: dict[str, Workflow] = {}
        more = False
        for selected in filters:
            records, following = await self._repos.search_page(
                as_,
                query=q or WORKFLOW_TOPIC,
                page=page,
                limit=per_owner,
                **selected,
                **({"topic": "true", "sort": "updated", "order": "desc"} if not q else {}),
            )
            more |= following
            for record in records:
                if _is_workflow(record):
                    workflow = await self._workflow(record)
                    found[str(workflow.id)] = workflow
        return tuple(found.values()), page + 1 if more else None

    async def set_workflow_description(self, workflow: WorkflowId, description: str) -> None:
        ref = parse_workflow(workflow)
        await self._repos.set_description(ref.owner, ref.repo, description)

    async def workflow_key(self, workflow: WorkflowId) -> str:
        ref = parse_workflow(workflow)
        return str((await self._repos.record(ref.owner, ref.repo))["id"])

    async def all_workflows(self) -> tuple[Workflow, ...]:
        return tuple(
            [
                await self._workflow(repo)
                for repo in await self._repos.marked(WORKFLOW_TOPIC)
                if _is_workflow(repo)
            ]
        )

    async def require_workflow_write(self, as_: Identity, workflow: WorkflowId) -> None:
        await self._require_writer(as_, parse_workflow(workflow))

    async def create_workflow(
        self, as_: Identity, owner: str, name: str, files: Files
    ) -> WorkflowId:
        ref = WorkflowRef(owner, name)
        author = await self._users.find(as_.user_id) if isinstance(as_, AsUser) else None
        try:
            await self._repos.create(
                PLATFORM, ref.owner, ref.repo, files, private=False, author=author
            )
        except Conflict:
            # Only the platform makes repositories, so one of the name without
            # the mark is a create that stopped before the end: it is finished,
            # so the name it holds opens as the workflow it was to be.
            if not _is_workflow(await self._repos.record(ref.owner, ref.repo)):
                await self._repos.mark(ref.owner, ref.repo, WORKFLOW_TOPIC)
            raise
        await self._repos.mark(ref.owner, ref.repo, WORKFLOW_TOPIC)
        return ref.id

    async def create_workflow_version(
        self, as_: Identity, workflow: WorkflowId, version: str, at: VersionId | None = None
    ) -> None:
        if version.startswith(PROTECTED_PREFIXES):
            raise Forbidden(f"{version} is reserved for protected versions")
        ref = parse_workflow(workflow)
        await self._require_writer(as_, ref)
        await self._repos.create_version(
            PLATFORM, ref.owner, ref.repo, version, str(at) if at is not None else DEFAULT_BRANCH
        )

    async def read_workflow_draft(
        self, as_: Identity, workflow: WorkflowId, path: str
    ) -> tuple[VersionId, File]:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        head = await self._repos.head(as_, ref.owner, ref.repo)
        return VersionId(head), await self._repos.read_file(as_, ref.owner, ref.repo, path, at=head)

    async def workflow_files(self, as_: Identity, workflow: WorkflowId, at: VersionId) -> FileSet:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        _require_commit(at)
        return await self._repos.file_set(as_, ref.owner, ref.repo, str(at), links=False)

    async def workflow_version(
        self, as_: Identity, workflow: WorkflowId, version: str
    ) -> VersionId:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        return VersionId(await self._repos.require_version(as_, ref.owner, ref.repo, version))

    async def versions_at(
        self, as_: Identity, workflow: WorkflowId, at: VersionId
    ) -> tuple[str, ...]:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        tags = await self._repos.tags(as_, ref.owner, ref.repo)
        return tuple(str(tag["name"]) for tag in tags if tag["commit"]["sha"] == str(at))

    async def read_workflow_at(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str
    ) -> File:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        _require_commit(at)
        return await self._repos.read_file(as_, ref.owner, ref.repo, path, at=str(at))

    async def workflow_media_door(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str
    ) -> Door:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        _require_commit(at)
        return await self._repos.media_door(as_, ref.owner, ref.repo, path, at=str(at))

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
        ref = parse_workflow(workflow)
        version = await self._repos.commit_files(
            PLATFORM,
            ref.owner,
            ref.repo,
            {path: content},
            expected={path: expected},
            message=message,
            author=await self._author(as_, ref),
        )
        return await self._repos.read_file(as_, ref.owner, ref.repo, path, at=str(version))

    async def write_workflow_files(
        self,
        as_: Identity,
        workflow: WorkflowId,
        changes: Mapping[str, WrittenEdit],
        *,
        message: str,
    ) -> VersionId:
        ref = parse_workflow(workflow)
        return await self._repos.commit_files(
            PLATFORM,
            ref.owner,
            ref.repo,
            {path: edit.content for path, edit in changes.items()},
            expected={path: edit.token for path, edit in changes.items()},
            message=message,
            author=await self._author(as_, ref),
        )

    async def read_workflow_media(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str, *, max_size: int
    ) -> bytes:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        _require_commit(at)
        return await self._repos.read_raw(
            as_, ref.owner, ref.repo, path, at=str(at), max_size=max_size
        )

    async def read_workflow_media_prefix(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str, *, size: int
    ) -> bytes:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        _require_commit(at)
        return await self._repos.read_raw_prefix(
            as_, ref.owner, ref.repo, path, at=str(at), size=size
        )

    async def read_workflow_file(
        self, as_: Identity, workflow: WorkflowId, version: str, path: str
    ) -> File:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        at = await self._repos.require_version(as_, ref.owner, ref.repo, version)
        return await self._repos.read_file(as_, ref.owner, ref.repo, path, at=at)

    async def search_public_workflows(self, query: str) -> tuple[Workflow, ...]:
        found = await self._repos.marked(WORKFLOW_TOPIC)
        public = [repo for repo in found if _is_workflow(repo) and query in str(repo["name"])]
        return tuple([await self._workflow(repo) for repo in public])

    async def star_workflow(self, as_: Identity, workflow: WorkflowId) -> None:
        ref = parse_workflow(workflow)
        await self._require_mark(as_, ref)
        await self._repos.star(as_, ref.owner, ref.repo)

    async def copy_workflow(
        self, as_: Identity, source: WorkflowId, version: str, owner: str, name: str
    ) -> WorkflowId:
        origin = parse_workflow(source)
        await self._require_mark(as_, origin)
        at = await self._repos.require_version(as_, origin.owner, origin.repo, version)
        files = await self._repos.files_at(as_, origin.owner, origin.repo, at)
        return await self.create_workflow(as_, owner, name, files)

    async def describe_workflow(self, as_: Identity, workflow: WorkflowId) -> Workflow:
        ref = parse_workflow(workflow)
        return await self._workflow(await self._require_mark(as_, ref))

    async def workflows_readable_by(self, as_: Identity) -> tuple[Workflow, ...]:
        """Found by the mark, so the cost follows the workflows, not every
        repository `as_` reaches: those of `as_` and of each org they belong
        to.
        """
        found: list[dict[str, Any]] = []
        for owner_id in await self._owners_of(as_):
            found.extend(
                await self._repos.marked(WORKFLOW_TOPIC, as_, uid=owner_id, exclusive="true")
            )
        seen: set[str] = set()
        workflows: list[Workflow] = []
        for repo in found:
            key = str(repo["full_name"])
            if key in seen or not _is_workflow(repo):
                continue
            seen.add(key)
            workflows.append(await self._workflow(repo))
        return tuple(workflows)

    async def _owners_of(self, as_: Identity) -> list[int]:
        """The forge's numbers for `as_` and each org they belong to."""
        me = await self._users.me(as_)
        orgs = await self._users.orgs_of(as_)
        return [int(me["id"]), *(int(org["id"]) for org in orgs)]

    async def _require_mark(self, as_: Identity, ref: WorkflowRef) -> dict[str, Any]:
        """The workflow's repository as `as_` sees it; `NotFound` for one they
        may not read or one without the workflow mark, alike.
        """
        record = await self._repos.seen_by(as_, ref.owner, ref.repo)
        if not _is_workflow(record):
            raise NotFound(f"{ref.owner}/{ref.repo} is not a workflow")
        return record

    async def _require_writer(self, as_: Identity, ref: WorkflowRef) -> None:
        """Refuse as `Forbidden` unless the forge says, to `as_`'s own
        credential, that they may write the workflow, for a change the
        platform then makes in their name; `NotFound` as `_require_mark`.
        """
        record = await self._require_mark(as_, ref)
        if not isinstance(as_, Platform) and not (record.get("permissions") or {}).get("push"):
            raise Forbidden(f"the caller may not change {ref.owner}/{ref.repo}")

    async def _author(self, as_: Identity, ref: WorkflowRef) -> User | None:
        """`as_` as the author of a change the platform writes for them, once
        `_require_writer` lets them; none for the platform.
        """
        await self._require_writer(as_, ref)
        return await self._users.find(as_.user_id) if isinstance(as_, AsUser) else None

    async def workflows_owned_by(self, user_id: int) -> tuple[Workflow, ...]:
        username = await self._users.username_of(user_id)
        owned = [repo for repo in await self._repos.owned_by(username) if _is_workflow(repo)]
        return tuple([await self._workflow(repo) for repo in owned])

    async def _workflow(self, repo: dict[str, Any]) -> Workflow:
        owner = str(repo["owner"]["login"])
        name = str(repo["name"]).removesuffix(f".{WORKFLOW}")
        return Workflow(
            id=WorkflowRef(owner, name).id,
            key=str(repo["id"]),
            owner=owner,
            name=name,
            stars=int(repo.get("stars_count") or 0),
            versions=tuple(await self._repos.versions(PLATFORM, owner, str(repo["name"]))),
            description=str(repo.get("description") or ""),
        )


def _require_commit(at: VersionId) -> None:
    """`NotFound` for anything but a commit's id: Forgejo would read a tag's
    or a branch's name too, which can move, where the caller pins a commit.
    """
    if not is_commit(str(at)):
        raise NotFound(f"{at} is not a commit")


def _is_workflow(repo: dict[str, Any]) -> bool:
    """Whether a repository is a workflow: named as one and carrying the
    workflow mark, which a create sets last, so one a create left unmarked
    is not one until a create of its name finishes it.
    """
    marked = WORKFLOW_TOPIC in (repo.get("topics") or [])
    return marked and str(repo["name"]).endswith(f".{WORKFLOW}")

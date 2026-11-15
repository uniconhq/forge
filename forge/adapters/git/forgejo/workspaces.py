"""The workspace area over Forgejo. A workspace is a desk repository plus one
submission repository per task. The desk is attached to the contest's role
teams. A submission repository is attached to those and to its task's, so
the task's organisers can read it. The members are collaborators: read on
the desk, write on a submission repository, since a submit is recorded
there as the contestant. Each is
made on its own, and every part of making one checks before it acts, so a
try that stopped halfway is finished by the next. Anyone on one who is not
a member of the entrant now is taken off first, and the members are given
their access last, so a repository whose members all hold it is finished.
Making a desk again costs two calls, the repository and who is on it, and
two a member: their name, and what they may do there. A submission
repository also gets its task's teams attached. A submission and a
publication are tags under a reserved prefix that only the platform account
may create, each pointing at the exact commit the files went in with, or
for a submission holding pointers, the commit listing them just after. A
publication is an annotated tag whose message is its note.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from forge.adapters.git.forgejo.repos import Repos
from forge.adapters.git.forgejo.teams import Teams
from forge.adapters.git.forgejo.users import Users
from forge.adapters.ids import (
    PUBLISHED_PREFIX,
    SUBMISSION_PREFIX,
    WorkspaceRef,
    parse_contest,
    parse_submission,
    parse_task,
    parse_workspace,
    publication_id,
    submission_id,
)
from forge.domain.content import Files
from forge.domain.errors import Conflict, NotFound
from forge.domain.identity import PLATFORM, Identity
from forge.domain.ids import (
    ContestId,
    PublicationId,
    SubmissionId,
    TaskId,
    VersionId,
    WorkspaceId,
)
from forge.domain.names import WorkspaceOwner
from forge.domain.publication_record import Publication, read_note
from forge.domain.roles import Scope
from forge.domain.submissions import Submitted, write_note
from forge.domain.submissions import read_note as read_submission_note
from forge.domain.uploads import ATTRIBUTES_FILE, Door, attributes_text, upload_info

WRITE = "write"
READ = "read"
SUBMIT_MESSAGE = "Submit"
ATTRIBUTES_MESSAGE = "List the large files"
NUMBERING_ATTEMPTS = 3


class ForgejoWorkspaces:
    def __init__(self, repos: Repos, users: Users, teams: Teams) -> None:
        self._repos = repos
        self._users = users
        self._teams = teams

    async def open_workspace(
        self, contest: ContestId, owner: WorkspaceOwner, member_ids: Sequence[int]
    ) -> WorkspaceId:
        ref = _ref(contest, owner)
        await self._open(ref, ref.desk_repo, member_ids, permission=READ)
        return ref.id

    def workspace_of(self, contest: ContestId, owner: WorkspaceOwner) -> WorkspaceId:
        return _ref(contest, owner).id

    def owner_of(self, workspace: WorkspaceId) -> WorkspaceOwner:
        return parse_workspace(workspace).owner

    def contest_of(self, workspace: WorkspaceId) -> ContestId:
        found = parse_workspace(workspace)
        return ContestId(f"{found.org}/{found.contest}")

    async def open_submission_place(
        self, workspace: WorkspaceId, task: TaskId, member_ids: Sequence[int]
    ) -> None:
        ref = parse_workspace(workspace)
        task_ref = parse_task(task)
        if (task_ref.org, task_ref.contest) != (ref.org, ref.contest):
            raise NotFound(f"{task} is not a task of the contest {workspace} is in")
        await self._open(
            ref,
            ref.submission_repo(task_ref.task),
            member_ids,
            reserve=True,
            scope=Scope(task_ref.org, task_ref.contest, task_ref.task),
        )

    async def delete_submission_place(self, workspace: WorkspaceId, task: TaskId) -> None:
        ref = parse_workspace(workspace)
        repo = ref.submission_repo(parse_task(task).task)
        try:
            held = await self.list_submissions(workspace, task)
        except NotFound:
            return
        if held:
            raise Conflict(f"{repo} holds {len(held)} submissions")
        await self._repos.delete(ref.org, repo)

    async def _open(
        self,
        ref: WorkspaceRef,
        repo: str,
        member_ids: Sequence[int],
        *,
        reserve: bool = False,
        permission: str = WRITE,
        scope: Scope | None = None,
    ) -> None:
        """Make one repository of the workspace, empty and private, unless it
        is there: only the platform makes repositories, so one of that name
        is an earlier try's. Then refuse rewriting its history, attach the
        contest's roles, with `reserve` keep its submissions for the platform,
        and only then give the members access, write unless `permission` says
        read, so nobody can write a place whose submissions anyone may name.
        Each leaves what is already right alone. When every member holds
        that access already, a desk is left as it is, and a submission
        repository still gets its task's teams, so one opened before those
        teams existed picks them up the next time.

        Only the platform makes these repositories and only an entrant's
        members are put on them, so a collaborator who is not one of the
        members now is a former member whose removal a change that failed
        halfway left undone, and is taken off first.
        """
        usernames = await self._usernames(member_ids)
        await self._shed_former_members(ref.org, repo, usernames)
        attached = scope or Scope(ref.org, ref.contest)
        if usernames and await self._finished(ref.org, repo, usernames, permission):
            # A submission repository opened before it carried the task's
            # teams gets them the next time, even when its members are done.
            if scope is not None and await self._repos.exists(ref.org, repo):
                await self._teams.attach_scope(attached, repo)
            return
        if not await self._repos.exists(ref.org, repo):
            try:
                await self._repos.create(PLATFORM, ref.org, repo, {}, private=True)
            except Conflict:
                if not await self._repos.exists(ref.org, repo):
                    raise
        await self._repos.protect_branch(ref.org, repo)
        await self._teams.attach_scope(attached, repo)
        if reserve:
            await self._repos.reserve_versions(ref.org, repo, SUBMISSION_PREFIX)
        for username in usernames:
            await self._repos.add_collaborator(ref.org, repo, username, permission=permission)

    async def _shed_former_members(self, org: str, repo: str, usernames: list[str]) -> None:
        """Take off an entrant's part everyone who is not a member now."""
        if not await self._repos.exists(org, repo):
            return
        members = {username.lower() for username in usernames}
        for person in await self._repos.collaborators(org, repo):
            if str(person["login"]).lower() not in members:
                await self._repos.remove_collaborator(org, repo, str(person["login"]))

    async def _usernames(self, member_ids: Sequence[int]) -> list[str]:
        """The members' usernames, passing over anyone whose account is gone,
        who can reach nothing any more."""
        found = []
        for member in member_ids:
            try:
                found.append(await self._users.username_of(member))
            except NotFound:
                continue
        return found

    async def _finished(self, org: str, repo: str, usernames: list[str], permission: str) -> bool:
        for username in usernames:
            if await self._repos.permission_of(org, repo, username) != permission:
                return False
        return True

    async def share_workspace(self, workspace: WorkspaceId, member_ids: Sequence[int]) -> None:
        ref = parse_workspace(workspace)
        usernames = await self._usernames(member_ids)
        members = {username.lower() for username in usernames}
        for repo in await self._workspace_repos(ref):
            for person in await self._repos.collaborators(ref.org, repo):
                if str(person["login"]).lower() not in members:
                    await self._repos.remove_collaborator(ref.org, repo, str(person["login"]))
            if repo == ref.desk_repo:
                await self._open(ref, repo, member_ids, permission=READ)
            else:
                await self._open(ref, repo, member_ids, reserve=True)

    async def close_workspace(self, workspace: WorkspaceId, member_ids: Sequence[int]) -> None:
        ref = parse_workspace(workspace)
        usernames = await self._usernames(member_ids)
        for repo in await self._workspace_repos(ref):
            for username in usernames:
                await self._repos.remove_collaborator(ref.org, repo, username)

    async def list_submissions(self, workspace: WorkspaceId, task: TaskId) -> tuple[Submitted, ...]:
        ref = parse_workspace(workspace)
        task_name = parse_task(task).task
        tags = await self._repos.tags(PLATFORM, ref.org, ref.submission_repo(task_name))
        found = [
            _submitted(ref, task_name, tag)
            for tag in tags
            if str(tag["name"]).startswith(SUBMISSION_PREFIX)
            and str(tag["name"]).removeprefix(SUBMISSION_PREFIX).isdigit()
        ]
        return tuple(sorted(found, key=lambda submitted: submitted.number))

    async def record_submission(
        self, as_: Identity, workspace: WorkspaceId, task: TaskId, files: Files, *, key: str
    ) -> Submitted:
        ref = parse_workspace(workspace)
        task_name = parse_task(task).task
        repo = ref.submission_repo(task_name)
        written: VersionId | None = await self._repos.replace_files(
            as_, ref.org, repo, files, message=SUBMIT_MESSAGE
        )
        pointers = [path for path, content in files.items() if upload_info(content) is not None]
        if pointers:
            # A second commit: the host would store a pointer written under
            # the list as a pointer to it (`ATTRIBUTES_FILE`).
            written = await self._repos.write_files(
                as_,
                ref.org,
                repo,
                {ATTRIBUTES_FILE: attributes_text(pointers)},
                message=ATTRIBUTES_MESSAGE,
            )
        number = await self._next_version(
            ref.org, repo, SUBMISSION_PREFIX, written, note=write_note(key)
        )
        for tag in await self._repos.tags(PLATFORM, ref.org, repo):
            if tag.get("name") == f"{SUBMISSION_PREFIX}{number}":
                return _submitted(ref, task_name, tag)
        raise NotFound(f"the submission {number} is not listed after it was made")

    async def read_submission_file(
        self, as_: Identity, submission: SubmissionId, path: str, *, max_size: int
    ) -> bytes:
        ref, task_name, number = parse_submission(submission)
        repo = ref.submission_repo(task_name)
        return await self._repos.read_raw(
            as_,
            ref.org,
            repo,
            path,
            at=await self._submitted_at(as_, ref.org, repo, number),
            max_size=max_size,
        )

    async def read_submission_blob(
        self, as_: Identity, submission: SubmissionId, path: str, *, max_size: int
    ) -> bytes:
        ref, task_name, number = parse_submission(submission)
        repo = ref.submission_repo(task_name)
        return await self._repos.read_blob(
            as_,
            ref.org,
            repo,
            path,
            at=await self._submitted_at(as_, ref.org, repo, number),
            max_size=max_size,
        )

    async def download(self, as_: Identity, submission: SubmissionId, path: str) -> Door:
        ref, task_name, number = parse_submission(submission)
        repo = ref.submission_repo(task_name)
        return await self._repos.media_door(
            as_, ref.org, repo, path, at=await self._submitted_at(as_, ref.org, repo, number)
        )

    async def _submitted_at(self, as_: Identity, org: str, repo: str, number: int) -> str:
        """The commit submission `number`'s version stands at. Its files are
        read there and never by the version's name, which Forgejo's `ref`
        would read as a branch of that name first (`Repos.require_version`).
        """
        return await self._repos.require_version(as_, org, repo, f"{SUBMISSION_PREFIX}{number}")

    async def publish(self, task: TaskId, at: VersionId, note: str) -> PublicationId:
        ref = parse_task(task)
        number = await self._next_version(ref.org, ref.repo, PUBLISHED_PREFIX, at, note=note)
        return publication_id(ref, number)

    async def list_publications(self, task: TaskId) -> tuple[Publication, ...]:
        ref = parse_task(task)
        publications = []
        for tag in await self._repos.tags(PLATFORM, ref.org, ref.repo):
            name = str(tag["name"])
            number = name.removeprefix(PUBLISHED_PREFIX)
            if not name.startswith(PUBLISHED_PREFIX) or not number.isdigit():
                continue
            note = read_note(tag.get("message"))
            commit = tag.get("commit") or {}
            publications.append(
                Publication(
                    id=publication_id(ref, int(number)),
                    number=int(number),
                    version=VersionId(str(commit["sha"])),
                    grading_changed=note.grading_changed,
                    changes=note.changes,
                    workflows=note.workflows,
                    checked_first=note.checked_first,
                    scores_only=note.scores_only,
                    at=datetime.fromisoformat(str(commit["created"])),
                )
            )
        return tuple(sorted(publications, key=lambda publication: publication.number))

    async def _next_version(
        self, org: str, repo: str, prefix: str, target: str | None, *, note: str | None = None
    ) -> int:
        """Create the next protected version at `target`, the commit the
        caller just made, numbered after the highest that exists, carrying
        `note` when one is given. With no commit to name, the head is what
        there is. Two callers racing for one number collide at the host, and
        the loser takes the next.
        """
        at = target or await self._repos.head(PLATFORM, org, repo)
        for _ in range(NUMBERING_ATTEMPTS):
            numbers = await self._numbers(org, repo, prefix)
            number = (numbers[-1] if numbers else 0) + 1
            try:
                await self._repos.create_version(
                    PLATFORM, org, repo, f"{prefix}{number}", at, message=note
                )
            except Conflict:
                continue
            return number
        raise Conflict(f"could not number the next version under {prefix} in {org}/{repo}")

    async def _numbers(self, org: str, repo: str, prefix: str) -> list[int]:
        names = await self._repos.versions(PLATFORM, org, repo)
        return sorted(
            int(name.removeprefix(prefix))
            for name in names
            if name.startswith(prefix) and name.removeprefix(prefix).isdigit()
        )

    async def _workspace_repos(self, ref: WorkspaceRef) -> list[str]:
        """The workspace's repositories, found through the forge's search for
        the owner's part of their names, so closing one costs what it finds
        and not a read of every repository in the org.
        """
        return [
            str(repo["name"])
            for repo in await self._repos.named_with(ref.org, f".{ref.owner.segment}.")
            if str(repo["name"]) == ref.desk_repo or ref.is_submission_repo(str(repo["name"]))
        ]


def _submitted(ref: WorkspaceRef, task: str, tag: dict[str, Any]) -> Submitted:
    number = int(str(tag["name"]).removeprefix(SUBMISSION_PREFIX))
    commit = tag.get("commit") or {}
    return Submitted(
        id=submission_id(ref, task, number),
        number=number,
        version=VersionId(str(commit["sha"])),
        key=read_submission_note(tag.get("message")),
        at=datetime.fromisoformat(str(commit["created"])),
    )


def _ref(contest: ContestId, owner: WorkspaceOwner) -> WorkspaceRef:
    parent = parse_contest(contest)
    return WorkspaceRef(parent.org, parent.contest, owner)

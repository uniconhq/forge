"""Repositories at Forgejo: creating them, writing and reading files, the
history, versions as tags, protected versions and the protected default
branch, collaborators, topics and stars. Every area of the implementation
that touches a repository goes through here.

The forge lets nobody but the platform create a repository: people have no
personal quota and no team may create under an org. So every repository is
made by the platform account, under an org it owns or, through the
administrator's endpoint, under the person who asked for it, who owns it
from then on. What goes into it is written as the caller the service
names: the platform, with the person who saved as author, for a contest's,
a task's and a workflow's files, and the contestant for a submission. What
needs a repository admin, the protection, the mark, the CI's switch and
collaborators, is done as the platform too, since no organiser's team is
one.
"""

import base64
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlparse

from forge.adapters.forgejo_http import Http
from forge.adapters.http import (
    MAX_PAGES,
    PAGE_SIZE,
    file_path,
    json_of,
    list_of,
    segment,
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
from forge.domain.errors import Conflict, Forbidden, NotFound, Unavailable
from forge.domain.identity import PLATFORM, Identity, Platform, User
from forge.domain.ids import VersionId, is_commit
from forge.domain.uploads import ATTRIBUTES_FILE, Door

DEFAULT_BRANCH = "main"
CREATE_MESSAGE = "Create"
TREE_PAGE = 1000
MAX_TREE_PAGES = 100
SYMLINK = "120000"
"""The mode a tree gives a symbolic link."""
BLOBS_URL_BUDGET = 1900
"""The most characters of blob shas, commas included, one read of several
blobs names: Forgejo asks a `GetBlobs` URL to stay within about 2,083."""
WRITE_ATTEMPTS = 4
MADE_ALREADY = ("files already exist", "UQE_repository_s")
"""What Forgejo's 500 says when another maker made the repository at the
same moment: its files on disk, or its name in Forgejo's table."""
MADE_MEANWHILE_LOOKS = 6
"""Looks for a repository another maker is making, the last about six
seconds after the first at the client's backoff."""


SEARCH_PATH = "/api/v1/repos/search"


class Repos:
    def __init__(self, http: Http, *, platform_account: str, public_url: str) -> None:
        """`public_url` is Forgejo's own, whose host is its `DOMAIN` and so
        names its `NO_REPLY_ADDRESS`, `noreply.<host>`, unless set apart.
        """
        self._http = http
        self._platform_account = platform_account
        self._no_reply = f"noreply.{urlparse(public_url).hostname}"
        self._org_ids: dict[str, int] = {}

    async def search_page(
        self, as_: Identity, *, query: str, page: int, limit: int, **filters: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        response = await self._http.call(
            as_,
            "GET",
            SEARCH_PATH,
            params={"q": query, "includeDesc": "true", "page": page, "limit": limit, **filters},
        )
        found = json_of(response)
        records: list[dict[str, Any]] = found.get("data") or []
        total = response.headers.get("x-total-count")
        more = page * limit < int(total) if total is not None else len(records) == limit
        return records, more

    async def set_description(self, owner: str, name: str, description: str) -> None:
        await self._http.call(
            PLATFORM,
            "PATCH",
            f"/api/v1/repos/{segment(owner)}/{segment(name)}",
            json={"description": description},
        )

    async def create(
        self,
        as_: Identity,
        owner: str,
        name: str,
        files: Files,
        *,
        private: bool,
        author: User | None = None,
    ) -> None:
        """Make a repository under an org, or under the person `owner` names,
        as the platform, with its first commit written as `as_`, `author`
        named as its author when given (`_identity`). A repository
        of that name with no commit yet is one an earlier try made and did
        not fill, since only the platform makes repositories, so the files
        are written into it; one with commits is `Conflict`. The first commit
        is made only while there is none, so of two makers of one name at
        once exactly one fills it and the other is `Conflict`. Two makers at
        the same moment, as an entrant's first upload and the place made
        ahead for them, can have the loser answered with a 500 rather than
        the refusal, before the winner's repository can be read. When the
        answer says the repository's files or its name already exist, it is looked for
        a few times (`_made_meanwhile`), and the failure stands only when
        there is still none. Any other failure stands at once.
        """
        body = {
            "name": name,
            "private": private,
            "auto_init": False,
            "default_branch": DEFAULT_BRANCH,
        }
        target = (
            f"/api/v1/orgs/{segment(owner)}/repos"
            if await self._is_org(owner)
            else f"/api/v1/admin/users/{segment(owner)}/repos"
        )
        try:
            await self._http.call(PLATFORM, "POST", target, json=body)
        except Conflict:
            if not files or await self._existing(PLATFORM, owner, name) is not None:
                raise
        except Unavailable as failure:
            made = any(words in failure.detail for words in MADE_ALREADY)
            if not made or not await self._made_meanwhile(owner, name):
                raise
            if not files or await self._existing(PLATFORM, owner, name) is not None:
                raise Conflict(f"{owner}/{name} is there already") from None
        if files:
            await self._write_first(as_, owner, name, files, author)

    async def _made_meanwhile(self, owner: str, name: str) -> bool:
        """Whether a repository of this name turns up within a few seconds.
        Forgejo refuses a second maker once the first has put the
        repository's files on disk, which is before the first's repository
        can be read, so one look straight after can miss it.
        """
        for attempt in range(MADE_MEANWHILE_LOOKS):
            if await self.exists(owner, name):
                return True
            if attempt < MADE_MEANWHILE_LOOKS - 1:
                await self._http.pause(attempt)
        return False

    async def _write_first(
        self, as_: Identity, owner: str, name: str, files: Files, author: User | None
    ) -> None:
        """The repository's first commit, which makes its default branch:
        `Conflict` when the branch is there already, whoever made it. Forgejo
        refuses the later of two first commits at once as a rejected push,
        a 403, whose git says the branch's reference already exists.
        """
        if await self._existing(as_, owner, name) is not None:
            raise Conflict(f"{owner}/{name} has a first commit already")
        operations = [
            {"operation": "create", "path": path, "content": _encoded(content)}
            for path, content in sorted(files.items())
        ]
        try:
            await self._http.call(
                as_,
                "POST",
                f"/api/v1/repos/{segment(owner)}/{segment(name)}/contents",
                json={
                    "branch": DEFAULT_BRANCH,
                    "new_branch": DEFAULT_BRANCH,
                    "message": CREATE_MESSAGE,
                    "files": operations,
                    **_identity(author, self._no_reply),
                },
            )
        except Forbidden as refused:
            if "reference already exists" not in refused.detail:
                raise
            raise Conflict(f"{owner}/{name} has a first commit already") from None

    async def delete(self, owner: str, name: str) -> None:
        """Delete the repository, as the platform, with everything in it. One
        not there changes nothing.
        """
        try:
            await self._http.call(
                PLATFORM, "DELETE", f"/api/v1/repos/{segment(owner)}/{segment(name)}"
            )
        except NotFound:
            return

    async def protect_branch(
        self, owner: str, name: str, *, platform_only: bool = False, rule: str = DEFAULT_BRANCH
    ) -> bool:
        """Protect the branches `rule` names, the default branch unless told
        otherwise, which is what refuses a force-push to them, so nothing
        written can be rewritten, and say whether that had to be put back.
        Forgejo has no switch for force-pushes: a protected branch refuses
        them all. Forgejo refuses a second protection of the rule, so one
        another maker put there meanwhile counts as there, and is read as one
        found. Two made at the same moment, as an entrant's first upload and
        the place made ahead for them, can have the loser answered with a 500
        rather than the refusal; it is read again too, and the failure stands
        only when there is still none.

        `platform_only` lets the platform's account alone push or merge to
        the branches, repository admins included (#443): whoever else may
        write the repository, through its git, its pages or its API, is
        refused there. A protection found that lets anyone else is put back.
        """
        path = f"/api/v1/repos/{segment(owner)}/{segment(name)}/branch_protections"
        found_at = f"{path}/{segment(rule)}"
        wanted = self._branch_rules(platform_only)
        try:
            found = json_of(await self._http.call(PLATFORM, "GET", found_at))
        except NotFound:
            try:
                await self._http.call(PLATFORM, "POST", path, json={"rule_name": rule, **wanted})
            except Forbidden, Conflict:
                found = json_of(await self._http.call(PLATFORM, "GET", found_at))
            except Unavailable as exc:
                try:
                    found = json_of(await self._http.call(PLATFORM, "GET", found_at))
                except NotFound:
                    raise exc from None
            else:
                return True
        if not platform_only or _as_wanted(found, wanted):
            return False
        await self._http.call(PLATFORM, "PATCH", found_at, json=wanted)
        return True

    def _branch_rules(self, platform_only: bool) -> dict[str, Any]:
        """What a branch protection says: pushes refused to nobody with
        write, or, `platform_only`, to everyone but the platform's account,
        merges and repository admins included.
        """
        if not platform_only:
            return {"enable_push": True, "block_on_rejected_reviews": False}
        allowed = [self._platform_account]
        return {
            "enable_push": True,
            "enable_push_whitelist": True,
            "push_whitelist_usernames": allowed,
            "push_whitelist_deploy_keys": False,
            "enable_merge_whitelist": True,
            "merge_whitelist_usernames": allowed,
            "apply_to_admins": True,
            "block_on_rejected_reviews": False,
        }

    async def write_files(
        self, as_: Identity, owner: str, name: str, files: Files, *, message: str
    ) -> VersionId | None:
        """Create or update the files in one commit and return its version,
        or none when there was nothing to write. The host refuses a write
        whose view of the tree has moved under it, which two writers at once
        do to each other, so the tree is read again and the write repeated a
        few times before that is reported.
        """
        if not files:
            return None
        return await self._write_repeatedly(as_, owner, name, files, message, replace=False)

    async def replace_files(
        self, as_: Identity, owner: str, name: str, files: Files, *, message: str
    ) -> VersionId:
        """Write the files in one commit as `as_` and remove every other file
        on the default branch in the same commit, removals first, so the
        commit holds exactly these files; repeated like `write_files` when the
        tree moves under it.
        """
        return await self._write_repeatedly(as_, owner, name, files, message, replace=True)

    async def _write_repeatedly(
        self, as_: Identity, owner: str, name: str, files: Files, message: str, *, replace: bool
    ) -> VersionId:
        for attempt in range(WRITE_ATTEMPTS):
            try:
                return await self._write_files_once(as_, owner, name, files, message, replace)
            except Conflict:
                if attempt == WRITE_ATTEMPTS - 1:
                    raise
        raise Conflict(f"{owner}/{name} kept changing while it was written")

    async def _write_files_once(
        self, as_: Identity, owner: str, name: str, files: Files, message: str, replace: bool
    ) -> VersionId:
        existing = await self._existing(as_, owner, name)
        first = {"new_branch": DEFAULT_BRANCH} if existing is None else {}
        present = existing or {}
        # Removals go first: the host applies a `.gitattributes` as it stands
        # at each file it writes, so a removed one must not reach the rest.
        operations: list[dict[str, str]] = (
            [
                {"operation": "delete", "path": path, "sha": blob}
                for path, blob in sorted(present.items())
                if path not in files
            ]
            if replace
            else []
        )
        operations.extend(
            {
                "operation": "update" if path in present else "create",
                "path": path,
                "content": _encoded(content),
                **({"sha": present[path]} if path in present else {}),
            }
            for path, content in sorted(files.items())
        )
        written = await self._http.call(
            as_,
            "POST",
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/contents",
            json={"branch": DEFAULT_BRANCH, **first, "message": message, "files": operations},
        )
        return VersionId(str(json_of(written)["commit"]["sha"]))

    async def commit_files(
        self,
        as_: Identity,
        owner: str,
        name: str,
        files: Mapping[str, bytes | None],
        *,
        expected: Mapping[str, ConflictToken | None],
        message: str,
        author: User | None = None,
    ) -> VersionId:
        """Create, update and remove the files in one commit as `as_`, its
        author and committer `author` when given (`_identity`). Each
        update and removal carries the blob it was read at, and the host
        refuses the whole commit when any has moved since, or when a file to
        create is there already; both are `Conflict`, and neither is tried
        again.
        """
        operations: list[dict[str, str]] = []
        for path, content in sorted(files.items()):
            token = expected.get(path)
            if content is None:
                if token is None:
                    # No token says the file is not there: one that is has
                    # moved since, as the port and the fake say.
                    if await self._exists(as_, owner, name, path):
                        raise Conflict(f"{path} has changed since it was read")
                    raise NotFound(f"{path} is not there to remove")
                operations.append({"operation": "delete", "path": path, "sha": str(token)})
            elif token is None:
                operations.append(
                    {"operation": "create", "path": path, "content": _encoded(content)}
                )
            else:
                operations.append(
                    {
                        "operation": "update",
                        "path": path,
                        "content": _encoded(content),
                        "sha": str(token),
                    }
                )
        # The host applies a `.gitattributes` as it stands at each file it
        # writes, and stores a pointer written under one as a pointer to
        # itself, so the old list goes before every file and the new one
        # after them all.
        listing = next((each for each in operations if each["path"] == ATTRIBUTES_FILE), None)
        if listing is not None:
            operations.remove(listing)
            if listing["operation"] != "create":
                old = {"operation": "delete", "path": ATTRIBUTES_FILE, "sha": listing["sha"]}
                operations.insert(0, old)
            if listing["operation"] != "delete":
                operations.append(listing)
        written = await self._http.call(
            as_,
            "POST",
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/contents",
            json={
                "branch": DEFAULT_BRANCH,
                "message": message,
                "files": operations,
                **_identity(author, self._no_reply),
            },
        )
        return VersionId(str(json_of(written)["commit"]["sha"]))

    async def file_set(
        self, as_: Identity, owner: str, name: str, at: str | None, *, links: bool = True
    ) -> FileSet:
        """Every file at a version, or at the head of the default branch, with
        the commit that is and each file's blob; without `links`, a symbolic
        link is left out, which the tree lists as a blob but which reads as no
        file.
        """
        version = at or await self.head(as_, owner, name)
        entries = await self._tree(as_, owner, name, version, links=links)
        return FileSet(
            version=VersionId(version),
            tokens={path: ConflictToken(blob) for path, (blob, _) in entries.items()},
            sizes={path: size for path, (_, size) in entries.items() if size is not None},
        )

    async def read_file(
        self, as_: Identity, owner: str, name: str, path: str, *, at: str | None = None
    ) -> File:
        params = {"ref": at} if at else {}
        entry: object = (
            await self._http.call(
                as_,
                "GET",
                f"/api/v1/repos/{segment(owner)}/{segment(name)}/contents/{file_path(path)}",
                params=params,
            )
        ).json()
        # A folder answers a list of its entries, which is no file.
        if not isinstance(entry, dict) or entry.get("type") != "file":
            raise NotFound(f"{path} is not a file")
        content = base64.b64decode(entry.get("content") or "")
        size = entry.get("size")
        if isinstance(size, int) and len(content) != size:
            # Past its largest inline blob (10 MiB by default) Forgejo answers
            # `content` empty with the right `size`, and so does its blobs
            # endpoint. The raw endpoint reads the file whole as the commit the
            # answer names holds it, and a read still short is an error, never
            # the file: saved back, it would empty it.
            commit = entry.get("last_commit_sha") or at or DEFAULT_BRANCH
            content = await self.read_blob(as_, owner, name, path, at=str(commit), max_size=size)
            if len(content) != size:
                raise Unavailable(f"{path} came back as {len(content)} of its {size} bytes")
        return File(
            path=path,
            content=content,
            token=ConflictToken(str(entry["sha"])),
            version=_version(entry, at),
        )

    async def media_door(self, as_: Identity, owner: str, name: str, path: str, *, at: str) -> Door:
        """Where one file's bytes at a version are read whole, big files
        included, and what to present there as `as_`: the media endpoint,
        which resolves a file kept in the large-file store and answers a
        range. Nothing is called; this is the address, for the proxy to fetch
        from, with the path and the version encoded the way the request line
        carries them.
        """
        media = f"/api/v1/repos/{segment(owner)}/{segment(name)}/media/{file_path(path)}"
        return Door(
            path=f"{media}?ref={quote(at, safe='')}",
            authorization=await self._http.authorization(as_),
        )

    async def read_raw(
        self, as_: Identity, owner: str, name: str, path: str, *, at: str, max_size: int
    ) -> bytes:
        """One file's bytes at a version, big files included, through the
        media endpoint, which resolves a file kept in the large-file store.
        `Rejected` for one over `max_size` bytes, read no further.
        """
        return await self._http.read_capped(
            as_,
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/media/{file_path(path)}",
            params={"ref": at},
            max_size=max_size,
        )

    async def read_raw_prefix(
        self, as_: Identity, owner: str, name: str, path: str, *, at: str, size: int
    ) -> bytes:
        """One file's first `size` bytes at a version, or the whole file when
        it is shorter, through the media endpoint, which resolves a file kept
        in the large-file store and answers a range.
        """
        return await self._http.read_prefix(
            as_,
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/media/{file_path(path)}",
            params={"ref": at},
            size=size,
        )

    async def read_blob(
        self, as_: Identity, owner: str, name: str, path: str, *, at: str, max_size: int
    ) -> bytes:
        """One file at a version as the commit holds it, through the raw
        endpoint, which gives a large-file pointer as the pointer. `Rejected`
        for one over `max_size` bytes, read no further.
        """
        return await self._http.read_capped(
            as_,
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/raw/{file_path(path)}",
            params={"ref": at},
            max_size=max_size,
        )

    async def write_file(
        self,
        as_: Identity,
        owner: str,
        name: str,
        path: str,
        content: bytes,
        *,
        message: str,
        expected: ConflictToken | None,
        author: User | None = None,
    ) -> VersionId:
        body: dict[str, Any] = {
            "content": _encoded(content),
            "message": message,
            "branch": DEFAULT_BRANCH,
            **_identity(author, self._no_reply),
        }
        target = f"/api/v1/repos/{segment(owner)}/{segment(name)}/contents/{file_path(path)}"
        if expected is None:
            if await self._exists(as_, owner, name, path):
                raise Conflict(f"{path} already exists")
            written = await self._http.call(as_, "POST", target, json=body)
        else:
            body["sha"] = str(expected)
            written = await self._http.call(as_, "PUT", target, json=body)
        return VersionId(str(json_of(written)["commit"]["sha"]))

    async def tree(
        self, as_: Identity, owner: str, name: str, path: str = ""
    ) -> tuple[TreeEntry, ...]:
        entries: object = (
            await self._http.call(
                as_,
                "GET",
                f"/api/v1/repos/{segment(owner)}/{segment(name)}/contents/{file_path(path)}",
            )
        ).json()
        # A file answers one entry of its own, which is no folder.
        if not isinstance(entries, list):
            raise NotFound(f"{path} is not a folder")
        return tuple(
            TreeEntry(
                path=str(entry["path"]),
                kind=EntryKind.DIRECTORY if entry["type"] == "dir" else EntryKind.FILE,
                size=int(entry["size"]) if entry.get("size") is not None else None,
                version=_version(entry) if entry["type"] != "dir" else None,
                token=ConflictToken(str(entry["sha"]))
                if entry["type"] != "dir" and entry.get("sha")
                else None,
            )
            for entry in entries
        )

    async def blobs(
        self, as_: Identity, owner: str, name: str, tokens: Collection[ConflictToken]
    ) -> dict[ConflictToken, bytes]:
        """Each blob's content by its sha, the file's token, through the
        endpoint that reads several at once (Forgejo's `GetBlobs`), as many
        to a call as fit its URL, about 2,000 characters: 46 SHA-1s, or 29
        SHA-256s. A sha the repository does not hold is left out.
        """
        found: dict[ConflictToken, bytes] = {}
        for batch in _batches(sorted(set(tokens)), BLOBS_URL_BUDGET):
            answered: object = (
                await self._http.call(
                    as_,
                    "GET",
                    f"/api/v1/repos/{segment(owner)}/{segment(name)}/git/blobs",
                    params={"shas": ",".join(batch)},
                )
            ).json()
            for blob in answered if isinstance(answered, list) else []:
                if isinstance(blob, dict) and blob.get("sha") in batch:
                    content = base64.b64decode(blob.get("content") or "")
                    if blob.get("size") in (None, len(content)):
                        found[ConflictToken(str(blob["sha"]))] = content
        return found

    async def history(
        self, as_: Identity, owner: str, name: str, path: str | None = None
    ) -> tuple[Change, ...]:
        params: dict[str, str | int] = {"sha": DEFAULT_BRANCH}
        if path:
            params["path"] = path
        commits = await self._http.get_all(
            as_, f"/api/v1/repos/{segment(owner)}/{segment(name)}/commits", **params
        )
        return tuple(_change(commit, self._platform_account) for commit in commits)

    async def files_at(self, as_: Identity, owner: str, name: str, at: str) -> Files:
        """Every file at a version."""
        found = await self._blobs(as_, owner, name, at)
        return {
            path: (await self.read_file(as_, owner, name, path, at=at)).content for path in found
        }

    async def head(self, as_: Identity, owner: str, name: str) -> str:
        branch = json_of(
            await self._http.call(
                as_,
                "GET",
                f"/api/v1/repos/{segment(owner)}/{segment(name)}/branches/{DEFAULT_BRANCH}",
            )
        )
        return str(branch["commit"]["id"])

    async def versions(self, as_: Identity, owner: str, name: str) -> list[str]:
        return [str(entry["name"]) for entry in await self.tags(as_, owner, name)]

    async def require_version(self, as_: Identity, owner: str, name: str, version: str) -> str:
        """The commit the version, one of the repository's tags as `as_`
        reads them, stands at; `NotFound` for a version that is no tag. A
        version is read at this commit, never by its name: Forgejo's `ref`
        takes a branch, or a commit whose sha the name spells, before a tag.
        """
        for tag in await self.tags(as_, owner, name):
            if tag["name"] == version:
                return str(tag["commit"]["sha"])
        raise NotFound(f"{owner}/{name} has no version {version}")

    async def tags(self, as_: Identity, owner: str, name: str) -> list[dict[str, Any]]:
        """Every tag, with its message and the commit it points at."""
        return await self._http.get_all(as_, f"/api/v1/repos/{segment(owner)}/{segment(name)}/tags")

    async def create_version(
        self,
        as_: Identity,
        owner: str,
        name: str,
        version: str,
        target: str,
        *,
        message: str | None = None,
    ) -> None:
        """A tag at `target`; given a `message`, an annotated tag carrying it."""
        body = {"tag_name": version, "target": target}
        if message is not None:
            body["message"] = message
        await self._http.call(
            as_, "POST", f"/api/v1/repos/{segment(owner)}/{segment(name)}/tags", json=body
        )

    async def reserve_versions(self, owner: str, name: str, prefix: str) -> bool:
        """Reserve versions under `prefix` for the platform account, and say
        whether that had to be put back. One another maker put there
        meanwhile, as an entrant's first upload and the place made ahead for
        them, counts as found, as in `protect_branch`.
        """
        path = f"/api/v1/repos/{segment(owner)}/{segment(name)}/tag_protections"
        pattern = f"{prefix}*"
        allowed = [self._platform_account]
        wanted = {"name_pattern": pattern, "whitelist_usernames": allowed}
        found = await self._tag_protection(path, pattern)
        if found is None:
            try:
                await self._http.call(PLATFORM, "POST", path, json=wanted)
            except (Forbidden, Conflict, Unavailable) as exc:
                found = await self._tag_protection(path, pattern)
                if found is None:
                    raise exc from None
            else:
                return True
        if _names_no_one_else(found.get("whitelist_usernames"), allowed):
            return False
        await self._http.call(PLATFORM, "PATCH", f"{path}/{found['id']}", json=wanted)
        return True

    async def _tag_protection(self, path: str, pattern: str) -> dict[str, Any] | None:
        for protection in list_of(await self._http.call(PLATFORM, "GET", path)):
            if protection.get("name_pattern") == pattern:
                return protection
        return None

    async def require_write(self, as_: Identity, owner: str, name: str) -> None:
        """Refuse as `Forbidden` unless the forge says, to `as_`'s own
        credential, that they may write the repository, for a change the
        platform then makes in their name because it needs a repository
        admin. The platform itself may.
        """
        if isinstance(as_, Platform):
            return
        record = json_of(
            await self._http.call(as_, "GET", f"/api/v1/repos/{segment(owner)}/{segment(name)}")
        )
        if not (record.get("permissions") or {}).get("push"):
            raise Forbidden(f"the caller may not change {owner}/{name}")

    async def add_collaborator(
        self, owner: str, name: str, username: str, *, permission: str
    ) -> None:
        await self._http.call(
            PLATFORM,
            "PUT",
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/collaborators/{segment(username)}",
            json={"permission": permission},
        )

    async def remove_collaborator(self, owner: str, name: str, username: str) -> None:
        await self._http.call(
            PLATFORM,
            "DELETE",
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/collaborators/{segment(username)}",
        )

    async def permission_of(self, owner: str, name: str, username: str) -> str | None:
        """What `username` may do at the repository, `none` when nothing, or
        none at all when the repository is not there.
        """
        try:
            record = json_of(
                await self._http.call(
                    PLATFORM,
                    "GET",
                    f"/api/v1/repos/{segment(owner)}/{segment(name)}/collaborators/{segment(username)}/permission",
                )
            )
        except NotFound:
            return None
        return str(record.get("permission"))

    async def collaborators(self, owner: str, name: str) -> list[dict[str, Any]]:
        """Every collaborator on the repository, page by page: the forge
        answers one page of its default size otherwise, and someone past it
        would keep an access they no longer have a right to.
        """
        return await self._http.get_all(
            PLATFORM, f"/api/v1/repos/{segment(owner)}/{segment(name)}/collaborators"
        )

    async def actions_on(self, owner: str, name: str) -> bool:
        """Turn the CI on for the repository, and say whether that had to be
        put back.
        """
        if (await self.record(owner, name)).get("has_actions"):
            return False
        await self._http.call(
            PLATFORM,
            "PATCH",
            f"/api/v1/repos/{segment(owner)}/{segment(name)}",
            json={"has_actions": True},
        )
        return True

    async def mark(self, owner: str, name: str, topic: str) -> None:
        await self._http.call(
            PLATFORM,
            "PUT",
            f"/api/v1/repos/{segment(owner)}/{segment(name)}/topics/{segment(topic)}",
        )

    async def star(self, as_: Identity, owner: str, name: str) -> None:
        await self._http.call(as_, "PUT", f"/api/v1/user/starred/{segment(owner)}/{segment(name)}")

    async def marked(
        self, topic: str, as_: Identity = PLATFORM, **filters: str | int
    ) -> list[dict[str, Any]]:
        """Every repository carrying the topic that `as_` may see, narrowed
        by the search's own `filters`, page by page.
        """
        collected: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            found = json_of(
                await self._http.call(
                    as_,
                    "GET",
                    "/api/v1/repos/search",
                    params={
                        "q": topic,
                        "topic": "true",
                        **filters,
                        "limit": PAGE_SIZE,
                        "page": page,
                    },
                )
            )
            batch: list[dict[str, Any]] = found.get("data") or []
            collected.extend(batch)
            if len(batch) < PAGE_SIZE:
                return collected
        raise Unavailable(f"the search for {topic} did not end within {MAX_PAGES} pages")

    async def owned_by(self, username: str) -> list[dict[str, Any]]:
        return await self._http.get_all(PLATFORM, f"/api/v1/users/{segment(username)}/repos")

    async def named_with(
        self, org: str, part: str, as_: Identity = PLATFORM
    ) -> list[dict[str, Any]]:
        """Every repository the org owns whose name holds `part` and `as_` may
        see, found through the forge's search, so a listing costs what it
        finds: an org holds a repository for every contestant at every task,
        and reading them all to find a contest's few tasks grew with each one.
        The caller still checks each name, since the search matches anywhere
        in it.
        """
        owner = await self.org_id(org)
        found: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            response = await self._http.call(
                as_,
                "GET",
                SEARCH_PATH,
                params={
                    "q": part,
                    "uid": owner,
                    "exclusive": "true",
                    "limit": PAGE_SIZE,
                    "page": page,
                },
            )
            batch = json_of(response).get("data") or []
            found.extend(batch)
            if len(batch) < PAGE_SIZE:
                return found
        raise Unavailable(f"the search for {part} in {org} did not end within {MAX_PAGES} pages")

    async def org_id(self, org: str) -> int:
        """The forge's number for the org, read once: an org is named by a key
        that is never reused, so the number never changes under its name.
        """
        known = self._org_ids.get(org)
        if known is None:
            known = int(
                json_of(await self._http.call(PLATFORM, "GET", f"/api/v1/orgs/{segment(org)}"))[
                    "id"
                ]
            )
            self._org_ids[org] = known
        return known

    async def record(self, owner: str, name: str) -> dict[str, Any]:
        return await self.seen_by(PLATFORM, owner, name)

    async def seen_by(self, as_: Identity, owner: str, name: str) -> dict[str, Any]:
        """The repository's record as `as_` reads it. The forge answers a
        private repository `as_` may not read as not there.
        """
        return json_of(
            await self._http.call(as_, "GET", f"/api/v1/repos/{segment(owner)}/{segment(name)}")
        )

    async def exists(self, owner: str, name: str) -> bool:
        try:
            await self.record(owner, name)
        except NotFound:
            return False
        return True

    async def _existing(self, as_: Identity, owner: str, name: str) -> dict[str, str] | None:
        """The blob of every file on the default branch, or none for a
        repository with no commit yet.
        """
        try:
            await self._http.call(
                as_,
                "GET",
                f"/api/v1/repos/{segment(owner)}/{segment(name)}/branches/{DEFAULT_BRANCH}",
            )
        except NotFound:
            return None
        return await self._blobs(as_, owner, name, DEFAULT_BRANCH)

    async def _blobs(
        self, as_: Identity, owner: str, name: str, at: str, *, links: bool = True
    ) -> dict[str, str]:
        """The blob of every file at a version; a symbolic link's too,
        unless not `links`.
        """
        entries = await self._tree(as_, owner, name, at, links=links)
        return {path: blob for path, (blob, _) in entries.items()}

    async def _tree(
        self, as_: Identity, owner: str, name: str, at: str, *, links: bool = True
    ) -> dict[str, tuple[str, int | None]]:
        """The blob and size of every file at a version, read page by page
        while the host says the listing was cut short; a symbolic link's
        too, unless not `links`.
        """
        blobs: dict[str, tuple[str, int | None]] = {}
        for page in range(1, MAX_TREE_PAGES + 1):
            tree = json_of(
                await self._http.call(
                    as_,
                    "GET",
                    f"/api/v1/repos/{segment(owner)}/{segment(name)}/git/trees/{segment(at)}",
                    params={"recursive": "true", "per_page": TREE_PAGE, "page": page},
                )
            )
            blobs.update(
                (str(entry["path"]), (str(entry["sha"]), _size(entry.get("size"))))
                for entry in tree.get("tree") or []
                if entry.get("type") == "blob" and (links or entry.get("mode") != SYMLINK)
            )
            if not tree.get("truncated"):
                return blobs
        raise Unavailable(f"the tree of {owner}/{name} did not end within {MAX_TREE_PAGES} pages")

    async def _exists(self, as_: Identity, owner: str, name: str, path: str) -> bool:
        try:
            await self._http.call(
                as_,
                "GET",
                f"/api/v1/repos/{segment(owner)}/{segment(name)}/contents/{file_path(path)}",
            )
        except NotFound:
            return False
        return True

    async def _is_org(self, owner: str) -> bool:
        try:
            await self._http.call(PLATFORM, "GET", f"/api/v1/orgs/{segment(owner)}")
        except NotFound:
            return False
        return True


def _size(value: object) -> int | None:
    """A tree entry's size, none when the host gave no whole number."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _encoded(content: bytes) -> str:
    return base64.b64encode(content).decode()


def _identity(author: User | None, no_reply: str) -> dict[str, Any]:
    """The author and committer a change the platform writes for `author`
    names, by which Forgejo knows the commit for theirs: their name and the
    address Forgejo gives an account that keeps its own private, their
    username at `no_reply`, which it matches to them as it does their own,
    so the commit never shows the address they signed up with. None for a
    change of the caller's own.
    """
    if author is None:
        return {}
    person = {
        "name": author.name or author.username,
        "email": f"{author.username.lower()}@{no_reply}",
    }
    return {"author": person, "committer": person}


def _batches(shas: Sequence[str], budget: int) -> list[list[str]]:
    """`shas` in order, cut into runs whose comma-joined length is at most
    `budget`, at least one sha to a run.
    """
    runs: list[list[str]] = []
    length = budget + 1
    for sha in shas:
        if length + 1 + len(sha) > budget:
            runs.append([])
            length = -1
        runs[-1].append(sha)
        length += 1 + len(sha)
    return runs


def _version(entry: dict[str, Any], at: str | None = None) -> VersionId | None:
    """The commit holding a file as it was read or listed, whatever the head
    has moved to since: the one that last changed it, or the version it was
    read at when the forge names none and that is a commit's id; none
    otherwise, since a branch's or a tag's name moves.
    """
    found = entry.get("last_commit_sha")
    if isinstance(found, str) and found:
        return VersionId(found)
    return VersionId(at) if at is not None and is_commit(at) else None


def _change(commit: dict[str, Any], platform_account: str) -> Change:
    """One commit as a change of a place's history. One the platform's own
    account made, such as a new task's first files, names no author, as the
    fake's changes made as the platform do: the account is no person.
    """
    author = commit.get("author") or {}
    if str(author.get("login", "")).lower() == platform_account.lower():
        author = {}
    inner = commit.get("commit") or {}
    at = inner.get("committer", {}).get("date") or inner.get("author", {}).get("date")
    return Change(
        version=VersionId(str(commit["sha"])),
        author_id=int(author["id"]) if author.get("id") is not None else None,
        message=str(inner.get("message", "")).rstrip("\n"),
        at=datetime.fromisoformat(str(at)),
        author=str(author["login"]) if author.get("login") else None,
    )


def _as_wanted(found: dict[str, Any], wanted: dict[str, Any]) -> bool:
    """Whether a protection read back says what `wanted` does, a list of
    who may push or merge as `_names_no_one_else`."""
    for key, value in wanted.items():
        if key.endswith("_usernames"):
            if not _names_no_one_else(found.get(key), value):
                return False
        elif found.get(key) != value:
            return False
    return True


def _names_no_one_else(found: list[str] | None, allowed: list[str]) -> bool:
    """Whether a list of who may push, merge or tag, as Forgejo reads it
    back, names no one but `allowed`. Forgejo names only the repository's
    readers there, so the platform's account, which reads a person's
    repository as a site admin and not as a collaborator, is left out
    though it is kept."""
    return set(found or ()) <= set(allowed)

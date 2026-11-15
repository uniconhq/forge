"""Workflows: arrangements of grading steps owned by an org or a user, marked
at the host so they can be searched, versioned, starred and copied. Every
workflow is public.

A host lets only the platform create a place, so a workflow is made as the
platform in its owner's name: a person's own, which they then own, or an
org's, which the organisers whose role at the org covers it reach, admin and
manager to write and observer to read. Its files and versions are written
by the platform alone, once the host says the person a call is made for may
write it, with that person named as each change's author.
"""

from collections.abc import Mapping
from typing import Protocol

from forge.domain.content import ConflictToken, File, Files, FileSet, WrittenEdit
from forge.domain.identity import Identity
from forge.domain.ids import VersionId, WorkflowId
from forge.domain.uploads import Door
from forge.domain.workflows import Workflow


class WorkflowPort(Protocol):
    async def all_workflows(self) -> tuple[Workflow, ...]:
        """Every marked workflow as the platform, for administrative backfills."""
        ...

    async def require_workflow_write(self, as_: Identity, workflow: WorkflowId) -> None:
        """Refuse unless the caller currently has write access at the forge."""
        ...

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
        """One page of workflows visible at the forge, with the next page if present.

        `scope` is mine or orgs, or none for every one. An org filter must be one of the
        caller's own orgs. Filtering a word-search page may leave it short.
        """
        ...

    async def set_workflow_description(self, workflow: WorkflowId, description: str) -> None:
        """Update the workflow description as the platform."""
        ...

    async def create_workflow(
        self, as_: Identity, owner: str, name: str, files: Files
    ) -> WorkflowId:
        """Make a public workflow under `owner`, an org or a user, as the
        platform, with its files written as the platform and `as_` named as
        their author. Whether `as_` may create under `owner` is the caller's
        rule, which `forge.services.workflows` keeps. Nothing locks it yet:
        `ContentPort.secure` does. `Conflict` when the name is taken.
        """
        ...

    async def create_workflow_version(
        self, as_: Identity, workflow: WorkflowId, version: str, at: VersionId | None = None
    ) -> None:
        """Name the state `at`, a commit of the workflow, or its head when
        none is given, as a version, as the platform once the host says `as_`
        may write the workflow. `Conflict` when the name is taken;
        `Forbidden` for a name reserved for protected versions or for an
        identity that may not write the workflow.
        """
        ...

    async def read_workflow_draft(
        self, as_: Identity, workflow: WorkflowId, path: str
    ) -> tuple[VersionId, File]:
        """One file as the workflow holds it now, at the head of its main
        line, and the commit that head is. `NotFound` when there is no such
        file; `Forbidden` when the identity may not read the workflow.
        """
        ...

    async def workflow_files(self, as_: Identity, workflow: WorkflowId, at: VersionId) -> FileSet:
        """Every file of the workflow at the commit `at`, as
        `read_workflow_draft` names one, with its token, read as `as_`; a
        symbolic link is no file, so it is left out. `NotFound` when there
        is no such commit, and for a version's name, which
        `workflow_version` turns into its commit; `Forbidden` when the
        identity may not read the workflow.
        """
        ...

    async def workflow_version(
        self, as_: Identity, workflow: WorkflowId, version: str
    ) -> VersionId:
        """The commit a version, one of the names `create_workflow_version`
        gave, stands at, as `read_workflow_draft` names one, read as `as_`.
        `NotFound` when there is no such version; `Forbidden` when the
        identity may not read the workflow.
        """
        ...

    async def versions_at(
        self, as_: Identity, workflow: WorkflowId, at: VersionId
    ) -> tuple[str, ...]:
        """The versions that stand at the commit `at`, read as `as_`; none
        when no version does. `Forbidden` when the identity may not read the
        workflow.
        """
        ...

    async def read_workflow_at(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str
    ) -> File:
        """One file at the commit `at`, as `read_workflow_draft` names one.
        `NotFound` when there is no such commit or file, and for a version's
        name, as for `workflow_files`; `Forbidden` when the identity may not
        read the workflow.
        """
        ...

    async def workflow_media_door(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str
    ) -> Door:
        """Where one file's bytes at the commit `at` are read whole, an
        upload's as the bytes its pointer names, and what to present there as
        `as_`, for the proxy to fetch them from and stream to the person, as
        `ContentPort.media_door` opens one for a task. `NotFound` for a
        version's name, as for `workflow_files`; `Forbidden` when the
        identity may not read the workflow. Whether the file is there is the
        forge's to answer when the proxy asks.
        """
        ...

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
        """Write one file on the main line as the platform, `as_` named as its
        author, and return it as written, with its new token. `expected` is
        the token it was read with, or none to create it; `Conflict` when it
        has changed since, or is there when none was expected; `Forbidden`
        when the identity may not write the workflow.
        """
        ...

    async def write_workflow_files(
        self,
        as_: Identity,
        workflow: WorkflowId,
        changes: Mapping[str, WrittenEdit],
        *,
        message: str,
    ) -> VersionId:
        """Write every change in one commit as the platform, `as_` named as
        its author, checking every token before writing anything. A missing
        token creates a file; a removal must name the token read. `Forbidden`
        when the identity may not write the workflow.
        """
        ...

    async def read_workflow_media(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str, *, max_size: int
    ) -> bytes:
        """Read the file's bytes, resolving an upload, refusing more than max_size."""
        ...

    async def read_workflow_media_prefix(
        self, as_: Identity, workflow: WorkflowId, at: VersionId, path: str, *, size: int
    ) -> bytes:
        """Read the file's first `size` bytes, resolving an upload, or the
        whole file when it is shorter. A file of any length is read.
        """
        ...

    async def read_workflow_file(
        self, as_: Identity, workflow: WorkflowId, version: str, path: str
    ) -> File:
        """One file at a version, one of the names `create_workflow_version`
        gave, never the moving head or a commit. `NotFound` when there is no such version
        or file; `Forbidden` when the identity may not read the workflow.
        """
        ...

    async def search_public_workflows(self, query: str) -> tuple[Workflow, ...]:
        """Every public workflow whose name contains the query."""
        ...

    async def star_workflow(self, as_: Identity, workflow: WorkflowId) -> None: ...

    async def copy_workflow(
        self, as_: Identity, source: WorkflowId, version: str, owner: str, name: str
    ) -> WorkflowId:
        """A new workflow owned by `owner`, made from the source at
        `version`, which `as_` reads, and made the way `create_workflow`
        makes one.
        """
        ...

    async def workflows_owned_by(self, user_id: int) -> tuple[Workflow, ...]:
        """Every workflow the user owns."""
        ...

    async def describe_workflow(self, as_: Identity, workflow: WorkflowId) -> Workflow:
        """The workflow with its stars and versions, for an
        identity that may read it. `NotFound` when there is none.
        """
        ...

    async def workflows_readable_by(self, as_: Identity) -> tuple[Workflow, ...]:
        """Every workflow of the identity and of its orgs. Other people's
        workflows are the marketplace's to find.
        """
        ...

    async def workflow_key(self, workflow: WorkflowId) -> str:
        """The host's own id for the workflow, read as the platform. It stays
        with the workflow when it or its owner is renamed and never names
        another, so a name that has come to mean another workflow is told by
        it. `NotFound` when there is no such workflow.
        """
        ...

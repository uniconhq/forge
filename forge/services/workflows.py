"""Workflows as things at the forge: making one, reading it, editing its
request, which forge builds into its `main.yml`, freezing it under a
version, checking a request on its own, and copying one.

Who may change a workflow. Anyone signed in may make one under their own
name, or under an org where they hold the manager role or above; an
observer of the org may not, and neither may anyone for another person. The
same rule says who may edit one and version it: the person it is named
for, or a manager or admin of its org. The forge keeps its own check
underneath: every change is made as the platform once the forge has said
the person may write it, with them named as its author.

The owner is given by the name people call it. An org's name is looked up
first, the way a request's reference reads an owner
(`names.workflow_id`), so `acme/tuned` names the same workflow in both. An
owner that is neither the caller nor an org where they are a manager is
refused with `Forbidden`, the same words whether there is such an org or
not, so nobody learns which orgs exist. A person's own workflows sit under
their username, which has to follow the name rules once in lower case for
the workflow to be named by it.

Every workflow is public: any task may pin one, so nobody may hide it or
move its versions. The forge makes the place, writes its first commit, the
`main.yml` of an empty request, in the person's name, and locks it
(`content.secure`). A copy is the source's files at a version, its
`main.yml` built again for its own repo, with nothing written about where
they came from. A draft with problems
saves, so work can stop half done; a version is made only of a draft that
passes every check a version must (TASK-FORMAT.md section 1.3), and a
version never changes.
"""

import codecs
import uuid
from collections.abc import Awaitable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from forge.db.tables import WorkflowYank
from forge.domain.ci_files.main_file import (
    MAIN_FILE,
    MainFacts,
    WorkflowUse,
    build_main,
    identifier_problems,
    version_problems,
    workflow_files,
)
from forge.domain.content import (
    UNTOKENED_FILE,
    UNTOKENED_REMOVAL,
    ConflictToken,
    Edit,
    EntryKind,
    File,
    TreeEntry,
    Uploaded,
    WrittenEdit,
    check_path,
    check_written_path,
    joint_token,
)
from forge.domain.declared_inputs import DeclaredInput, declared_inputs
from forge.domain.errors import (
    Conflict,
    Forbidden,
    InvalidInputs,
    InvalidName,
    NotFound,
    PortError,
    Rejected,
    UploadNotReady,
)
from forge.domain.identity import PLATFORM, AsUser, Identity
from forge.domain.ids import OrgId, VersionId, WorkflowId
from forge.domain.names import validate_name
from forge.domain.port_values import accepted_types, natural, stray_units
from forge.domain.primitives import Port
from forge.domain.roles import Role, RoleGrant, Scope, holds
from forge.domain.run_plan import once_steps
from forge.domain.run_workflow import ResolvedOutput, WorkflowFiles, check_run_workflow
from forge.domain.sessions import Session
from forge.domain.types import Type
from forge.domain.uploads import (
    Door,
    UploadStatus,
    filename_problem,
    is_pointer,
    may_be_pointer,
    pointer_text,
    refuse_pointer,
    upload_info,
)
from forge.domain.workflow_boxes import placed, port_of
from forge.domain.workflow_definition import (
    VALUES_FILE,
    WORKFLOW_WHAT,
    RunInput,
    RunOutput,
    RunWorkflow,
    WorkflowRef,
    forge_writes,
    parse_workflow_ref,
    run_workflow_of,
    validate_version,
    version_number,
)
from forge.domain.workflow_description import description_of
from forge.domain.workflows import Workflow, Yanked
from forge.domain.yaml_models import InvalidDefinition, Problem, unknown_keys
from forge.log import get_logger
from forge.port.uploads import WorkflowPlace
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import access, making, names, part_uploads, sessions, uploads, workflow_boxes

log = get_logger(__name__)


README_PREFIX = 64 * 1024
"""How much of a README its search description is made from, in bytes: the
description is at most 2,048 characters of its first paragraph, so a
README of any length gets one from its start."""

EDIT_MESSAGE = "Edit workflow"
EMPTY: dict[str, Any] = {"steps": []}
"""The request a new workflow starts with; steps are added before versioning."""

WRITER = Role.MANAGER
"""The role at an org that makes and changes the workflows it owns."""


def owners(
    grants: Iterable[RoleGrant], username: str, orgs: Iterable[tuple[str, str]]
) -> list[str]:
    """Where someone may make a workflow: under their own username, in lower
    case, unless it cannot name one, and under each of `orgs`, by key and
    name, where they hold `WRITER` at the org itself.
    """
    held = tuple(grants)
    try:
        own = [_own_label(username)]
    except InvalidName:
        own = []
    return [
        *own,
        *sorted({name for key, name in orgs if holds(held, Scope(OrgId(key)), WRITER)}),
    ]


@dataclass(frozen=True, slots=True)
class NewWorkflow:
    """A workflow just made: its id at the forge, and the owner and name a
    person calls it by, `<owner>/<name>`. An org's id is built from its key,
    so the id is for the package and the owner and the name are for showing.
    """

    id: WorkflowId
    owner: str
    name: str


@dataclass(frozen=True, slots=True)
class WorkflowSummary:
    """A workflow a person may read: by the owner and name they call it,
    its versions in natural order, and whether they may edit it.
    """

    owner: str
    name: str
    versions: tuple[str, ...]
    editable: bool
    description: str = ""
    yanked: Mapping[str, Yanked] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SearchPage:
    items: tuple[WorkflowSummary, ...]
    next: int | None


@dataclass(frozen=True, slots=True)
class Draft:
    """The workflow's request as its files hold it now, read back,
    and the token a save of it carries; no token when there is no such
    file to replace.
    """

    request: dict[str, Any]
    token: ConflictToken | None
    revision: VersionId | None = None


@dataclass(frozen=True, slots=True)
class VersionDefinition:
    """The workflow's request at a version, read back from its files, and
    the inputs it declares as a task's form shows them, none when the
    request no longer reads as a workflow."""

    request: dict[str, Any]
    inputs: tuple[DeclaredInput, ...] = ()


@dataclass(frozen=True, slots=True)
class BoxInput:
    """One input of a run workflow drawn as a box: its name, its type, the
    options an enum takes, whether a task may leave it out, the form's
    title and unit, and the types a wire into it may carry.
    """

    name: str
    type: str
    options: tuple[str, ...] | None
    optional: bool
    title: str | None
    unit: str | None
    accepts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BoxOutput:
    """One output of a run workflow drawn as a box, the port it resolves to.
    `type` and the number's meaning are none while that port is not known,
    as an output of a manifest the task gives is not. `title` and `unit` are
    the words the workflow gave the output, and a unit only on a number.
    `outcomes` are an outcome's words, each with its colour, which a
    task's check may expect and a formula compares with.
    `once` is whether it is given once for every run, which `show` lists
    under `outputs`, rather than for each run, which a run entry shows: so
    when its port is the same for every item, or its step reads none of the
    inputs set for each run, directly or through the steps it reads;
    none when the port does not say and those inputs were not given.
    `kind` is what a task's formula reads it as: a number, as one whose
    port is not known yet is taken, or text.
    """

    name: str
    type: str | None
    title: str | None
    unit: str | None
    better: str | None
    at_least: int | Decimal | None
    at_most: int | Decimal | None
    kind: Literal["number", "text"]
    once: bool | None = None
    outcomes: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class Box:
    """A workflow version as a box: whether it is a run workflow, always so
    now, its inputs and outputs, a later numbered version when it has one,
    and what it does, as its `description` says.
    """

    run: bool
    inputs: tuple[BoxInput, ...]
    outputs: tuple[BoxOutput, ...]
    newer_version: str | None
    description: str | None


@dataclass(frozen=True, slots=True)
class _Writer:
    """Someone who may change a workflow under an owner: the owner as people
    call it, the identity calls are made as, and the owner as the forge
    files it, an org's key or the username.
    """

    label: str
    identity: AsUser
    at_forge: str


@action
async def create(ctx: Context, session: Session, owner: str, name: str) -> NewWorkflow:
    """Make the workflow `name` under `owner`, the caller's own username or
    an org's name, with its first commit in the caller's name.
    `Forbidden` unless the owner is the caller or an org where they hold the
    manager role or above; `InvalidName` for a name that breaks the rules,
    or a username that cannot name a workflow; `Conflict` when the owner
    has a workflow of that name.
    """
    writer = await _writer(ctx, session, owner)
    validate_name(name)
    files = workflow_files(EMPTY, MainFacts(""))
    workflow = await _make(ctx, writer, name, files)
    log.info("workflows.created", workflow=workflow, user_id=session.user_id)
    return NewWorkflow(workflow, writer.label, name)


@action
async def listing(ctx: Context, session: Session) -> tuple[WorkflowSummary, ...]:
    """The person's own workflows and their orgs', by owner and then name,
    each saying whether they may edit it.
    """
    as_ = await _as_user(ctx, session)
    found = await ctx.forge.workflows.workflows_readable_by(as_)
    return tuple(
        sorted(await _summaries(ctx, session, as_, found), key=lambda item: (item.owner, item.name))
    )


async def yanks_of(ctx: Context, keys: Sequence[str]) -> dict[str, dict[str, Yanked]]:
    found: dict[str, dict[str, Yanked]] = {}
    if not keys:
        return found
    for row in await ctx.db.scalars(
        select(WorkflowYank).where(WorkflowYank.workflow_key.in_(keys))
    ):
        found.setdefault(row.workflow_key, {})[row.version] = Yanked(row.reason, row.at, row.by)
    return found


async def _summaries(
    ctx: Context, session: Session, as_: AsUser, found: Sequence[Workflow]
) -> tuple[WorkflowSummary, ...]:
    labels = await names.names_of(ctx, {workflow.owner for workflow in found})
    grants = await ctx.forge.orgs.roles_of(as_)
    username = (await _username_now(ctx, session)).lower()
    yanked = await yanks_of(ctx, [workflow.key for workflow in found])
    summaries = [
        WorkflowSummary(
            owner=labels.get(workflow.owner, workflow.owner.lower()),
            name=workflow.name,
            versions=tuple(sorted(workflow.versions, key=natural)),
            editable=(
                holds(grants, Scope(OrgId(workflow.owner)), WRITER)
                if workflow.owner in labels
                else workflow.owner.lower() == username
            ),
            description=workflow.description,
            yanked=yanked.get(workflow.key, {}),
        )
        for workflow in found
    ]
    return tuple(summaries)


@action
async def search(
    ctx: Context,
    session: Session,
    q: str = "",
    scope: Literal["mine", "orgs"] | None = None,
    page: int = 1,
    org: str | None = None,
) -> SearchPage:
    if page < 1 or len(q) > 256 or scope not in {None, "mine", "orgs"}:
        raise Rejected("Give a search of at most 256 characters and a page from 1.")
    as_ = await _as_user(ctx, session)
    org_key = await names.org_id(ctx, org) if org is not None else None
    if org is not None and org_key is None:
        return SearchPage((), None)
    found, following = await ctx.forge.workflows.search_workflows(
        as_,
        q=q.strip(),
        scope=scope,
        page=page,
        limit=20,
        org=org_key,
    )
    return SearchPage(await _summaries(ctx, session, as_, found), following)


@action
async def view(ctx: Context, session: Session, owner: str, name: str) -> WorkflowSummary:
    """The workflow `<owner>/<name>` as its page shows it to the person.
    `NotFound` when there is none they may read.
    """
    as_ = await _as_user(ctx, session)
    workflow = await _place(ctx, owner, name)
    try:
        described = await ctx.forge.workflows.describe_workflow(as_, workflow)
    except NotFound, Forbidden:
        raise _not_readable(owner, name) from None
    writer = await _writer_or_none(ctx, session, owner)
    return WorkflowSummary(
        owner=writer.label if writer is not None else owner,
        name=name,
        versions=tuple(sorted(described.versions, key=natural)),
        editable=writer is not None,
        description=described.description,
        yanked=(await yanks_of(ctx, [described.key])).get(described.key, {}),
    )


@action
async def read_draft(ctx: Context, session: Session, owner: str, name: str) -> Draft:
    """The draft of `<owner>/<name>`, its request read back from its
    files, with the token a save carries, for the person it is named
    for or a manager of its org; `Forbidden` for anyone else.
    """
    writer = await _writer(ctx, session, owner)
    workflow = await _place(ctx, owner, name)
    current = await _current_draft(ctx, writer, workflow)
    return current if current is not None else Draft(dict(EMPTY), None, None)


@action
async def read_version(ctx: Context, session: Session, ref: str) -> VersionDefinition:
    """The request of `<owner>/<name>@<version>`, read as the person signed
    in. `NotFound` when there is no such version.
    """
    found = parse_workflow_ref(ref)
    as_ = await _as_user(ctx, session)
    request = await _read_at(ctx, as_, found)
    try:
        definition = run_workflow_of(request)
    except InvalidDefinition:
        return VersionDefinition(request)
    expanded = await workflow_boxes.expand(
        ctx, as_, definition, own=await names.workflow_id(ctx, found)
    )
    flat = expanded.flat.workflow if expanded.flat is not None else None
    return VersionDefinition(request, declared_inputs(definition, flat))


@action
async def save(
    ctx: Context,
    session: Session,
    owner: str,
    name: str,
    request: Mapping[str, Any],
    token: ConflictToken | None,
    *,
    changes: Mapping[str, Edit] | None = None,
) -> Draft:
    """Build the workflow's `main.yml` and values file from `request` and
    write them, with `changes` to its other files, in the caller's name,
    with the token it was read with. Whatever it holds saves, problems and
    all, since a draft may stop half done (Open question 31), but for a
    name `main.yml` can't hold (`identifier_problems`). `Conflict` when the
    draft has changed since it was read.
    """
    writer = await _writer(ctx, session, owner)
    workflow = await _place(ctx, owner, name)
    resolved = await _file_edits(ctx, writer.identity, workflow, changes or {})
    saved = await _save(
        ctx, writer.identity, f"{writer.label}/{name}", workflow, request, token, resolved
    )
    log.info("workflows.saved", workflow=workflow, user_id=session.user_id)
    return saved


async def _save(
    ctx: Context,
    as_: Identity,
    label: str,
    workflow: WorkflowId,
    request: Mapping[str, Any],
    token: ConflictToken | None,
    changes: dict[str, WrittenEdit],
) -> Draft:
    """`save` as `as_`, with its other files' edits already resolved."""
    unknown = unknown_keys(request, RunWorkflow)
    if unknown:
        raise InvalidDefinition(WORKFLOW_WHAT, unknown)
    named = identifier_problems(request)
    if named:
        raise InvalidDefinition(WORKFLOW_WHAT, named)
    facts = await workflow_boxes.main_facts(ctx, as_, workflow, request)
    try:
        held = await _draft(ctx, as_, workflow)
        if token != held.token:
            raise Conflict(EDIT_MESSAGE)
        written = dict(changes)
        for path, content in workflow_files(request, facts).items():
            written[path] = WrittenEdit(content, held.tokens[path])
        revision = await ctx.forge.workflows.write_workflow_files(
            as_, workflow, written, message="Edit workflow files" if changes else EDIT_MESSAGE
        )
        saved = await _draft(ctx, as_, workflow, revision)
    except Conflict:
        raise _moved(label) from None
    return Draft(saved.request, saved.token, revision)


@dataclass(frozen=True, slots=True)
class _Held:
    """A workflow's two files as read at `head`, the request they hold, and
    one token for both, so a save over a change to either is a conflict."""

    head: VersionId
    request: dict[str, Any]
    main: bytes
    values: bytes
    tokens: dict[str, ConflictToken]

    @property
    def token(self) -> ConflictToken:
        return joint_token(self.tokens)


async def _draft(
    ctx: Context, as_: Identity, workflow: WorkflowId, at: VersionId | None = None
) -> _Held:
    """The workflow's files at `at`, or at the head of its draft."""
    if at is None:
        at, main = await ctx.forge.workflows.read_workflow_draft(as_, workflow, MAIN_FILE)
    else:
        main = await ctx.forge.workflows.read_workflow_at(as_, workflow, at, MAIN_FILE)
    values = await ctx.forge.workflows.read_workflow_at(as_, workflow, at, VALUES_FILE)
    return _Held(
        at,
        await workflow_boxes.read_files(ctx, as_, main.content, values.content),
        main.content,
        values.content,
        {MAIN_FILE: main.token, VALUES_FILE: values.token},
    )


async def _current_draft(ctx: Context, writer: _Writer, workflow: WorkflowId) -> Draft | None:
    try:
        held = await _draft(ctx, writer.identity, workflow)
    except NotFound:
        return None
    return Draft(held.request, held.token, held.head)


def _moved(label: str) -> Conflict:
    return Conflict(
        f"The workflow {label} has changed since you opened it. Reload it, "
        "then make your changes again."
    )


@action
async def create_version(
    ctx: Context,
    session: Session,
    owner: str,
    name: str,
    version: str,
    token: ConflictToken | None = None,
    *,
    revision: VersionId | None = None,
) -> str:
    """Freeze the workflow's saved request under `version`, once it passes
    every check a version must, against the primitives its steps use read
    as the caller, its `main.yml` built again first with what each `use:`
    names now. Given the `token` the caller saved it with, the
    version is of that save or not made: `Conflict` when someone has saved
    since. `InvalidDefinition` with every problem at its YAML path, and no
    version made, when it does not check; `Conflict` when the version is
    there already, or another stands at the same state, so a task's pinned
    commit names one version; `InvalidName` for a name a version cannot
    have.
    """
    writer = await _writer(ctx, session, owner)
    workflow = await _place(ctx, owner, name)
    await _create_version(
        ctx, writer.identity, f"{writer.label}/{name}", workflow, version, token, revision
    )
    log.info("workflows.versioned", workflow=workflow, version=version, user_id=session.user_id)
    return version


async def _create_version(
    ctx: Context,
    as_: Identity,
    label: str,
    workflow: WorkflowId,
    version: str,
    token: ConflictToken | None,
    revision: VersionId | None,
) -> None:
    """`create_version` as `as_`."""
    validate_version(version)
    held = await _draft(ctx, as_, workflow)
    head = held.head
    if (token is not None and held.token != token) or (revision is not None and head != revision):
        raise Conflict(
            f"The workflow {label} has been saved again since your save. Reload "
            "it before making a version of it."
        )
    request = held.request
    definition = run_workflow_of(request)
    files = await workflow_boxes.files_at(ctx, as_, workflow, head, definition)
    facts = await workflow_boxes.main_facts(ctx, as_, workflow, request)
    problems = [
        *await _problems(ctx, as_, definition, files, own=workflow),
        *version_problems(request, _boxes(facts)),
    ]
    if problems:
        raise InvalidDefinition(WORKFLOW_WHAT, problems)
    built = workflow_files(request, facts)
    changed = {
        path: WrittenEdit(content, held.tokens[path])
        for path, content in built.items()
        if content != (held.main if path == MAIN_FILE else held.values)
    }
    if changed:
        try:
            head = await ctx.forge.workflows.write_workflow_files(
                as_, workflow, changed, message=EDIT_MESSAGE
            )
        except Conflict:
            raise _moved(label) from None
    standing = [
        each
        for each in await ctx.forge.workflows.versions_at(as_, workflow, head)
        if each != version
    ]
    if standing:
        raise Conflict(
            f"{label} {standing[0]} is this same state. Change the workflow before making "
            "another version."
        )
    try:
        await ctx.forge.workflows.create_workflow_version(as_, workflow, version, at=head)
    except Conflict:
        raise Conflict(
            f"{label} already has a version {version}. Choose another version."
        ) from None
    await _describe_at(ctx, as_, workflow, head)


async def _describe_at(ctx: Context, as_: Identity, workflow: WorkflowId, at: VersionId) -> bool:
    """Set the workflow's description from the start of its README at `at`,
    read as UTF-8 with a last character the prefix cut short left out. A
    README whose upload the forge does not hold reads back as its pointer,
    and counts as no README.
    """
    try:
        content = await ctx.forge.workflows.read_workflow_media_prefix(
            as_, workflow, at, "README.md", size=README_PREFIX
        )
    except NotFound, Rejected:
        return False
    if is_pointer(content):
        return False
    text = codecs.getincrementaldecoder("utf-8")(errors="replace").decode(content)
    await ctx.forge.workflows.set_workflow_description(workflow, description_of(text))
    return True


@action
async def describe_workflows(ctx: Context) -> int:
    """Backfill each workflow's description from its newest version's README."""
    changed = 0
    for workflow in await ctx.forge.workflows.all_workflows():
        if not workflow.versions:
            continue
        newest = max(workflow.versions, key=natural)
        at = await ctx.forge.workflows.workflow_version(PLATFORM, workflow.id, newest)
        changed += await _describe_at(ctx, PLATFORM, workflow.id, at)
    return changed


async def _editable_workflow(
    ctx: Context, session: Session, owner: str, name: str, version: str
) -> Workflow:
    writer = await _writer(ctx, session, owner)
    workflow = await _place(ctx, owner, name)
    await ctx.forge.workflows.require_workflow_write(writer.identity, workflow)
    await ctx.forge.workflows.workflow_version(writer.identity, workflow, version)
    return await ctx.forge.workflows.describe_workflow(writer.identity, workflow)


@action
async def yank(
    ctx: Context, session: Session, owner: str, name: str, version: str, reason: str
) -> None:
    reason = reason.strip()
    if not reason or len(reason) > 2048:
        raise Rejected("Give a reason of 1 to 2048 characters for stopping new use.")
    described = await _editable_workflow(ctx, session, owner, name, version)
    values = {
        "workflow_key": described.key,
        "version": version,
        "reason": reason,
        "by": session.user_id,
        "at": ctx.now,
    }
    await ctx.db.execute(
        insert(WorkflowYank)
        .values(**values)
        .on_conflict_do_update(
            index_elements=[WorkflowYank.workflow_key, WorkflowYank.version],
            set_=values,
        )
    )


@action
async def unyank(ctx: Context, session: Session, owner: str, name: str, version: str) -> None:
    described = await _editable_workflow(ctx, session, owner, name, version)
    await ctx.db.execute(
        delete(WorkflowYank).where(
            WorkflowYank.workflow_key == described.key,
            WorkflowYank.version == version,
        )
    )


def _boxes(facts: MainFacts) -> frozenset[str]:
    return frozenset(use for use, found in facts.uses.items() if isinstance(found, WorkflowUse))


@action
async def check(
    ctx: Context,
    session: Session,
    request: Mapping[str, Any],
    *,
    workflow: str | None = None,
    owner: str | None = None,
    name: str | None = None,
    paths: Sequence[str] | None = None,
) -> tuple[Problem, ...]:
    """Every problem a version of `request` would be refused for, each at
    its path, checked against the primitives its steps use as the person
    reads them. Nothing is written, no version is made and no plan is
    produced; none means it would make a version. A workflow's own files
    are the version's, so here a `${{ workflow.<path> }}` is checked
    against `paths` when given, or only for its form otherwise; reports
    of a `program.yaml` among them are checked only
    when a version is made. `workflow`, the id of the workflow this text
    is a draft of, is put first on the path a box is refused for holding.
    `owner` and `name` name that workflow when the id is not given.
    """
    try:
        definition = run_workflow_of(request)
    except InvalidDefinition as invalid:
        return tuple(invalid.errors)
    # As a draft save, which refuses with these alone.
    named = identifier_problems(request)
    if named:
        return tuple(named)
    own = WorkflowId(workflow) if workflow is not None else None
    if own is None and owner is not None and name is not None:
        own = await names.workflow_place(ctx, owner, name)
    files = WorkflowFiles(frozenset(paths)) if paths is not None else None
    as_ = await _as_user(ctx, session)
    facts = await workflow_boxes.main_facts(ctx, as_, own or WorkflowId(""), request)
    return (
        *await _problems(ctx, as_, definition, files, own=own),
        *version_problems(request, _boxes(facts)),
    )


@action
async def copy(ctx: Context, session: Session, source: str, owner: str, name: str) -> NewWorkflow:
    """A new workflow `name` under `owner` holding the files of `source`,
    `<owner>/<name>@<version>`, read as the caller, with nothing written
    about where they came from, locked as `create` locks one. `NotFound`
    when there is no such version; otherwise refused as `create` refuses.
    """
    ref = parse_workflow_ref(source)
    writer = await _writer(ctx, session, owner)
    validate_name(name)
    origin = await names.workflow_id(ctx, ref)
    try:
        workflow = await _locked(
            ctx,
            writer,
            name,
            ctx.forge.workflows.copy_workflow(
                writer.identity, origin, ref.version, writer.at_forge, name
            ),
        )
    except Conflict:
        raise Conflict(
            f"There is already a workflow called {writer.label}/{name}. Choose another name."
        ) from None
    except NotFound, Forbidden:
        raise _not_readable(f"{ref.owner}", f"{ref.name}@{ref.version}") from None
    except PortError as exc:
        raise making.failure(
            exc, "workflows.step_failed", owner=writer.at_forge, name=name
        ) from None
    held = await _draft(ctx, writer.identity, workflow)
    facts = await workflow_boxes.main_facts(ctx, writer.identity, workflow, held.request)
    await ctx.forge.workflows.write_workflow_files(
        writer.identity,
        workflow,
        {MAIN_FILE: WrittenEdit(build_main(held.request, facts), held.tokens[MAIN_FILE])},
        message=EDIT_MESSAGE,
    )
    log.info("workflows.copied", workflow=workflow, source=str(ref), user_id=session.user_id)
    return NewWorkflow(workflow, writer.label, name)


async def newer_version(ctx: Context, as_: Identity, ref: WorkflowRef) -> str | None:
    """The workflow's version with the largest number when it is larger than
    the one `ref` names, read as `as_`, or none: when there is no larger
    one, or the workflow cannot be read. A tag under a name that is not `v`
    and a number has no number, so it is never newer, and nothing is newer
    than it.
    """
    pinned = version_number(ref.version)
    if pinned is None:
        return None
    try:
        described = await ctx.forge.workflows.describe_workflow(
            as_, await names.workflow_id(ctx, ref)
        )
    except NotFound, Forbidden:
        return None
    yanked = (await yanks_of(ctx, [described.key])).get(described.key, {})
    numbered = {
        number: version
        for version in described.versions
        if version not in yanked
        if (number := version_number(version)) is not None
    }
    if not numbered or max(numbered) <= pinned:
        return None
    return numbered[max(numbered)]


@action
async def box(
    ctx: Context, session: Session, ref: str, repeated: Collection[str] | None = None
) -> Box:
    """The version `ref`, `<owner>/<name>@<version>`, as a box the editor
    draws: its inputs, and each output as the port it resolves to, checked
    as the caller, and whether it is given once (`BoxOutput.once`) for a
    task whose inputs `repeated` differ per run: each set for each run, the
    entrant's given in parts among them, as the planner classes its steps
    (`run_plan.once_steps`). `NotFound`, in the same words as
    reading the version, when there is no such version or the caller may
    not read it.
    """
    found = parse_workflow_ref(ref)
    as_ = await _as_user(ctx, session)
    definition = run_workflow_of(await _read_at(ctx, as_, found))
    newer = await newer_version(ctx, as_, found)
    resolved = await resolved_outputs(ctx, as_, found, definition)
    outputs: dict[str, BoxOutput] = {}
    if resolved is not None:
        once = None if repeated is None else once_steps(resolved[1].steps, repeated)
        outputs = {
            name: _box_output(
                name,
                output.port,
                output.title,
                output.unit,
                _once(output.port, None if once is None else output.step not in once),
            )
            for name, output in resolved[0].items()
        }
    return Box(
        True,
        tuple(_box_input(name, declared) for name, declared in definition.inputs.items()),
        tuple(
            outputs.get(name, _box_output(name, None, *_output_words(entry)))
            for name, entry in definition.outputs.items()
        ),
        newer,
        definition.description,
    )


async def resolved_outputs(
    ctx: Context, as_: AsUser, found: WorkflowRef, definition: RunWorkflow
) -> tuple[Mapping[str, ResolvedOutput], RunWorkflow] | None:
    """Each output of the version `found`, whose request is `definition`,
    as the port it resolves to, checked as `as_`, with the workflow it
    flattens to; none when a box it uses does not read."""
    workflow = await names.workflow_id(ctx, found)
    expanded = await workflow_boxes.expand(ctx, as_, definition, own=workflow)
    if expanded.flat is None:
        return None
    at = await ctx.forge.workflows.workflow_version(as_, workflow, found.version)
    files = await workflow_boxes.files_at(ctx, as_, workflow, at, definition)
    checked = check_run_workflow(
        expanded.flat.workflow,
        expanded.primitives,
        files,
        inner_files=expanded.inner_files,
        boxes=expanded.flat.boxes,
        flat=expanded.flat.rewritten,
    )
    resolved = placed(checked, expanded.flat) if expanded.flat.rewritten else checked
    return resolved.outputs, expanded.flat.workflow


def _box_input(name: str, declared: RunInput) -> BoxInput:
    options = declared.options
    return BoxInput(
        name,
        declared.type.value,
        None if options is None else tuple(options),
        declared.optional,
        declared.title,
        declared.unit,
        tuple(found.value for found in accepted_types(port_of(declared))),
    )


def _output_words(entry: str | RunOutput) -> tuple[str | None, str | None]:
    if isinstance(entry, RunOutput):
        return entry.title, entry.unit
    return None, None


def _box_output(
    name: str, port: Port | None, title: str | None, unit: str | None, once: bool | None = None
) -> BoxOutput:
    if port is None:
        return BoxOutput(name, None, title, unit, None, None, None, "number", once)
    number = port.type is Type.NUMBER
    return BoxOutput(
        name,
        port.type.value,
        title,
        unit if number else None,
        None if port.better is None else port.better.value,
        port.at_least,
        port.at_most,
        "number" if number else "text",
        once,
        port.outcomes,
    )


def _once(port: Port | None, each_run: bool | None) -> bool | None:
    """Whether an output is given once: always when its port is the same for
    every item, else when its step is not done for each run, none when that
    is not known."""
    if port is not None and port.once is True:
        return True
    return None if each_run is None else not each_run


# Building blocks


async def _problems(
    ctx: Context,
    as_: Identity,
    definition: RunWorkflow,
    files: WorkflowFiles | None = None,
    *,
    own: WorkflowId | None = None,
) -> list[Problem]:
    """Every problem a version of the definition would be refused for: a
    unit on an input that is not a number (`stray_units`), then what the
    workflow expanded (`workflow_boxes.expand`), boxes and all, finds, and
    what `check_run_workflow` finds of the flat list against `files`, its
    own at the version's commit. `own` is that workflow, first on the path
    a box is refused for holding.
    """
    expanded = await workflow_boxes.expand(ctx, as_, definition, own=own)
    if expanded.flat is None:
        return [*stray_units(definition), *expanded.problems]
    checked = check_run_workflow(
        expanded.flat.workflow,
        expanded.primitives,
        files,
        inner_files=expanded.inner_files,
        boxes=expanded.flat.boxes,
        flat=expanded.flat.rewritten,
    )
    found = placed(checked, expanded.flat).problems if expanded.flat.rewritten else checked.problems
    said = {problem["path"] for problem in expanded.problems}
    return [
        *stray_units(definition),
        *expanded.problems,
        *(problem for problem in found if problem["path"] not in said),
    ]


async def _make(ctx: Context, writer: _Writer, name: str, files: dict[str, bytes]) -> WorkflowId:
    try:
        workflow = await _locked(
            ctx,
            writer,
            name,
            ctx.forge.workflows.create_workflow(writer.identity, writer.at_forge, name, files),
        )
    except Conflict:
        raise Conflict(
            f"There is already a workflow called {writer.label}/{name}. Choose another name."
        ) from None
    except PortError as exc:
        raise making.failure(
            exc, "workflows.step_failed", owner=writer.at_forge, name=name
        ) from None
    return workflow


async def _locked(
    ctx: Context, writer: _Writer, name: str, made: Awaitable[WorkflowId]
) -> WorkflowId:
    """The workflow `made` makes, locked (`content.secure`). On `Conflict`
    the one of that name is locked too: one an earlier make left half done
    opens as a workflow now.
    """
    try:
        workflow = await made
    except Conflict:
        taken = await names.workflow_place(ctx, writer.label, name)
        await ctx.forge.content.secure(WorkflowPlace(taken))
        raise
    await ctx.forge.content.secure(WorkflowPlace(workflow))
    return workflow


async def _read_at(ctx: Context, as_: Identity, ref: WorkflowRef) -> dict[str, Any]:
    try:
        workflow = await names.workflow_id(ctx, ref)
        at = await ctx.forge.workflows.workflow_version(as_, workflow, ref.version)
        return await workflow_boxes.request_at(ctx, as_, workflow, at)
    except NotFound, Forbidden:
        raise _not_readable(ref.owner, f"{ref.name}@{ref.version}") from None


def _not_readable(owner: str, name: str) -> NotFound:
    return NotFound(f"There is no workflow {owner}/{name} that you can read.")


async def _place(ctx: Context, owner: str, name: str) -> WorkflowId:
    validate_name(owner)
    validate_name(name)
    return await names.workflow_place(ctx, owner, name)


async def _as_user(ctx: Context, session: Session) -> AsUser:
    return AsUser(session.user_id, await sessions.credential_for(ctx, session.id))


async def _writer(ctx: Context, session: Session, owner: str) -> _Writer:
    """The caller as someone who may change workflows under `owner`, or
    `Forbidden` in the same words whether or not there is such an org.
    """
    org = await names.org_id(ctx, owner)
    if org is not None:
        organiser = await access.organiser(ctx, session, Scope(org, label=owner), WRITER)
        return _Writer(owner, organiser.identity, org)
    username = await _username_now(ctx, session)
    if owner.lower() != username.lower():
        log.info("access.refused", user_id=session.user_id, owner=owner, role=WRITER.value)
        raise Forbidden(
            f"This needs the {WRITER.value} role at {owner}. Ask an admin of {owner} if "
            "you need it."
        )
    return _Writer(_own_label(username), await _as_user(ctx, session), username)


async def _writer_or_none(ctx: Context, session: Session, owner: str) -> _Writer | None:
    try:
        return await _writer(ctx, session, owner)
    except Forbidden, InvalidName:
        return None


async def _username_now(ctx: Context, session: Session) -> str:
    """The caller's username as the forge has it now. The session keeps the
    one they signed in with, which a rename on the account page leaves
    behind, and someone else may since have taken it.
    """
    try:
        return (await ctx.forge.identity.find_user(session.user_id)).username
    except PortError as exc:
        raise making.failure(exc, "workflows.step_failed", user_id=str(session.user_id)) from None


def _own_label(username: str) -> str:
    """The owner a person's own workflows are named by: their username in
    lower case. `InvalidName` when that breaks the name rules, as a username
    with a dot does, since a workflow named by it could not be referred to.
    """
    label = username.lower()
    try:
        return validate_name(label)
    except InvalidName:
        raise InvalidName(
            f"Your username {username!r} cannot be used to name a workflow, since it has "
            "characters other than lower case letters, digits, hyphens and underscores. Make "
            "the workflow under an org instead."
        ) from None


@action
async def file_slot(
    ctx: Context,
    session: Session,
    owner: str,
    name: str,
    *,
    path: str,
    size: int,
    sha256: str,
    content_type: str | None = None,
) -> uploads.Slot:
    writer = await _writer(ctx, session, owner)
    workflow = await _place(ctx, owner, name)
    await ctx.forge.workflows.describe_workflow(writer.identity, workflow)
    _file_path(path)
    return await uploads.workflow_file_slot(
        ctx,
        writer.identity,
        workflow,
        path=path,
        size=size,
        sha256=sha256,
        content_type=content_type,
    )


@action
async def start_part_file(
    ctx: Context, session: Session, owner: str, name: str, *, path: str, digest: str, size: int
) -> part_uploads.Transfer:
    writer = await _writer(ctx, session, owner)
    workflow = await _place(ctx, owner, name)
    _file_path(path)
    return await part_uploads.start(
        ctx, writer.identity, WorkflowPlace(workflow), path=path, digest=digest, size=size
    )


@action
async def transfer_place(ctx: Context, session: Session, owner: str, name: str) -> WorkflowPlace:
    """Resolve the place an owned transfer is constrained to by its route."""
    await sessions.authenticate(ctx, session.id)
    return WorkflowPlace(await _place(ctx, owner, name))


@action
async def complete_file(
    ctx: Context, session: Session, owner: str, name: str, upload: uuid.UUID
) -> uploads.Upload:
    return await uploads.complete_workflow(ctx, session, await _place(ctx, owner, name), upload)


@action
async def read_file(ctx: Context, session: Session, owner: str, name: str, path: str) -> File:
    as_, workflow, head = await _files_head(ctx, session, owner, name)
    file = await ctx.forge.workflows.read_workflow_at(as_, workflow, head, check_path(path))
    return replace(file, upload=upload_info(file.content), version=head)


async def _files_head(
    ctx: Context, session: Session, owner: str, name: str
) -> tuple[AsUser, WorkflowId, VersionId]:
    as_ = await _as_user(ctx, session)
    workflow = await _place(ctx, owner, name)
    try:
        await ctx.forge.workflows.describe_workflow(as_, workflow)
    except NotFound, Forbidden:
        raise _not_readable(owner, name) from None
    writer = await _writer(ctx, session, owner)
    head, _ = await ctx.forge.workflows.read_workflow_draft(writer.identity, workflow, MAIN_FILE)
    return writer.identity, workflow, head


@action
async def files(
    ctx: Context, session: Session, owner: str, name: str, path: str = ""
) -> tuple[TreeEntry, ...]:
    as_, workflow, head = await _files_head(ctx, session, owner, name)
    return await _listing(ctx, as_, workflow, head, path)


@action
async def version_files(
    ctx: Context, session: Session, ref: str, path: str = ""
) -> tuple[TreeEntry, ...]:
    """The files and folders directly under `path` that
    `<owner>/<name>@<version>` was frozen with, as the draft's are listed,
    read as the person signed in: anyone who may read the version may see
    what it ships with. `NotFound`, in the same words as the version
    itself, when there is no such version or they may not read it.
    """
    as_, workflow, at = await _version_at(ctx, session, ref)
    return await _listing(ctx, as_, workflow, at, path)


@action
async def version_download(ctx: Context, session: Session, ref: str, path: str) -> Door:
    """Where one file of `<owner>/<name>@<version>` is read whole, and what
    to present there as the person signed in, for the proxy to fetch it and
    stream it to them: a typed file and an upload alike, whatever its size.
    Read as they are, as `version_files` lists it, at the commit the
    version names and never at a commit given, so no draft is reached
    through it. `NotFound` as for `version_files`; `InvalidPath` for a path
    that is not plain. Whether the file is there is the forge's to answer
    when the proxy asks.
    """
    as_, workflow, at = await _version_at(ctx, session, ref)
    door = await ctx.forge.workflows.workflow_media_door(as_, workflow, at, check_path(path))
    log.info("workflows.download_opened", workflow=workflow, user_id=session.user_id)
    return door


@action
async def draft_download(ctx: Context, session: Session, owner: str, name: str, path: str) -> Door:
    """Where one file of `<owner>/<name>`'s draft is read whole, and what to
    present there, for the proxy to fetch it and stream it, as `files` lists
    it: at the draft's head, read by whoever may change the workflow.
    `NotFound` for someone who may not read the workflow and `Forbidden` for
    one who may read it but not change it, as for `files`; `InvalidPath`
    for a path that is not plain.
    """
    as_, workflow, head = await _files_head(ctx, session, owner, name)
    door = await ctx.forge.workflows.workflow_media_door(as_, workflow, head, check_path(path))
    log.info("workflows.download_opened", workflow=workflow, user_id=session.user_id)
    return door


async def _version_at(
    ctx: Context, session: Session, ref: str
) -> tuple[AsUser, WorkflowId, VersionId]:
    """The caller, the workflow and the commit its version stands at."""
    found = parse_workflow_ref(ref)
    as_ = await _as_user(ctx, session)
    try:
        workflow = await names.workflow_id(ctx, found)
        at = await ctx.forge.workflows.workflow_version(as_, workflow, found.version)
    except NotFound, Forbidden:
        raise _not_readable(found.owner, f"{found.name}@{found.version}") from None
    return as_, workflow, at


async def _listing(
    ctx: Context, as_: Identity, workflow: WorkflowId, at: VersionId, path: str
) -> tuple[TreeEntry, ...]:
    """The entries directly under `path` at the commit `at`, each file that
    may be an upload read to say what it holds.
    """
    folder = check_path(path) + "/" if path else ""
    listed = await ctx.forge.workflows.workflow_files(as_, workflow, at)
    entries: dict[str, TreeEntry] = {}
    for held, token in sorted(listed.tokens.items()):
        if not held.startswith(folder):
            continue
        rest = held[len(folder) :]
        if "/" in rest:
            directory = folder + rest.split("/", 1)[0]
            entries[directory] = TreeEntry(
                directory, EntryKind.DIRECTORY, forge=forge_writes(directory)
            )
        else:
            info = None
            if may_be_pointer(listed.sizes.get(held)):
                read = await ctx.forge.workflows.read_workflow_at(as_, workflow, at, held)
                info = upload_info(read.content)
            entries[held] = TreeEntry(
                held,
                EntryKind.FILE,
                size=listed.sizes.get(held),
                token=str(token),
                upload=info,
                version=at,
                forge=forge_writes(held),
            )
    return tuple(entries.values())


def _file_path(path: str) -> None:
    check_written_path(path)
    if forge_writes(path):
        kept = f"Unicon writes {path} from the workflow's steps, so it can't be edited."
        raise InvalidInputs(kept, errors=[{"input": path, "message": kept}])
    for part in path.split("/"):
        if problem := filename_problem(part):
            raise InvalidInputs(problem, errors=[{"input": path, "message": problem}])


async def _file_edits(
    ctx: Context, as_: AsUser, workflow: WorkflowId, changes: Mapping[str, Edit]
) -> dict[str, WrittenEdit]:
    rows = await uploads.workflow_uploads(
        ctx,
        as_.user_id,
        workflow,
        {edit.content.upload for edit in changes.values() if isinstance(edit.content, Uploaded)},
    )
    resolved: dict[str, WrittenEdit] = {}
    for path, edit in changes.items():
        _file_path(path)
        content = edit.content
        if content is None and edit.token is None:
            raise InvalidInputs(
                UNTOKENED_REMOVAL, errors=[{"input": path, "message": UNTOKENED_FILE}]
            )
        if isinstance(content, Uploaded):
            row = rows.get(content.upload)
            if (
                row is None
                or row.repo_path != path
                or row.status not in (UploadStatus.WAITING, UploadStatus.VERIFIED)
            ):
                raise InvalidInputs(
                    "There is no such upload for this workflow and path.",
                    errors=[{"input": path, "message": "There is no such upload."}],
                )
            if not await uploads.holds(ctx, WorkflowPlace(workflow), as_, row):
                raise UploadNotReady(
                    "The file has not finished uploading. Save again once it has.",
                    uploads=[str(row.id)],
                )
            row.status = UploadStatus.CONSUMED
            content = pointer_text(row.digest, row.size)
        elif content is not None:
            refuse_pointer(path, content)
        resolved[path] = WrittenEdit(content, edit.token)
    await ctx.db.flush()
    return resolved

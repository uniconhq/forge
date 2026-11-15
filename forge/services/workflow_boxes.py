"""A run workflow that uses another as a step, read and expanded where a
version or a text is checked (SIMPLER-CORE.md 7.4).

`files_at` lives here so a workflow's files and a box's files are read by
the same function, and the services that call it do not import each other
in a ring. `expand` reads every box as the person checking, refuses a
workflow that would hold itself or nest workflows more than `MAX_DEPTH`
deep, counts the 32 `use:` references of the whole expansion, and flattens
what it read into primitive steps.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from forge.domain.ci_files.main_file import (
    MAIN_FILE,
    MainFacts,
    PrimitiveUse,
    Use,
    WorkflowUse,
    called,
    pinned_images,
    read_request,
    steps_of,
    workflow_repo,
)
from forge.domain.errors import Forbidden, InvalidName, NotFound, Rejected
from forge.domain.identity import Identity
from forge.domain.ids import VersionId, WorkflowId
from forge.domain.primitives import PrimitiveDeclaration
from forge.domain.program_manifest import MAX_MANIFEST
from forge.domain.run_workflow import WorkflowFiles, manifest_paths
from forge.domain.types import Type, declared
from forge.domain.uploads import upload_info
from forge.domain.workflow_boxes import FlatWorkflow, flatten, over_cap
from forge.domain.workflow_definition import (
    MAX_USES,
    VALUES_FILE,
    RunWorkflow,
    WorkflowRef,
    parse_workflow_ref,
    run_workflow_of,
)
from forge.domain.workflows import MAX_DEPTH
from forge.domain.yaml_models import InvalidDefinition, Path, Problem, load_mapping
from forge.runtime.context import Context
from forge.services import names, primitives

_CANNOT_OPEN = "Unicon cannot open {use}: there is no such primitive or workflow at that version."


@dataclass(frozen=True, slots=True)
class PinnedUse:
    """One inner workflow version, in pin order from 1: the `use:` text, the
    workflow and commit it was read at, and the forge's own key for it."""

    use: str
    workflow: WorkflowId
    at: VersionId
    key: str


@dataclass(frozen=True, slots=True)
class Expanded:
    """What expanding a run workflow found. `flat` is none when the workflow
    would hold itself, nests workflows too deep, the expansion uses more than
    32 versions, or the flat list itself is refused. `primitives` is every
    primitive `use:` that did read, by its text. `inner_files` is each pin's files, from pin 1, and
    `pins` the workflow each of those pins was read from, in order,
    `requests` each inner workflow's request by its `use:`, and `images`
    each flat step's image as the `main.yml` holding it pins it.
    """

    flat: FlatWorkflow | None
    primitives: dict[str, PrimitiveDeclaration]
    inner_files: dict[int, WorkflowFiles]
    problems: list[Problem]
    pins: tuple[PinnedUse, ...] = ()
    requests: dict[str, dict[str, Any]] = field(default_factory=dict)
    images: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Use:
    """One distinct `use:` after it has been read once. `kind` is
    `primitive`, `workflow` or `bad`.
    """

    kind: str
    message: str | None = None
    key: str | None = None


async def request_at(
    ctx: Context, as_: Identity, workflow: WorkflowId, at: VersionId
) -> dict[str, Any]:
    """A workflow version's request, read back from its `main.yml` and
    values file. `ValueError` for files not of forge's shape."""
    return (await version_at(ctx, as_, workflow, at))[0]


async def version_at(
    ctx: Context, as_: Identity, workflow: WorkflowId, at: VersionId
) -> tuple[dict[str, Any], dict[str, str]]:
    """A workflow version's request and each primitive step's image its
    `main.yml` pins, by step id. `ValueError` for files not of forge's
    shape."""
    main = await ctx.forge.workflows.read_workflow_at(as_, workflow, at, MAIN_FILE)
    values = await ctx.forge.workflows.read_workflow_at(as_, workflow, at, VALUES_FILE)
    request = await read_files(ctx, as_, main.content, values.content)
    return request, pinned_images(main.content)


async def read_files(ctx: Context, as_: Identity, main: bytes, values: bytes) -> dict[str, Any]:
    """The request a workflow's `main.yml` and values file hold, each value
    typed into a nested workflow read as the type that workflow declares,
    read as `as_`; one that does not open is read as text."""
    types: dict[str, dict[str, Any]] = {}
    for use in called(main):
        if use in types:
            continue
        try:
            ref = parse_workflow_ref(use)
            inner = await names.workflow_id(ctx, ref)
            at = await ctx.forge.workflows.workflow_version(as_, inner, ref.version)
            held = await ctx.forge.workflows.read_workflow_at(as_, inner, at, VALUES_FILE)
            inputs = load_mapping("the workflow", held.content).get("inputs") or {}
        except InvalidName, NotFound, Forbidden, InvalidDefinition:
            continue
        types[use] = {
            name: found.get("type") if isinstance(found := declared(each), dict) else None
            for name, each in inputs.items()
        }
    return read_request(main, values, types)


async def files_at(
    ctx: Context, as_: Identity, workflow: WorkflowId, at: VersionId, definition: RunWorkflow
) -> WorkflowFiles:
    """The workflow's files at the commit `at`, read as `as_`, as making a
    version checks them and a task's save checks them again: every
    path with its size, and each one wired into a manifest port that is
    there. One listed that does not read as a file is left out, so the
    check refuses it as missing at the manifest port; one listed as over
    `MAX_MANIFEST` is never read.
    """
    listed = await ctx.forge.workflows.workflow_files(as_, workflow, at)
    paths = set(listed.tokens)
    manifests: dict[str, bytes] = {}
    oversized: set[str] = set()
    sizes = dict(listed.sizes)
    for path in sorted(manifest_paths(definition) & paths):
        if listed.sizes.get(path, 0) > MAX_MANIFEST:
            oversized.add(path)
            continue
        try:
            read = await ctx.forge.workflows.read_workflow_at(as_, workflow, at, path)
        except NotFound:
            paths.discard(path)
            continue
        content = read.content
        if info := upload_info(content):
            sizes[path] = info.size
            if info.size > MAX_MANIFEST:
                oversized.add(path)
                continue
            try:
                content = await ctx.forge.workflows.read_workflow_media(
                    as_, workflow, at, path, max_size=MAX_MANIFEST
                )
            except Rejected:
                oversized.add(path)
                continue
        manifests[path] = content
    sizes = {path: size for path, size in sizes.items() if path in paths}
    tokens = {path: token for path, token in listed.tokens.items() if path in paths}
    return WorkflowFiles(frozenset(paths), manifests, frozenset(oversized), sizes, tokens)


async def expand(
    ctx: Context,
    as_: Identity,
    workflow: RunWorkflow,
    *,
    own: WorkflowId | None,
    own_images: Mapping[str, str] | None = None,
    reading: bool = False,
) -> Expanded:
    """`workflow` expanded into primitive steps, read as `as_`. `own`, when
    a version is being made or a text is checked as a named workflow, is
    the first workflow on the path, so a box that uses it at any version
    is refused. `own_images` is what a version's `main.yml` pins, when
    `workflow` is a saved version's, and `reading` whether a publication is
    read back (`primitives.declaration`).
    """
    found: dict[str, PrimitiveDeclaration] = {}
    inners: dict[str, RunWorkflow] = {}
    requests: dict[str, dict[str, Any]] = {}
    images: dict[str, dict[str, str]] = {}
    pins: dict[str, int] = {}
    inner_files: dict[int, WorkflowFiles] = {}
    held: list[PinnedUse] = []
    seen: dict[str, _Use] = {}
    heights: dict[str, int] = {}
    problems: list[Problem] = []
    blocked = False
    outer_index = 0

    async def open_use(ref: WorkflowRef) -> _Use:
        use = str(ref)
        if use in seen:
            return seen[use]
        declaration, problem = await primitives.declaration(
            ctx, as_, ref, workflows=True, reading=reading
        )
        if declaration is not None:
            found[use] = declaration
            opened = _Use("primitive")
        elif problem is not None:
            opened = _Use("bad", problem)
        else:
            opened = await open_box(ref)
        seen[use] = opened
        return opened

    async def open_box(ref: WorkflowRef) -> _Use:
        use = str(ref)
        try:
            workflow_id = await names.workflow_id(ctx, ref)
            at = await ctx.forge.workflows.workflow_version(as_, workflow_id, ref.version)
            request, images[use] = await version_at(ctx, as_, workflow_id, at)
            key = await ctx.forge.workflows.workflow_key(workflow_id)
        except NotFound, Forbidden, ValueError:
            return _Use("bad", _CANNOT_OPEN.format(use=use))
        definition = run_workflow_of(request)
        requests[use] = request
        pin = len(pins) + 1
        pins[use] = pin
        inners[use] = definition
        inner_files[pin] = await files_at(ctx, as_, workflow_id, at, definition)
        held.append(PinnedUse(use, workflow_id, at, key))
        return _Use("workflow", key=key)

    async def descend(
        definition: RunWorkflow, prefix: str, on_path: tuple[str, ...], depth: int
    ) -> int:
        """Walk the steps of a workflow `depth` calls below the one checked,
        and return how many calls deep its own steps go.
        """
        nonlocal blocked, outer_index
        height = 0
        for index, step in enumerate(definition.steps):
            if not prefix:
                outer_index = index
            step_path = f"{prefix}/{step.id}" if prefix else step.id
            use = str(step.use)
            opened = await open_use(step.use)
            at: Path = ("steps", outer_index, "use")
            if opened.kind == "workflow" and opened.key in on_path:
                problems.append(
                    Problem(
                        path=at,
                        message=(
                            f"`{step_path}` uses {step.use}, and {step.use.owner}/{step.use.name} "
                            "is already on that path, so the workflow would hold itself."
                        ),
                        step=step_path,
                    )
                )
                blocked = True
                continue
            if opened.kind == "bad":
                message = opened.message or ""
                if prefix:
                    message = f"`{step_path}`: {message}"
                problems.append(Problem(path=at, message=message))
                continue
            if opened.kind != "workflow":
                continue
            deep = depth + 1 + heights.get(use, 0)
            if deep > MAX_DEPTH:
                problems.append(
                    Problem(
                        path=at,
                        message=(
                            f"`{step_path}` uses {step.use}, which nests workflows {deep} deep, "
                            f"and a workflow may nest them at most {MAX_DEPTH} deep."
                        ),
                        step=step_path,
                    )
                )
                blocked = True
                continue
            if use not in heights:
                assert opened.key is not None
                heights[use] = await descend(
                    inners[use], step_path, (*on_path, opened.key), depth + 1
                )
            height = max(height, 1 + heights[use])
        return height

    on_path: tuple[str, ...] = ()
    if own is not None:
        on_path = (await ctx.forge.workflows.workflow_key(own),)
    await descend(workflow, "", on_path, 0)
    if len(seen) > MAX_USES:
        problem = over_cap(len(seen))
        if problem is not None:
            problems.append(problem)
        blocked = True
    if blocked:
        return Expanded(None, found, inner_files, problems, tuple(held), requests)
    flat = flatten(workflow, inners, pins)
    if isinstance(flat, list):
        return Expanded(None, found, inner_files, [*problems, *flat], tuple(held), requests)
    pinned: dict[str, str] = {}
    if own_images is not None:
        for step in flat.workflow.steps:
            *boxes, last = step.id.split("/")
            held_by, pinning = workflow, own_images
            for box in boxes:
                use = str(next(each.use for each in held_by.steps if each.id == box))
                held_by, pinning = inners[use], images[use]
            pinned[step.id] = pinning[last]
    return Expanded(flat, found, inner_files, problems, tuple(held), requests, pinned)


def primitive_use(declaration: PrimitiveDeclaration) -> PrimitiveUse:
    """What a primitive version gives its job; it runs code in boxes, so on
    an exec machine, when it declares limits. Its forms' ports are one set:
    a port has the same type in every form that has it."""
    boxed = declaration.limits is not None or bool(declaration.forms)
    ports: dict[str, Any] = {}
    for inputs in (declaration.inputs, *(form.inputs for form in declaration.forms.values())):
        for name, port in inputs.items():
            ports[name] = (
                {inner: each.type.value for inner, each in (port.inputs or {}).items()}
                if port.type is Type.PROGRAMS
                else port.type.value
            )
    return PrimitiveUse(declaration.image, declaration.command, declaration.cache, boxed, ports)


async def main_facts(
    ctx: Context, as_: Identity, workflow: WorkflowId, request: Mapping[str, Any]
) -> MainFacts:
    """What building the workflow's `main.yml` needs: each `use:` resolved,
    as far as it resolves, read as `as_`; one that does not is left out."""
    uses: dict[str, Use] = {}
    for _, use, _ in steps_of(request):
        if use in uses:
            continue
        try:
            ref = parse_workflow_ref(use)
        except InvalidName:
            continue
        declaration, problem = await primitives.declaration(ctx, as_, ref, workflows=True)
        if declaration is not None:
            uses[use] = primitive_use(declaration)
        elif problem is None:
            try:
                called = await names.workflow_id(ctx, ref)
                at = await ctx.forge.workflows.workflow_version(as_, called, ref.version)
            except NotFound, Forbidden:
                continue
            uses[use] = WorkflowUse(workflow_repo(called), str(at))
    return MainFacts(workflow_repo(workflow), uses)

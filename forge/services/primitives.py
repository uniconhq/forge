"""The platform's primitives as a workflow reads them: the declaration a
step's `use:` names, read at its version as the person whose save or check
needs it, and every primitive the platform holds at each of its versions,
for the editor's palette. `unicon/compile`, every version, and
`unicon/exec@v1` to `v3` are retired, since `unicon/exec@v4` compiles what it runs:
a step naming one is refused, and the palette lists one a forge that was
never reset still holds with no declaration and why.
"""

from dataclasses import dataclass

from forge.domain.ci_files.main_file import MAIN_FILE
from forge.domain.errors import Forbidden, NotFound
from forge.domain.identity import AsUser, Identity
from forge.domain.port_values import natural
from forge.domain.primitives import PrimitiveDeclaration, parse_primitive
from forge.domain.roles import PRIMITIVE_OWNER, primitive_id_of
from forge.domain.run_plan import BOXED, RETIRED, retired
from forge.domain.run_plan.records import implicit_inputs
from forge.domain.sessions import Session
from forge.domain.workflow_definition import WorkflowRef
from forge.domain.yaml_models import InvalidDefinition
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import names, sessions

WITHDRAWN = (
    "The primitive {use} runs an image the platform has withdrawn. Use a version of it "
    "with a fixed image."
)
CACHED = (
    "The primitive {use} reads the task's files through the machine's cache, but only "
    "primitives that run programs in boxes may, such as unicon/exec."
)
"""Only exec writes the machine's `/cache` (Decision 21)."""


async def declaration(
    ctx: Context, as_: Identity, use: WorkflowRef, *, workflows: bool = False, reading: bool = False
) -> tuple[PrimitiveDeclaration | None, str | None]:
    """The declaration a `use:` names, or what is wrong with it. A `use:` that
    names a workflow the reader can read is refused as not a primitive, and
    one they cannot read is refused naming it. With `workflows`, a workflow
    they can read is a box and the answer is `(None, None)`. A primitive
    whose image the platform has withdrawn (`Settings.withdrawn_images`) is
    refused, so nothing new is saved to run it, unless `reading` a
    publication back, whose grading's start refuses it instead; and so are a
    retired one (`RETIRED`) and one reading the cache that runs no boxes
    (`CACHED`).
    """
    if retired(use.owner, use.name, use.version):
        return None, RETIRED
    primitive = primitive_id_of(use)
    if primitive is not None:
        try:
            text = await ctx.forge.primitives.read_declaration(as_, primitive, use.version)
        except NotFound, Forbidden:
            pass
        else:
            try:
                found = parse_primitive(text)
            except InvalidDefinition as invalid:
                return None, f"Unicon cannot read the primitive {use}. {invalid.detail}"
            if not reading and ctx.settings.withdraws(found.image):
                return None, WITHDRAWN.format(use=use)
            if found.cache and f"{use.owner}/{use.name}" not in BOXED:
                return None, CACHED.format(use=use)
            return found, None
    try:
        await ctx.forge.workflows.read_workflow_file(
            as_, await names.workflow_id(ctx, use), use.version, MAIN_FILE
        )
    except NotFound, Forbidden:
        return None, (
            f"Unicon cannot open {use}: there is no such primitive or workflow at that version."
        )
    if workflows:
        return None, None
    return None, f"{use} is a workflow, and a step can only use a primitive."


@dataclass(frozen=True, slots=True)
class PrimitiveVersion:
    """One version of a primitive as the palette shows it: its reference,
    `unicon/<name>@<version>`, and its declaration, or none with the reason
    when the version is in a format the platform no longer reads, so the
    palette leaves it out of what a step may use.
    """

    name: str
    version: str
    declaration: PrimitiveDeclaration | None
    problem: str | None = None

    @property
    def ref(self) -> str:
        return f"{PRIMITIVE_OWNER}/{self.name}@{self.version}"

    @property
    def automatic_inputs(self) -> frozenset[str]:
        return implicit_inputs(self.ref)


@action
async def listing(ctx: Context, session: Session) -> tuple[PrimitiveVersion, ...]:
    """Every primitive the platform holds at every version, by name and then
    version in natural order, each with its declaration, read as the person
    signed in, a retired one with none and why. Every primitive is public,
    so a session is all it needs.
    """
    as_ = AsUser(session.user_id, await sessions.credential_for(ctx, session.id))
    found: list[PrimitiveVersion] = []
    for primitive in sorted(await ctx.forge.primitives.list_primitives(), key=lambda p: p.name):
        for version in sorted(primitive.versions, key=natural):
            if retired(PRIMITIVE_OWNER, primitive.name, version):
                found.append(PrimitiveVersion(primitive.name, version, None, RETIRED))
                continue
            try:
                text = await ctx.forge.primitives.read_declaration(as_, primitive.id, version)
            except NotFound, Forbidden:
                problem = (
                    "Unicon cannot read the settings of "
                    f"{PRIMITIVE_OWNER}/{primitive.name}@{version}."
                )
                found.append(PrimitiveVersion(primitive.name, version, None, problem))
                continue
            try:
                found.append(PrimitiveVersion(primitive.name, version, parse_primitive(text)))
            except InvalidDefinition as invalid:
                found.append(PrimitiveVersion(primitive.name, version, None, invalid.detail))
    return tuple(found)

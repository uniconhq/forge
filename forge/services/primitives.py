"""exec, the one primitive, as a workflow reads it: the declaration of the
exec forge ships with for a step whose `use:` is `unicon/exec`, and the
same for the editor's palette. A `use:` that names anything else is a
workflow, or refused.
"""

from dataclasses import dataclass

from forge.domain.ci_files.main_file import MAIN_FILE
from forge.domain.errors import Forbidden, NotFound
from forge.domain.identity import Identity
from forge.domain.primitives import PrimitiveDeclaration, exec_declaration
from forge.domain.run_plan.records import EXEC_IMPLICIT, EXEC_USE
from forge.domain.sessions import Session
from forge.domain.workflow_definition import EXEC, WorkflowRef
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import names


async def declaration(
    ctx: Context, as_: Identity, use: WorkflowRef, *, workflows: bool = False
) -> tuple[PrimitiveDeclaration | None, str | None]:
    """exec's declaration for `unicon/exec`, or what is wrong with the
    `use:`. One that names a workflow the reader can read is refused as not
    a primitive, and one they cannot read is refused naming it. With
    `workflows`, a workflow they can read is a box and the answer is
    `(None, None)`.
    """
    if use == EXEC:
        return exec_declaration(), None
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
class Primitive:
    """exec as the palette shows it: the reference a step uses it by, its
    name, the id a new step takes, and its declaration."""

    ref: str
    name: str
    declaration: PrimitiveDeclaration

    @property
    def automatic_inputs(self) -> frozenset[str]:
        return EXEC_IMPLICIT


@action
async def listing(ctx: Context, session: Session) -> tuple[Primitive, ...]:
    """The primitives a step may use: exec alone. Every primitive is public,
    so a session is all it needs."""
    return (Primitive(EXEC_USE, EXEC.name, exec_declaration()),)

"""The inputs a workflow declares, as a task's form shows them, each enum
option with the name people know it by."""

from dataclasses import dataclass

from forge.domain.environment.tools import language_name
from forge.domain.primitives import PROGRAMS
from forge.domain.run_plan.environment_plan import LANGUAGE
from forge.domain.submissions import Option
from forge.domain.workflow_definition import EXEC, RunWorkflow, whole_reference


@dataclass(frozen=True, slots=True)
class DeclaredInput:
    """One input a workflow declares, as the task form shows it: its id, its
    type, its options on an enum, whether a task may leave it out, and the
    title, line of help and unit the workflow gives the organiser for it,
    each none when it gives none. Who gives it, and whether it repeats, are
    the task's (SIMPLER-CORE.md 8), so the form reads each as given once by
    the task until it says. A workflow gives no defaults: an entrant input's
    `default` is the task's, in `task.yaml`. An option of an input that gives
    a program's language is named as a language.
    """

    id: str
    type: str
    options: tuple[Option, ...] | None
    optional: bool
    title: str | None = None
    help: str | None = None
    unit: str | None = None


def _language_inputs(flat: RunWorkflow) -> set[str]:
    """The inputs given to a program's language, in `flat`, the workflow
    with its boxes opened."""
    found: set[str] = set()
    for step in flat.steps:
        if str(step.use) != str(EXEC):
            continue
        programs = step.with_.get(PROGRAMS)
        for given in [step.with_, *(programs.values() if isinstance(programs, dict) else ())]:
            language = given.get(LANGUAGE) if isinstance(given, dict) else None
            read = whole_reference(language) if isinstance(language, str) else None
            if read is not None and read.kind == "inputs":
                found.add(read.name)
    return found


def declared_inputs(workflow: RunWorkflow, flat: RunWorkflow | None) -> tuple[DeclaredInput, ...]:
    """Each input `workflow` declares, in its order; `flat` is it with its
    boxes opened, none when a box does not read."""
    languages = _language_inputs(flat) if flat is not None else set()
    return tuple(
        DeclaredInput(
            id=name,
            type=declared.type.value,
            options=None
            if declared.options is None
            else tuple(
                Option(option, language_name(option) if name in languages else option)
                for option in declared.options
            ),
            optional=declared.optional,
            title=declared.title,
            help=declared.help,
            unit=declared.unit,
        )
        for name, declared in workflow.inputs.items()
    )

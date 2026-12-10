"""The save of a task, which is also how it is published.

A save checks the task request over its files (`planning`), builds forge's
files from it, and writes one publication when the check passes. `guards`
refuses a save that must not write, `checking` adds a save's refusals to
the plan, `effect` says what a publication changes, `writing` writes it,
`save_flow` runs those steps, and `listing` reads the publications. See
TASK-FORMAT.md section 2 and SIMPLER-CORE.md.
"""

from forge.domain.declared_inputs import DeclaredInput
from forge.services.planning import Checked
from forge.services.task_save.checking import check
from forge.services.task_save.guards import shown_now
from forge.services.task_save.listing import list_publications
from forge.services.task_save.records import (
    CHANGED_CONTENT,
    LANDED_UNDER,
    PIN_ANSWER,
    PIN_MOVED,
    SAVE_MESSAGE,
    Draft,
    Preparing,
    Published,
    RequestEdit,
)
from forge.services.task_save.save_flow import restore, save
from forge.services.task_save.stored_facts import RUNS_UNREAD
from forge.services.task_save.task_form import WorkflowForm, workflow_form

__all__ = [
    "CHANGED_CONTENT",
    "LANDED_UNDER",
    "PIN_ANSWER",
    "PIN_MOVED",
    "RUNS_UNREAD",
    "SAVE_MESSAGE",
    "Checked",
    "DeclaredInput",
    "Draft",
    "Preparing",
    "Published",
    "RequestEdit",
    "WorkflowForm",
    "check",
    "list_publications",
    "restore",
    "save",
    "shown_now",
    "workflow_form",
]

import hashlib
import json

from forge.domain.run_task import RunTask

RUNS_UNREAD = (
    "Unicon cannot work out the latest publication's runs again, so this save cannot keep what "
    "entrants give the same. Ask Unicon's operators."
)


def _marks_digest(task: RunTask | None) -> str:
    """A short digest of the columns `task` marks self-reported and the
    inputs that mark each, and of the values reading them and those `show`
    lists, which a confirmation of them carries back.
    """
    marks = task.self_reported if task is not None else {}
    values = sorted(task.self_reported_values()) if task is not None else []
    shown = sorted(task.self_reported_shown()) if task is not None else []
    text = json.dumps(
        [{name: sorted(inputs) for name, inputs in sorted(marks.items())}, values, shown]
    )
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _hiding_digest(lines: tuple[str, ...]) -> str:
    """Bind a save's confirmation to the exposure warnings actually shown."""
    return hashlib.sha256(json.dumps(lines).encode()).hexdigest()[:16]

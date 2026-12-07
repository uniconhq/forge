"""Read the lock `task.yaml` holds and wire each exec step's own languages."""

import json
from collections.abc import Mapping
from dataclasses import replace

from forge.domain.environment import (
    PLATFORMS,
    Asked,
    EnvironmentLock,
    LanguageLock,
    Locked,
    fingerprint,
    reused,
)
from forge.domain.ids import TaskId, VersionId
from forge.domain.run_plan import Snapshot, compared_of
from forge.domain.run_plan.environment_plan import with_environment
from forge.domain.run_task.models import EntrantInput
from forge.runtime.context import Context
from forge.services import task_files


def anticipated(
    snapshot: Snapshot,
    asked: Asked,
    entrant: Mapping[str, EntrantInput],
    previous: EnvironmentLock | None = None,
) -> Snapshot:
    """Compare unresolved requirements conservatively, never writing the provisional lock."""

    def one(name: str, entry: dict[str, object]) -> dict[str, LanguageLock]:
        waiting = LanguageLock(
            asked=entry,
            picked="preparing",
            fingerprint=fingerprint([json.dumps(entry, sort_keys=True)]),
        )
        return reused(previous, name, entry) or dict.fromkeys(PLATFORMS, waiting)

    sets: dict[str, Locked] = {}
    for key, environment in asked.items():
        languages = {name: one(name, entry) for name, entry in environment.requirements().items()}
        sets[key] = {
            platform: {name: locked[platform] for name, locked in languages.items()}
            for platform in PLATFORMS
        }
    lock = EnvironmentLock(sets=sets)
    assert snapshot.plan is not None
    plan = with_environment(snapshot.plan, lock, entrant)
    return replace(snapshot, plan=plan, compared=compared_of(plan))


async def at(ctx: Context, task: TaskId, version: VersionId) -> EnvironmentLock | None:
    """The task's `lock.json` at `version`."""
    lock = (await task_files.read_at(ctx, task, version)).lock
    return EnvironmentLock.model_validate(lock) if lock is not None else None

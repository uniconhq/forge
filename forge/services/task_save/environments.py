"""Read the lock `task.yaml` holds and wire each exec step's own languages."""

import json
from collections.abc import Mapping
from dataclasses import replace

from forge.domain.environment import (
    PLATFORMS,
    Environment,
    EnvironmentLock,
    LanguageLock,
    fingerprint,
)
from forge.domain.ids import TaskId, VersionId
from forge.domain.run_plan import Snapshot, compared_of
from forge.domain.run_plan.environment_plan import with_environment
from forge.domain.run_task.models import EntrantInput
from forge.runtime.context import Context
from forge.services import task_files


def anticipated(
    snapshot: Snapshot,
    asked: Environment,
    entrant: Mapping[str, EntrantInput],
    previous: EnvironmentLock | None = None,
) -> Snapshot:
    """Compare unresolved requirements conservatively, never writing the provisional lock."""
    languages = {
        name: LanguageLock(
            asked=entry,
            picked="preparing",
            fingerprint=fingerprint([json.dumps(entry, sort_keys=True)]),
        )
        for name, entry in asked.requirements().items()
    }
    lock = EnvironmentLock(
        platforms={
            platform: {
                name: old
                if (
                    previous is not None
                    and (old := previous.platforms.get(platform, {}).get(name)) is not None
                    and old.conda
                    and old.asked == entry.asked
                )
                else entry
                for name, entry in languages.items()
            }
            for platform in PLATFORMS
        }
    )
    assert snapshot.plan is not None
    plan = with_environment(snapshot.plan, lock, entrant)
    return replace(snapshot, plan=plan, compared=compared_of(plan))


async def at(ctx: Context, task: TaskId, version: VersionId) -> EnvironmentLock | None:
    """The task's `lock.json` at `version`."""
    lock = (await task_files.read_at(ctx, task, version)).lock
    return EnvironmentLock.model_validate(lock) if lock is not None else None

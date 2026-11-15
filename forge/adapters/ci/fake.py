"""The CI in memory: its grading area over its own records, sharing the
world's clock, record of calls and outage switch with the other fakes.

Each run it starts is kept with what it was started with, waiting for a
machine until a test moves it: `begin` has a machine begin it, `end`
ends it with a status, `forget` makes it answer 404, and `upload` adds an
artifact, which `expire` marks expired. Each status change is the run's
last change. Another org's account finds nothing, as on Forgejo, and the
artifacts are listed newest first. `refuse_starts` makes that many starts
answer without a run, and `lose_start_answer` starts the next run and then
fails as if its answer were lost.
"""

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime

from forge.adapters.fake_world import FakeWorld
from forge.adapters.ids import parse_publication, parse_submission, parse_task
from forge.domain.errors import NotFound, Rejected, Unavailable
from forge.domain.grading import Artifact, Dispatch, Run, RunInput, RunState
from forge.domain.identity import PLATFORM, AsOrgAccount, OrgAccountRef
from forge.domain.ids import OrgId, RunId, TaskId

CHUNK = 64 * 1024

WAITING = "waiting"
RUNNING = "running"


@dataclass
class StartedRun:
    """A run the fake CI started: what it was started with, its `run`
    input as sent, its number among its task's runs, its status, when a
    machine began it and when its status last changed, and its artifacts
    by id.
    """

    task: TaskId
    dispatch: Dispatch
    run: RunInput
    text: str
    number: int
    updated: datetime
    status: str = WAITING
    started: datetime | None = None
    gone: bool = False
    artifacts: dict[int, tuple[Artifact, bytes]] = field(default_factory=dict)


class FakeCi:
    """The CI's records, which a test reads and turns as `fake.ci`, and its
    grading area over them.
    """

    def __init__(self, world: FakeWorld) -> None:
        self.runs: dict[RunId, StartedRun] = {}
        self.checkout_keys: dict[OrgId, str] = {}
        self.refuse_starts = 0
        self.lose_start_answer = False
        self._artifacts = 0
        self._world = world
        self.grading = FakeGrading(self, world)

    async def aclose(self) -> None:
        return None

    def begin(self, run: RunId) -> None:
        """A machine begins the run now."""
        found = self.runs[run]
        found.status = RUNNING
        found.started = found.updated = self._world.clock.now()

    def end(self, run: RunId, status: str = "success") -> None:
        """The run ends now as `status`."""
        found = self.runs[run]
        found.status = status
        found.updated = self._world.clock.now()

    def forget(self, run: RunId) -> None:
        """The CI no longer has the run."""
        self.runs[run].gone = True

    def upload(self, run: RunId, name: str, content: bytes) -> int:
        """The run uploads the artifact `name`; its id."""
        self._artifacts += 1
        made = Artifact(self._artifacts, name, len(content))
        self.runs[run].artifacts[made.id] = (made, content)
        return made.id

    def expire(self, run: RunId, name: str) -> None:
        """The run's artifact `name` expires."""
        found = self.runs[run].artifacts
        for key, (artifact, content) in list(found.items()):
            if artifact.name == name:
                found[key] = (Artifact(key, name, artifact.size, expired=True), content)


class FakeGrading:
    def __init__(self, ci: FakeCi, world: FakeWorld) -> None:
        self._ci = ci
        self._world = world

    async def set_up_org(self, org: OrgId, account: OrgAccountRef) -> None:
        self._world.record("set_up_org", PLATFORM, org=org, username=account.username)
        self._world.check_up()
        self._ci.checkout_keys[org] = account.username

    async def tear_down_org(self, org: OrgId) -> None:
        self._world.record("tear_down_org", PLATFORM, org=org)
        self._world.check_up()
        self._ci.checkout_keys.pop(org, None)

    async def start(self, as_: AsOrgAccount, row: Dispatch, run: RunInput) -> Run:
        self._world.record(
            "start",
            as_,
            grading=row.grading,
            publication=row.publication,
            workflow=row.workflow,
            early=tuple(run.early),
            exec_slot=run.exec_slot,
        )
        self._world.check_up()
        task = parse_publication(row.publication)[0]
        if as_.org != task.org:
            raise NotFound(f"no task {task.id} for {as_.org}")
        if self._ci.refuse_starts > 0:
            self._ci.refuse_starts -= 1
            raise Rejected("the CI answered without a run")
        repo, commit = "", ""
        if row.submission is not None and row.submission_version is not None:
            workspace, name, _ = parse_submission(row.submission)
            repo = f"{workspace.org}/{workspace.submission_repo(name)}"
            commit = str(row.submission_version)
        try:
            text = run.text(repo, commit)
        except ValueError as exc:
            raise Rejected(str(exc)) from None
        number = 1 + sum(1 for found in self._ci.runs.values() if found.task == task.id)
        made = RunId(str(len(self._ci.runs) + 1))
        self._ci.runs[made] = StartedRun(task.id, row, run, text, number, self._world.clock.now())
        if self._ci.lose_start_answer:
            self._ci.lose_start_answer = False
            raise Unavailable("the CI's answer to the start was lost")
        return Run(made, number)

    async def run_state(self, as_: AsOrgAccount, task: TaskId, run: RunId) -> RunState:
        self._world.record("run_state", as_, task=task, run=run)
        held = self._held(as_, task, run)
        return RunState(held.status, held.started, held.updated)

    async def artifacts(self, as_: AsOrgAccount, task: TaskId, run: RunId) -> list[Artifact]:
        self._world.record("artifacts", as_, task=task, run=run)
        # Newest first, as Forgejo lists them.
        held = self._held(as_, task, run).artifacts.values()
        return [artifact for artifact, _ in reversed(held)]

    async def artifact_zip(
        self, as_: AsOrgAccount, task: TaskId, artifact: int
    ) -> AsyncGenerator[bytes]:
        self._world.record("artifact_zip", as_, task=task, artifact=artifact)
        self._world.check_up()
        if as_.org != parse_task(task).org:
            raise NotFound(f"no artifact {artifact}")
        for held in self._ci.runs.values():
            if held.task == task and not held.gone and artifact in held.artifacts:
                found, content = held.artifacts[artifact]
                if found.expired:
                    break
                for offset in range(0, len(content), CHUNK):
                    yield content[offset : offset + CHUNK]
                return
        raise NotFound(f"no artifact {artifact}")

    def _held(self, as_: AsOrgAccount, task: TaskId, run: RunId) -> StartedRun:
        self._world.check_up()
        held = self._ci.runs.get(run)
        if held is None or held.gone or held.task != task or as_.org != parse_task(task).org:
            raise NotFound(f"no run {run}")
        return held

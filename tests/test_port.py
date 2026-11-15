"""The port speaks the platform's words, every implementation satisfies every
area, and every error code is unique; and the grading area behaves as the
port says on every CI behind it: a run started once per grading, numbered
among its task's runs and only by its org's account, with its `run` input
within its cap; where a run is, its status, start and last change, read
for its task, and a run it no longer has not found; and a run's artifacts
listed, each zip read within its cap, an expired one gone.
"""

import inspect
import json
import re
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import pytest

from forge import port
from forge.adapters.cached import CachedForge
from forge.adapters.fakes import FakeForge
from forge.adapters.ids import TaskRef, WorkspaceRef, publication_id, submission_id
from forge.domain import errors
from forge.domain.errors import NotFound, Rejected, Unavailable, UniconError
from forge.domain.grading import (
    DISPATCH_INPUT_MAX,
    GRADE_FILE,
    MACHINE_WAIT,
    SAVE_FILE,
    Dispatch,
    RunInput,
    RunState,
)
from forge.domain.identity import AsOrgAccount, OrgAccountRef
from forge.domain.ids import OrgId, RunId, TaskId, VersionId
from forge.domain.names import EntrantOwner
from forge.port import Forge
from forge.testing import FakeClock
from tests.adapters.ci.fake_forgejo import FakeForgejo

HOST_WORDS = re.compile(
    r"\b(repo|repos|repository|repositories|tag|tags|team|teams|pipeline|pipelines"
    r"|issue|issues|collaborator|collaborators|branch|branches|webhook|topic)\b",
    re.I,
)

AREAS = {
    "identity": port.IdentityPort,
    "orgs": port.OrgPort,
    "content": port.ContentPort,
    "workspaces": port.WorkspacePort,
    "threads": port.ThreadPort,
    "workflows": port.WorkflowPort,
    "primitives": port.PrimitivePort,
    "grading": port.GradingPort,
    "objects": port.ObjectStore,
    "uploads": port.UploadPort,
}


def test_the_port_names_nothing_of_the_host() -> None:
    for module in Path(inspect.getfile(port)).parent.glob("*.py"):
        source = module.read_text(encoding="utf-8")
        found = HOST_WORDS.search(source)
        assert found is None, f"{module.name}: {found.group(0) if found else ''}"


@pytest.mark.parametrize("forge", [FakeForge(), CachedForge(FakeForge(), enabled=True)])
def test_every_area_operation_is_implemented(forge: object) -> None:
    assert isinstance(forge, Forge)
    for area, protocol in AREAS.items():
        implementation = getattr(forge, area)
        missing = [
            name
            for name in _operations(protocol)
            if not callable(getattr(implementation, name, None))
        ]
        assert missing == [], f"{type(forge).__name__}.{area} lacks {missing}"


def test_every_error_code_is_unique() -> None:
    codes = [
        cls.code
        for cls in vars(errors).values()
        if inspect.isclass(cls)
        and issubclass(cls, UniconError)
        and cls
        not in (
            UniconError,
            errors.PortError,
            errors.ServiceError,
            errors.RegistrationRefused,
            errors.SubmitRefused,
        )
    ]
    assert len(codes) == len(set(codes))


def _operations(protocol: type) -> list[str]:
    return [
        name
        for name, member in inspect.getmembers(protocol)
        if not name.startswith("_") and inspect.isfunction(member)
    ]


# The grading area, on every CI behind it

ISLANDS = TaskRef("acme", "spring", "islands")
OTHER = TaskRef("acme", "spring", "other")
ACME = AsOrgAccount("acme", forge_token="acme-token")
RUN = RunInput(["r1"], [], "small", {"solution": 5}, {"solution": 256})
ENTRANT = WorkspaceRef("acme", "spring", EntrantOwner(uuid.UUID(int=1)))


class Ci(Protocol):
    unavailable: bool

    @property
    def grading(self) -> port.GradingPort: ...


class Started(Protocol):
    @property
    def text(self) -> str: ...


class Machines(Protocol):
    @property
    def runs(self) -> Mapping[RunId, Started]: ...

    @property
    def checkout_keys(self) -> Mapping[OrgId, str]: ...

    def begin(self, run: RunId) -> None: ...

    def end(self, run: RunId, status: str = "success") -> None: ...

    def forget(self, run: RunId) -> None: ...

    def upload(self, run: RunId, name: str, content: bytes) -> int: ...

    def expire(self, run: RunId, name: str) -> None: ...


@pytest.fixture(params=["fake", "forgejo"])
def ci(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[tuple[Ci, Machines]]:
    """A CI behind the grading area, and what moves its runs along as its
    machines would: the in-memory CI, and the Forgejo adapter over Forgejo's
    API in memory."""
    if request.param == "fake":
        forge = FakeForge(clock=clock)
        yield forge, forge.ci
    else:
        forgejo = FakeForgejo(clock)
        yield forgejo, forgejo


def _dispatch(task: TaskRef = ISLANDS, number: int = 1, *, save: bool = False) -> Dispatch:
    return Dispatch(
        grading=uuid.uuid4(),
        org=OrgId(task.org),
        publication=publication_id(task, number),
        workflow=SAVE_FILE if save else GRADE_FILE,
        submission=None if save else submission_id(ENTRANT, task.task, 1),
        submission_version=None if save else VersionId("0" * 40),
    )


async def test_a_run_is_numbered_among_its_tasks_runs(
    ci: tuple[Ci, Machines],
) -> None:
    forge, _ = ci

    first = await forge.grading.start(ACME, _dispatch(), RUN)
    other = await forge.grading.start(ACME, _dispatch(OTHER), RUN)
    second = await forge.grading.start(ACME, _dispatch(save=True), RUN)

    assert (first.number, other.number, second.number) == (1, 1, 2)
    assert len({first.id, other.id, second.id}) == 3


async def test_only_the_orgs_own_account_starts_its_run(ci: tuple[Ci, Machines]) -> None:
    forge, _ = ci

    with pytest.raises(NotFound):
        await forge.grading.start(
            AsOrgAccount("other", forge_token="other-token"), _dispatch(), RUN
        )


async def test_a_run_input_names_the_submission_and_a_slot_and_stays_within_its_cap(
    ci: tuple[Ci, Machines],
) -> None:
    forge, machines = ci

    run = await forge.grading.start(ACME, _dispatch(), RUN)
    saved = await forge.grading.start(ACME, _dispatch(save=True), RUN)

    given = json.loads(machines.runs[run.id].text)
    assert given == {
        "submission_repo": f"acme/{ENTRANT.submission_repo('islands')}",
        "submission_commit": "0" * 40,
        "exec_slot": "small",
        "minutes": {"solution": 5},
        "memory": {"solution": 256},
        "runs": ["r1"],
        "early": [],
    }
    assert json.loads(machines.runs[saved.id].text)["submission_repo"] == ""
    many = {f"step-{index}": 5 for index in range(DISPATCH_INPUT_MAX // 10)}
    with pytest.raises(Rejected):
        await forge.grading.start(ACME, _dispatch(), replace(RUN, minutes=many))
    with pytest.raises(Rejected):
        await forge.grading.start(ACME, _dispatch(), replace(RUN, exec_slot="small }}"))


async def test_a_run_waits_begins_and_ends_each_a_change(
    ci: tuple[Ci, Machines], clock: FakeClock
) -> None:
    forge, machines = ci
    run = await forge.grading.start(ACME, _dispatch(), RUN)
    made = clock.now()

    async def state() -> RunState:
        return await forge.grading.run_state(ACME, ISLANDS.id, run.id)

    assert await state() == RunState("waiting", None, made)
    clock.advance(timedelta(minutes=1))
    machines.begin(run.id)
    begun = clock.now()
    assert await state() == RunState("running", begun, begun)
    clock.advance(timedelta(minutes=1))
    machines.end(run.id, "failure")
    ended = await state()
    assert ended == RunState("failure", begun, clock.now())
    assert ended.ended(clock.now())


def test_a_run_has_ended_once_done_or_quiet_for_the_machine_wait() -> None:
    now = datetime(2026, 11, 14, tzinfo=UTC)

    assert not RunState("running", now, now).ended(now + MACHINE_WAIT - timedelta(seconds=1))
    assert RunState("running", now, now).ended(now + MACHINE_WAIT)
    assert not RunState("blocked", now, now).ended(now)
    for done in ("success", "failure", "cancelled", "skipped"):
        assert RunState(done, now, now).ended(now)


async def test_a_run_is_read_for_its_own_task_by_its_orgs_account_and_a_forgotten_one_is_not_found(
    ci: tuple[Ci, Machines],
) -> None:
    forge, machines = ci
    run = await forge.grading.start(ACME, _dispatch(), RUN)

    with pytest.raises(NotFound):
        await forge.grading.run_state(ACME, OTHER.id, run.id)
    outsider = AsOrgAccount("other", forge_token="other-token")
    with pytest.raises(NotFound):
        await forge.grading.run_state(outsider, ISLANDS.id, run.id)
    with pytest.raises(NotFound):
        await forge.grading.artifacts(outsider, ISLANDS.id, run.id)
    machines.forget(run.id)
    with pytest.raises(NotFound):
        await forge.grading.run_state(ACME, ISLANDS.id, run.id)
    with pytest.raises(NotFound):
        await forge.grading.artifacts(ACME, ISLANDS.id, run.id)


async def _zip_of(forge: Ci, task: TaskId, artifact: int) -> bytes:
    return b"".join([chunk async for chunk in forge.grading.artifact_zip(ACME, task, artifact)])


async def test_a_runs_artifacts_are_listed_and_read_in_chunks(
    ci: tuple[Ci, Machines],
) -> None:
    forge, machines = ci
    run = await forge.grading.start(ACME, _dispatch(), RUN)
    made = machines.upload(run.id, "out-solution", b"zipped")
    machines.upload(run.id, "out-compare", b"zipped too")
    machines.expire(run.id, "out-compare")

    listed = await forge.grading.artifacts(ACME, ISLANDS.id, run.id)

    assert [(each.name, each.size, each.expired) for each in listed] == [
        ("out-compare", 10, True),
        ("out-solution", 6, False),
    ]
    assert await _zip_of(forge, ISLANDS.id, made) == b"zipped"
    with pytest.raises(NotFound):
        await _zip_of(forge, ISLANDS.id, listed[0].id)
    with pytest.raises(NotFound):
        await _zip_of(forge, OTHER.id, made)


async def test_the_ci_down_answers_nothing(ci: tuple[Ci, Machines]) -> None:
    forge, _ = ci
    run = await forge.grading.start(ACME, _dispatch(), RUN)
    forge.unavailable = True

    with pytest.raises(Unavailable):
        await forge.grading.run_state(ACME, ISLANDS.id, run.id)
    with pytest.raises(Unavailable):
        await forge.grading.start(ACME, _dispatch(), RUN)


async def test_an_org_is_set_up_again_and_torn_down_once(ci: tuple[Ci, Machines]) -> None:
    forge, machines = ci
    account = OrgAccountRef("unicon-ci-acme", 3, "secret")

    await forge.grading.set_up_org(OrgId("acme"), account)
    await forge.grading.set_up_org(OrgId("acme"), account)
    await forge.grading.tear_down_org(OrgId("acme"))
    await forge.grading.tear_down_org(OrgId("acme"))

    assert machines.checkout_keys == {}

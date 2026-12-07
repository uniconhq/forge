"""Undoing a create that failed, against the real Forgejo. The
removals the undo uses: an org goes with its teams and hook once it holds
no repository, and an org's address never reaches a person; a contest or a
task goes with its own teams and leaves the contest's. Then the whole thing
over a `Setup`: an org whose commit fails after every step leaves no org
behind, and a task whose
commit fails leaves no repository or team, and its contest's
`contest.yaml` as it was. Everything made is removed afterwards.
"""

import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from forge.adapters.git.forgejo import ForgejoForge
from forge.domain.definitions import starter_contest
from forge.domain.errors import Rejected
from forge.domain.identity import PLATFORM
from forge.domain.ids import ContestId, OrgId, TaskId
from forge.domain.roles import Role, Scope
from forge.domain.sessions import Session
from forge.runtime.setup import Setup
from forge.services import access, contests, orgs, sessions, tasks
from tests.live.conftest import (
    LIVE,
    credential_of,
    delete_org,
    delete_user,
    make_user,
    starter_files,
)

pytestmark = LIVE

ROLES = ("admin", "manager", "observer")


@pytest.fixture
def org(admin: httpx.Client, stamp: str) -> Iterator[str]:
    name = f"live-undo-{stamp}"
    yield name
    delete_org(admin, name)


@pytest.fixture
def person(admin: httpx.Client, stamp: str) -> Iterator[dict[str, Any]]:
    made = make_user(admin, f"live-undoer-{stamp}")
    yield made
    delete_user(admin, made["login"])


def _team_names(admin: httpx.Client, org: str) -> set[str]:
    teams = admin.get(f"/api/v1/orgs/{org}/teams", params={"limit": 50}).json()
    return {str(team["name"]) for team in teams}


async def test_an_org_is_removed_with_its_teams_and_hook(
    forge: ForgejoForge, admin: httpx.Client, org: str, person: dict[str, Any]
) -> None:
    await forge.orgs.create_org(OrgId(org), description="Live undo")
    await forge.orgs.create_roles(OrgId(org))
    await forge.orgs.create_thread_labels(OrgId(org))
    await forge.orgs.create_event_push(
        OrgId(org), url=f"http://backend/api/v1/events/forge/{org}", secret="live-secret"
    )
    await forge.orgs.grant_role(int(person["id"]), Scope(org), Role.ADMIN)

    await forge.orgs.delete_org(OrgId(org))
    await forge.orgs.delete_org(OrgId(org))
    await forge.orgs.delete_org(OrgId(str(person["login"])))

    assert admin.get(f"/api/v1/orgs/{org}").status_code == 404
    assert admin.get(f"/api/v1/users/{person['login']}").status_code == 200
    teams = admin.get("/api/v1/user/teams", params={"sudo": person["login"]}).json()
    assert all(team["organization"]["username"] != org for team in teams)


async def test_a_task_and_a_contest_are_removed_with_their_own_teams(
    forge: ForgejoForge, admin: httpx.Client, org: str
) -> None:
    await forge.orgs.create_org(OrgId(org), description="Live undo")
    await forge.orgs.create_roles(OrgId(org))
    contest = await forge.content.create_contest(
        OrgId(org), "spring", {"contest.yaml": starter_contest("Spring", datetime.now(UTC))}
    )
    await forge.content.secure(contest)
    task = await forge.content.create_task(contest, "sum", starter_files("Sum"))
    await forge.content.secure(task)
    contest_teams = {f"{org}.spring-{role}" for role in ROLES}
    task_teams = {f"{org}.spring.sum-{role}" for role in ROLES}
    assert _team_names(admin, org) >= contest_teams | task_teams

    with pytest.raises(Rejected):
        await forge.orgs.delete_org(OrgId(org))
    await forge.content.delete_place(task)
    await forge.content.delete_place(task)

    assert admin.get(f"/api/v1/repos/{org}/spring.sum.task").status_code == 404
    assert _team_names(admin, org) & task_teams == set()
    assert _team_names(admin, org) >= contest_teams
    assert await forge.content.exists(contest) is True

    await forge.content.delete_place(contest)

    assert admin.get(f"/api/v1/repos/{org}/spring.contest").status_code == 404
    assert _team_names(admin, org) & contest_teams == set()
    await forge.orgs.delete_org(OrgId(org))
    assert admin.get(f"/api/v1/orgs/{org}").status_code == 404


@pytest.fixture
def made_org(admin: httpx.Client, stamp: str) -> Iterator[str]:
    """The org's name for one test over a setup; whatever is left under it
    is removed afterwards.
    """
    name = f"live-undone-{stamp}-{secrets.token_hex(2)}"
    yield name
    delete_org(admin, name)


async def _signed_in(setup: Setup, admin: httpx.Client, person: dict[str, Any]) -> Session:
    async with setup.unit_of_work() as ctx:
        return await sessions.create(
            ctx,
            user=await ctx.forge.identity.find_user(int(person["id"])),
            credential=credential_of(admin, str(person["login"])),
            ip=None,
            user_agent=None,
        )


async def _refuse(self: AsyncSession) -> None:
    raise RuntimeError("the database went away at commit")


async def test_an_org_whose_commit_fails_leaves_nothing_at_the_forge(
    live_setup: Setup,
    admin: httpx.Client,
    made_org: str,
    person: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _signed_in(live_setup, admin, person)

    monkeypatch.setattr(AsyncSession, "commit", _refuse)
    with pytest.raises(RuntimeError, match="went away at commit"):
        await orgs.create(live_setup, session, OrgId(made_org), description="Live undo")
    monkeypatch.undo()

    assert admin.get(f"/api/v1/orgs/{made_org}").status_code == 404

    made = await orgs.create(live_setup, session, OrgId(made_org), description="Live undo")
    assert made.name == made_org


async def test_a_task_whose_commit_fails_leaves_no_place_or_team(
    live_setup: Setup,
    admin: httpx.Client,
    made_org: str,
    person: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _signed_in(live_setup, admin, person)
    await orgs.create(live_setup, session, OrgId(made_org), description="Live undo")
    organiser = await access.organiser(live_setup, session, Scope(made_org), Role.MANAGER)
    await contests.create(live_setup, organiser, OrgId(made_org), "spring")
    contest = ContestId(f"{made_org}/spring")
    before = await live_setup.forge.content.read_file(PLATFORM, contest, "contest.yaml")

    monkeypatch.setattr(AsyncSession, "commit", _refuse)
    with pytest.raises(RuntimeError, match="went away at commit"):
        await tasks.create(live_setup, organiser, contest, "sum")
    monkeypatch.undo()

    assert admin.get(f"/api/v1/repos/{made_org}/spring.sum.task").status_code == 404
    assert _team_names(admin, made_org) & {f"{made_org}.spring.sum-{role}" for role in ROLES} == (
        set()
    )
    after = await live_setup.forge.content.read_file(PLATFORM, contest, "contest.yaml")
    assert after.content == before.content

    made = await tasks.create(live_setup, organiser, contest, "sum")
    assert made.id == TaskId(f"{made_org}/spring/sum")

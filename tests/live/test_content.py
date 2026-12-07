"""Contests, tasks, saves and publications through the Forgejo implementation
against a real Forgejo. A contest and a task are made bare and secured: the
roles of their contest, and of the task itself, attached; force-pushes to
`main` refused, even to an admin of the repository over git; and for a
task, one rule refusing every push to any branch but the platform's, every
tag refused to anyone but the platform account, and Actions on. A save of
several files, written by the platform for a person, lands as one commit
naming them its author, a stale token is a conflict with nothing written,
and a publication tags the commit it is given with its note, numbered after
the last.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from forge.adapters.git.forgejo import ForgejoForge
from forge.domain.definitions import starter_contest
from forge.domain.errors import Conflict, Rejected
from forge.domain.identity import PLATFORM, AsUser
from forge.domain.ids import ContestId, OrgId, TaskId
from forge.domain.publication_record import write_note
from forge.domain.roles import Role, Scope
from forge.domain.uploads import ATTRIBUTES_FILE, attributes_text, pointer_text
from tests.live.conftest import (
    LIVE,
    PASSWORD,
    URL,
    as_person,
    delete_org,
    delete_user,
    git,
    make_user,
    platform_account,
    starter_files,
)

pytestmark = LIVE

ROLES = ("admin", "manager", "observer")


@pytest.fixture(scope="module")
def org(admin: httpx.Client, stamp: str) -> Iterator[str]:
    name = f"live-content-{stamp}"
    yield name
    delete_org(admin, name)


@pytest.fixture(scope="module")
def people(admin: httpx.Client, stamp: str) -> Iterator[dict[str, dict[str, Any]]]:
    """A manager of the contest and an admin of the task alone."""
    made = {
        "manager": make_user(admin, f"live-manager-{stamp}"),
        "admin": make_user(admin, f"live-taskadmin-{stamp}"),
    }
    yield made
    for person in made.values():
        delete_user(admin, person["login"])


async def _made(forge: ForgejoForge, org: str, now: datetime) -> tuple[ContestId, TaskId]:
    await forge.orgs.create_org(OrgId(org), description="Live content org")
    await forge.orgs.create_roles(OrgId(org))
    contest = await forge.content.create_contest(
        OrgId(org), "spring", {"contest.yaml": starter_contest("Spring", now)}
    )
    task = await forge.content.create_task(contest, "sum", starter_files("Sum"))
    return contest, task


def _team_names(admin: httpx.Client, org: str, repo: str) -> set[str]:
    teams = admin.get(f"/api/v1/repos/{org}/{repo}/teams").json()
    return {str(team["name"]) for team in teams}


async def test_a_contest_and_a_task_are_made_bare_then_secured(
    forge: ForgejoForge,
    org: str,
    admin: httpx.Client,
    people: dict[str, dict[str, Any]],
    tmp_path: Path,
) -> None:
    contest, task = await _made(forge, org, datetime.now(UTC))
    contest_teams = {f"{org}.spring-{role}" for role in ROLES}
    task_teams = {f"{org}.spring.sum-{role}" for role in ROLES}

    assert _team_names(admin, org, "spring.contest") & contest_teams == set()
    listed = admin.get(f"/api/v1/repos/{org}/spring.sum.task/contents").json()
    assert sorted(entry["name"] for entry in listed) == [
        ".forgejo",
        "1.ans",
        "1.in",
        "statement.md",
        "task.yaml",
    ]
    assert await forge.content.exists(task) is True
    assert await forge.content.exists(TaskId(f"{org}/spring/nope")) is False

    # Actions may be on already, as the host makes a repo with its own
    # default.
    actions_off = not admin.get(f"/api/v1/repos/{org}/spring.sum.task").json()["has_actions"]
    assert await forge.content.secure(contest) == 4
    assert await forge.content.secure(task) == 8 + actions_off
    assert await forge.content.secure(task) == 0

    assert _team_names(admin, org, "spring.contest") >= contest_teams
    assert not _team_names(admin, org, "spring.contest") & task_teams
    assert _team_names(admin, org, "spring.sum.task") >= contest_teams | task_teams
    for repo, rules in (("spring.contest", ["main"]), ("spring.sum.task", ["**"])):
        listed = admin.get(f"/api/v1/repos/{org}/{repo}/branch_protections").json()
        assert sorted(rule["rule_name"] for rule in listed) == rules
    assert admin.get(f"/api/v1/repos/{org}/spring.sum.task").json()["has_actions"] is True
    reserved = admin.get(f"/api/v1/repos/{org}/spring.sum.task/tag_protections").json()
    assert [(entry["name_pattern"], entry["whitelist_usernames"]) for entry in reserved] == [
        ("*", [platform_account(admin)])
    ]
    assert admin.get(f"/api/v1/repos/{org}/spring.contest/tag_protections").json() == []

    teams = admin.get(f"/api/v1/orgs/{org}/teams", params={"limit": 50}).json()
    (manager_team,) = [team for team in teams if team["name"] == f"{org}.spring-manager"]
    detached = admin.delete(f"/api/v1/teams/{manager_team['id']}/repos/{org}/spring.sum.task")
    assert detached.status_code == 204
    assert await forge.content.secure(task) == 1
    assert _team_names(admin, org, "spring.sum.task") >= contest_teams

    assert await forge.content.list_contests(PLATFORM, OrgId(org)) == (contest,)
    assert await forge.content.list_tasks(PLATFORM, contest) == (task,)
    manager = people["manager"]
    await forge.orgs.grant_role(int(manager["id"]), Scope(org, "spring"), Role.MANAGER)
    as_manager = as_person(admin, manager)
    assert await forge.content.list_tasks(as_manager, contest) == (task,)
    assert (await forge.content.read_file(as_manager, task, "task.yaml")).content.startswith(
        b"name: Sum\n"
    )


async def test_publications_are_the_platforms_alone_and_history_is_not_rewritten(
    forge: ForgejoForge,
    org: str,
    admin: httpx.Client,
    people: dict[str, dict[str, Any]],
    tmp_path: Path,
) -> None:
    assert URL
    task = TaskId(f"{org}/spring/sum")
    repo = "spring.sum.task"
    task_admin = people["admin"]
    await forge.orgs.grant_role(int(task_admin["id"]), Scope(org, "spring", "sum"), Role.ADMIN)
    as_admin = as_person(admin, task_admin)
    head = await forge.content.list_files(as_admin, task)
    await forge.content.save_files(
        PLATFORM,
        task,
        {"statement.md": b"Add two numbers.\n"},
        expected={"statement.md": head.tokens["statement.md"]},
        message="Statement",
        author=int(task_admin["id"]),
    )
    permission = admin.get(
        f"/api/v1/repos/{org}/{repo}/collaborators/{task_admin['login']}/permission"
    ).json()
    assert permission["permission"] == "write"
    protections = admin.get(f"/api/v1/repos/{org}/{repo}/tag_protections").json()
    as_task_admin = {"Authorization": f"token {as_admin.credential.access}"}
    for protection in protections:
        removed = httpx.delete(
            f"{admin.base_url}/api/v1/repos/{org}/{repo}/tag_protections/{protection['id']}",
            headers=as_task_admin,
            timeout=30,
        )
        assert removed.status_code in (403, 404), removed.text
    branch_rules = httpx.get(
        f"{admin.base_url}/api/v1/repos/{org}/{repo}/branch_protections",
        headers=as_task_admin,
        timeout=30,
    )
    assert branch_rules.status_code in (403, 404), branch_rules.text
    assert admin.get(f"/api/v1/repos/{org}/{repo}/tag_protections").json() == protections

    # Every tag is the platform's, not only its publications (P30).
    for name in ("published/99", "mine-1"):
        tagged = httpx.post(
            f"{admin.base_url}/api/v1/repos/{org}/{repo}/tags",
            headers={"Authorization": f"token {as_admin.credential.access}"},
            json={"tag_name": name, "target": "main"},
            timeout=30,
        )
        assert tagged.status_code in (403, 405, 422), tagged.text
    assert admin.get(f"/api/v1/repos/{org}/{repo}/tags").json() == []

    login = quote(str(task_admin["login"]), safe="")
    remote = f"{URL.rstrip('/').replace('://', f'://{login}:{PASSWORD}@', 1)}/{org}/{repo}.git"
    clone = tmp_path / "clone"
    cloned = git("clone", remote, str(clone), cwd=tmp_path)
    assert cloned.returncode == 0, cloned.stderr.replace(PASSWORD, "***")
    assert git("reset", "--hard", "HEAD~1", cwd=clone).returncode == 0
    pushed = git("push", "--force", "origin", "main", cwd=clone)
    assert pushed.returncode != 0
    assert "protected" in pushed.stderr.lower(), pushed.stderr.replace(PASSWORD, "***")
    tag_pushed = git("tag", "published/98", cwd=clone)
    assert tag_pushed.returncode == 0
    pushed_tag = git("push", "origin", "published/98", cwd=clone)
    assert pushed_tag.returncode != 0
    # Nor does a plain push land: only the platform writes the branch (#443).
    assert git("reset", "--hard", "origin/main", cwd=clone).returncode == 0
    (clone / "statement.md").write_text("Pushed.\n")
    who = ("-c", "user.name=Pusher", "-c", "user.email=pusher@example.com")
    assert git(*who, "commit", "-am", "Pushed", cwd=clone).returncode == 0
    plain = git("push", "origin", "main", cwd=clone)
    assert plain.returncode != 0, plain.stdout
    # Nor to a new branch, where a workflow of theirs would run (P12).
    branched = git("push", "origin", "HEAD:refs/heads/mine", cwd=clone)
    assert branched.returncode != 0, branched.stdout
    assert admin.get(f"/api/v1/repos/{org}/{repo}/branches/mine").status_code == 404
    # Nor to a branch with a slash, which a `*` rule would miss (P30).
    slashed = git("push", "origin", "HEAD:refs/heads/mine/x", cwd=clone)
    assert slashed.returncode != 0, slashed.stdout
    # Nor as a tag on their own commit, whose workflows a tag push runs (P30).
    assert git("tag", "evil", cwd=clone).returncode == 0
    own_tag = git("push", "origin", "evil", cwd=clone)
    assert own_tag.returncode != 0, own_tag.stdout
    assert admin.get(f"/api/v1/repos/{org}/{repo}/tags").json() == []
    after = await forge.content.list_files(PLATFORM, task)
    assert after.version != head.version
    commits = admin.get(f"/api/v1/repos/{org}/{repo}/commits", params={"sha": "main"}).json()
    assert [commit["commit"]["message"].rstrip("\n") for commit in commits] == [
        "Statement",
        "Create",
    ]


async def test_a_save_is_one_commit_of_the_persons_and_a_publication_tags_it(
    forge: ForgejoForge,
    org: str,
    admin: httpx.Client,
    people: dict[str, dict[str, Any]],
) -> None:
    task = TaskId(f"{org}/spring/sum")
    repo = "spring.sum.task"
    manager = people["manager"]
    as_manager: AsUser = as_person(admin, manager)
    head = await forge.content.list_files(as_manager, task)
    assert "1.in" in head.tokens and "task.yaml" in head.tokens

    version = await forge.content.save_files(
        PLATFORM,
        task,
        {
            "task.yaml": b"name: Sum\n",
            "notes.txt": b"Ask the setter.\n",
            "1.ans": None,
            "tests/2.in": b"1 2\n",
        },
        expected={
            "task.yaml": head.tokens["task.yaml"],
            "1.ans": head.tokens["1.ans"],
        },
        message="Save",
        author=int(manager["id"]),
    )

    commit = admin.get(f"/api/v1/repos/{org}/{repo}/git/commits/{version}").json()
    assert commit["author"]["login"] == manager["login"]
    assert [parent["sha"] for parent in commit["parents"]] == [head.version]
    assert sorted(entry["filename"] for entry in commit["files"]) == [
        "1.ans",
        "notes.txt",
        "task.yaml",
        "tests/2.in",
    ]
    saved = await forge.content.list_files(as_manager, task)
    assert saved.version == version
    assert "1.ans" not in saved.tokens
    read = forge.content.read_media
    assert await read(as_manager, task, "tests/2.in", at=version, max_size=4) == b"1 2\n"
    with pytest.raises(Rejected):
        await read(as_manager, task, "tests/2.in", at=version, max_size=3)

    with pytest.raises(Conflict):
        await forge.content.save_files(
            PLATFORM,
            task,
            {"task.yaml": b"name: Stale\n", "statement.md": b"x\n"},
            expected={
                "task.yaml": head.tokens["task.yaml"],
                "statement.md": saved.tokens["statement.md"],
            },
            message="Stale",
        )
    with pytest.raises(Conflict):
        await forge.content.save_files(
            PLATFORM, task, {"task.yaml": b"name: New\n"}, expected={}, message="Exists"
        )
    assert (await forge.content.list_files(PLATFORM, task)).version == version

    first = await forge.workspaces.publish(task, version, write_note(False, ()))
    note = write_note(True, ("1.ans changed",))
    second = await forge.workspaces.publish(task, head.version, note)

    listed = await forge.workspaces.list_publications(task)
    assert [(entry.id, entry.number, entry.version) for entry in listed] == [
        (first, 1, version),
        (second, 2, head.version),
    ]
    assert (listed[0].grading_changed, listed[0].changes) == (False, ())
    assert (listed[1].grading_changed, listed[1].changes) == (True, ("1.ans changed",))
    tags = {tag["name"]: tag for tag in admin.get(f"/api/v1/repos/{org}/{repo}/tags").json()}
    assert tags["published/1"]["commit"]["sha"] == version
    assert tags["published/1"]["message"].strip() == write_note(False, ()).strip()
    old = await forge.content.read_file(as_manager, task, "task.yaml", at=head.version)
    assert old.content.startswith(b"name: Sum\n")


async def test_a_tasks_list_of_large_files_comes_out_before_its_files_and_back_after(
    forge: ForgejoForge, org: str
) -> None:
    # The forge stores a pointer written under the list as a pointer to the
    # pointer, so a second upload to a path the list names must not be.
    task = TaskId(f"{org}/spring/sum")
    path = "!bang.bin"
    listed = attributes_text([path])
    first = pointer_text("a" * 64, 7)
    await forge.content.save_files(
        PLATFORM, task, {path: first, ATTRIBUTES_FILE: listed}, expected={}, message="Upload"
    )
    held = await forge.content.list_files(PLATFORM, task)
    again = pointer_text("b" * 64, 8)

    await forge.content.save_files(
        PLATFORM,
        task,
        {path: again, ATTRIBUTES_FILE: listed},
        expected={path: held.tokens[path], ATTRIBUTES_FILE: held.tokens[ATTRIBUTES_FILE]},
        message="Upload again",
    )

    saved = await forge.content.list_files(PLATFORM, task)
    blobs = await forge.content.read_blobs(
        PLATFORM, task, [saved.tokens[path], saved.tokens[ATTRIBUTES_FILE]]
    )
    assert blobs[saved.tokens[path]] == again
    assert blobs[saved.tokens[ATTRIBUTES_FILE]] == listed

    await forge.content.save_files(
        PLATFORM,
        task,
        {path: None, ATTRIBUTES_FILE: None},
        expected={path: saved.tokens[path], ATTRIBUTES_FILE: saved.tokens[ATTRIBUTES_FILE]},
        message="Remove",
    )
    removed = await forge.content.list_files(PLATFORM, task)
    assert path not in removed.tokens and ATTRIBUTES_FILE not in removed.tokens

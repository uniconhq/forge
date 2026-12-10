"""The requests each area makes of Forgejo: the shapes that a live forge
accepts, asserted without one.
"""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from forge.adapters.git.forgejo import ForgejoForge
from forge.domain.content import ConflictToken, WrittenEdit
from forge.domain.errors import (
    Conflict,
    Forbidden,
    Misconfigured,
    NotFound,
    Rejected,
    Unavailable,
)
from forge.domain.identity import PLATFORM, AsUser, Credential
from forge.domain.ids import ContestId, OrgId, TaskId, VersionId, WorkflowId, WorkspaceId
from forge.domain.names import EntrantOwner, OrgProfile
from forge.domain.roles import Role, RoleGrant, Scope
from forge.domain.threads import ThreadKind
from forge.domain.uploads import pointer_text
from forge.port.uploads import WorkflowPlace
from tests.adapters.conftest import CONFIG, Recorder, ok

U7 = EntrantOwner(uuid.UUID(int=7)).segment
U8 = EntrantOwner(uuid.UUID(int=8)).segment
"""The workspace segments of the entrants these tests name by number."""


USER = {"id": 7, "login": "ada", "full_name": "Ada", "email": None, "avatar_url": None}


def _credential() -> Credential:
    return Credential("access", "refresh", datetime.now(UTC) + timedelta(hours=1))


async def test_a_workspace_is_attached_to_the_contest_roles(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    for repo in (f"spring.{U8}.desk", f"spring.sum.{U8}.sub"):
        recorder.on("GET", f"/api/v1/repos/acme/{repo}/collaborators/bob/permission", ok({}, 404))
        recorder.on("GET", f"/api/v1/repos/acme/{repo}", ok({}, 404))
        recorder.on("GET", f"/api/v1/repos/acme/{repo}/branches/main", ok({}, 404))
        recorder.on("GET", f"/api/v1/repos/acme/{repo}/branch_protections/main", ok({}, 404))
        for team in (1, 2, 3):
            recorder.on("GET", f"/api/v1/teams/{team}/repos/acme/{repo}", ok({}, 404))
        if repo.endswith(".sub"):
            for team in (4, 5, 6):
                recorder.on("GET", f"/api/v1/teams/{team}/repos/acme/{repo}", ok({}, 404))
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )

    workspace = await forgejo.workspaces.open_workspace(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8)), [8]
    )
    await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])

    assert workspace == WorkspaceId(f"acme/spring/@{U8}")
    calls = recorder.calls()
    for repo in (f"spring.{U8}.desk", f"spring.sum.{U8}.sub"):
        assert f"PUT /api/v1/teams/1/repos/acme/{repo}" in calls
        assert f"PUT /api/v1/teams/2/repos/acme/{repo}" in calls
        assert f"PUT /api/v1/repos/acme/{repo}/collaborators/bob" in calls
    for team in (4, 5, 6):
        assert f"PUT /api/v1/teams/{team}/repos/acme/spring.sum.{U8}.sub" in calls
        assert f"PUT /api/v1/teams/{team}/repos/acme/spring.{U8}.desk" not in calls
    assert f"POST /api/v1/repos/acme/spring.sum.{U8}.sub/tag_protections" in calls
    assert f"POST /api/v1/repos/acme/spring.{U8}.desk/tag_protections" not in calls
    assert calls.index(
        f"POST /api/v1/repos/acme/spring.sum.{U8}.sub/tag_protections"
    ) < calls.index(f"PUT /api/v1/repos/acme/spring.sum.{U8}.sub/collaborators/bob")
    assert recorder.sent("POST", f"/api/v1/repos/acme/spring.sum.{U8}.sub/tag_protections") == [
        {"name_pattern": "submission/*", "whitelist_usernames": ["platform-account"]}
    ]
    assert recorder.sent("PUT", f"/api/v1/repos/acme/spring.{U8}.desk/collaborators/bob") == [
        {"permission": "read"}
    ]
    assert recorder.calls().count("POST /api/v1/orgs/acme/repos") == 2
    assert set(recorder.headers("POST", "/api/v1/orgs/acme/repos")) == {"token admin"}
    assert recorder.sent("POST", f"/api/v1/repos/acme/spring.{U8}.desk/branch_protections") == [
        {"rule_name": "main", "enable_push": True, "block_on_rejected_reviews": False}
    ]


async def test_a_workspace_opened_again_keeps_what_is_there(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/collaborators/bob/permission",
        ok({"permission": "none"}),
    )
    recorder.on("GET", f"/api/v1/repos/acme/spring.{U8}.desk", ok({"id": 3}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/branch_protections/main",
        ok({"branch_name": "main"}),
    )
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )

    workspace = await forgejo.workspaces.open_workspace(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8)), [8]
    )

    calls = recorder.calls()
    assert "POST /api/v1/orgs/acme/repos" not in calls
    assert f"POST /api/v1/repos/acme/spring.{U8}.desk/branch_protections" not in calls
    assert not [call for call in calls if call.startswith("PUT /api/v1/teams/")]
    assert f"PUT /api/v1/repos/acme/spring.{U8}.desk/collaborators/bob" in calls
    with pytest.raises(NotFound):
        await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/autumn/sum"), [8])


async def test_a_former_member_on_a_workspace_repo_is_taken_off_before_the_members_are_given_it(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/collaborators/bob/permission",
        ok({"permission": "none"}),
    )
    recorder.on("GET", f"/api/v1/repos/acme/spring.{U8}.desk", ok({"id": 3}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/collaborators",
        ok([{**USER, "id": 7, "login": "ada"}, {**USER, "id": 8, "login": "Bob"}]),
    )
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/branch_protections/main",
        ok({"branch_name": "main"}),
    )
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )

    await forgejo.workspaces.open_workspace(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8)), [8]
    )

    calls = recorder.calls()
    taken_off = f"DELETE /api/v1/repos/acme/spring.{U8}.desk/collaborators/ada"
    given = f"PUT /api/v1/repos/acme/spring.{U8}.desk/collaborators/bob"
    assert calls.index(taken_off) < calls.index(given)
    assert not [call for call in calls if call.endswith("/collaborators/Bob")]


async def test_every_page_of_a_workspace_repos_collaborators_is_read_for_former_members(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/collaborators/bob/permission",
        ok({"permission": "read"}),
    )
    recorder.on("GET", f"/api/v1/repos/acme/spring.{U8}.desk", ok({"id": 3}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/collaborators",
        ok([{**USER, "id": 8, "login": "bob"}] * 50),
        ok([{**USER, "id": 7, "login": "ada"}]),
    )

    await forgejo.workspaces.open_workspace(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8)), [8]
    )

    assert f"DELETE /api/v1/repos/acme/spring.{U8}.desk/collaborators/ada" in recorder.calls()


async def test_a_place_its_members_can_write_already_is_finished_and_left_alone(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.sum.{U8}.sub/collaborators/bob/permission",
        ok({"permission": "write"}),
    )
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )
    for team in (1, 2, 3, 4, 5, 6):
        recorder.on("GET", f"/api/v1/teams/{team}/repos/acme/spring.sum.{U8}.sub", ok({"id": team}))
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])

    calls = recorder.calls()
    assert calls[:4] == [
        "GET /api/v1/users/search",
        f"GET /api/v1/repos/acme/spring.sum.{U8}.sub",
        f"GET /api/v1/repos/acme/spring.sum.{U8}.sub/collaborators",
        f"GET /api/v1/repos/acme/spring.sum.{U8}.sub/collaborators/bob/permission",
    ]
    assert f"GET /api/v1/teams/4/repos/acme/spring.sum.{U8}.sub" in calls


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param(ok({"message": "Branch protection already exist"}, 403), id="refused"),
        pytest.param(ok({"message": "duplicate key"}, 500), id="made-at-once"),
    ],
)
async def test_a_branch_protected_by_another_maker_meanwhile_counts_as_protected(
    forgejo: ForgejoForge, recorder: Recorder, refused: httpx.Response
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    recorder.on("GET", f"{repo}/collaborators/bob/permission", ok({}, 404))
    recorder.on("GET", repo, ok({}, 404))
    recorder.on(
        "GET",
        f"{repo}/branch_protections/main",
        ok({}, 404),
        ok({"branch_name": "main"}),
    )
    recorder.on("POST", f"{repo}/branch_protections", refused)
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])

    assert f"PUT {repo}/collaborators/bob" in recorder.calls()


@pytest.mark.parametrize(
    ("refused", "found", "put_back"),
    [
        (ok({"message": "Tag protection already exist"}, 403), ["platform-account"], 0),
        (ok({"message": "duplicate key"}, 500), ["platform-account"], 0),
        (ok({"message": "Tag protection already exist"}, 403), ["someone"], 1),
    ],
    ids=["refused", "made-at-once", "put-right"],
)
async def test_a_tag_reservation_another_maker_put_there_meanwhile_counts_as_found(
    forgejo: ForgejoForge,
    recorder: Recorder,
    refused: httpx.Response,
    found: list[str],
    put_back: int,
) -> None:
    repo = "/api/v1/repos/ada/classic.workflow"
    recorder.on("GET", f"{repo}/branch_protections/**", ok({}, 404))
    recorder.on(
        "GET",
        f"{repo}/tag_protections",
        ok([]),
        ok([{"id": 7, "name_pattern": "*", "whitelist_usernames": found}]),
    )
    recorder.on("POST", f"{repo}/tag_protections", refused)

    made = await forgejo.content.secure(WorkflowPlace(WorkflowId("ada/classic")))

    assert made == 1 + put_back
    assert (
        recorder.sent("PATCH", f"{repo}/tag_protections/7")
        == [{"name_pattern": "*", "whitelist_usernames": ["platform-account"]}] * put_back
    )


async def test_a_tag_reservation_that_fails_with_none_made_meanwhile_still_fails(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/ada/classic.workflow"
    recorder.on("GET", f"{repo}/branch_protections/**", ok({}, 404))
    recorder.on("GET", f"{repo}/tag_protections", ok([]), ok([]))
    recorder.on("POST", f"{repo}/tag_protections", ok({"message": "database is down"}, 500))

    with pytest.raises(Unavailable):
        await forgejo.content.secure(WorkflowPlace(WorkflowId("ada/classic")))


async def test_a_protection_that_fails_with_none_made_meanwhile_still_fails(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    recorder.on("GET", f"{repo}/collaborators/bob/permission", ok({}, 404))
    recorder.on("GET", repo, ok({}, 404))
    recorder.on("GET", f"{repo}/branch_protections/main", ok({}, 404), ok({}, 404))
    recorder.on("POST", f"{repo}/branch_protections", ok({"message": "database is down"}, 500))
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    with pytest.raises(Unavailable):
        await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])
    assert f"PUT {repo}/collaborators/bob" not in recorder.calls()


@pytest.mark.parametrize(
    "said",
    [
        "CreateRepository: repository files already exist",
        'CreateRepository: pq: duplicate key value violates unique constraint "UQE_repository_s"',
    ],
)
async def test_a_place_another_maker_made_at_the_same_moment_counts_as_made(
    forgejo: ForgejoForge, recorder: Recorder, said: str
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    recorder.on("GET", f"{repo}/collaborators/bob/permission", ok({}, 404))
    recorder.on("GET", repo, ok({}, 404), ok({}, 404), ok({"name": f"spring.sum.{U8}.sub"}))
    recorder.on(
        "POST",
        "/api/v1/orgs/acme/repos",
        ok({"message": said}, 500),
    )
    recorder.on("GET", f"{repo}/branch_protections/main", ok({"branch_name": "main"}))
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])

    assert len(recorder.sent("POST", "/api/v1/orgs/acme/repos")) == 1
    assert f"PUT {repo}/collaborators/bob" in recorder.calls()


async def test_a_place_another_maker_is_still_making_is_used_once_it_can_be_read(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    # Forgejo refuses the second maker with "files already exist" while the
    # first's repository is not readable yet, so the first looks after the
    # refusal miss it.
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    recorder.on("GET", f"{repo}/collaborators/bob/permission", ok({}, 404))
    recorder.on(
        "GET",
        repo,
        ok({}, 404),
        ok({}, 404),
        ok({}, 404),
        ok({}, 404),
        ok({"name": f"spring.sum.{U8}.sub"}),
    )
    recorder.on(
        "POST",
        "/api/v1/orgs/acme/repos",
        ok({"message": "CreateRepository: repository files already exist"}, 500),
    )
    recorder.on("GET", f"{repo}/branch_protections/main", ok({"branch_name": "main"}))
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])

    assert len(recorder.sent("POST", "/api/v1/orgs/acme/repos")) == 1
    assert recorder.calls().count(f"GET {repo}") == 6
    assert f"PUT {repo}/collaborators/bob" in recorder.calls()


async def test_a_place_that_fails_to_be_made_with_none_made_meanwhile_still_fails(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    recorder.on("GET", f"{repo}/collaborators/bob/permission", ok({}, 404))
    recorder.on("GET", repo, ok({}, 404))
    recorder.on("POST", "/api/v1/orgs/acme/repos", ok({"message": "database is down"}, 500))
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    with pytest.raises(Unavailable):
        await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])
    assert f"PUT {repo}/collaborators/bob" not in recorder.calls()
    assert recorder.calls().count(f"GET {repo}") == 2


async def test_a_task_whose_making_fails_for_another_reason_is_not_looked_for(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("GET", "/api/v1/orgs/acme", ok({"username": "acme"}))
    recorder.on("POST", "/api/v1/orgs/acme/repos", ok({"message": "duplicate key"}, 500))

    with pytest.raises(Unavailable):
        await forgejo.content.create_task(ContestId("acme/spring"), "sum", {"task.yaml": b"x\n"})
    assert f"GET {repo}" not in recorder.calls()
    assert f"POST {repo}/contents" not in recorder.calls()


async def test_a_place_a_member_only_reads_is_made_up_to_writing(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.sum.{U8}.sub/collaborators/bob/permission",
        ok({"permission": "read"}),
    )
    recorder.on("GET", f"/api/v1/repos/acme/spring.sum.{U8}.sub", ok({"id": 3}))
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.sum.{U8}.sub/collaborators",
        ok([{**USER, "id": 8, "login": "bob"}]),
    )
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    await forgejo.workspaces.open_submission_place(workspace, TaskId("acme/spring/sum"), [8])

    assert recorder.sent("PUT", f"/api/v1/repos/acme/spring.sum.{U8}.sub/collaborators/bob") == [
        {"permission": "write"}
    ]


async def test_a_file_is_read_with_a_token_and_written_back_with_it(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    content = base64.b64encode(b"name: Spring\n").decode()
    recorder.on(
        "GET",
        "/api/v1/repos/acme/spring.contest/contents/contest.yaml",
        ok({"type": "file", "sha": "blob-1", "content": content}),
    )
    recorder.on(
        "PUT",
        "/api/v1/repos/acme/spring.contest/contents/contest.yaml",
        ok({"commit": {"sha": "commit-2"}}),
        ok({"message": "sha does not match"}, 409),
    )
    ada = AsUser(7, _credential())

    read = await forgejo.content.read_file(ada, ContestId("acme/spring"), "contest.yaml")
    written = await forgejo.content.write_file(
        ada, ContestId("acme/spring"), "contest.yaml", b"x", message="Edit", expected=read.token
    )

    assert read.token == ConflictToken("blob-1")
    assert written == "commit-2"
    assert (
        recorder.sent("PUT", "/api/v1/repos/acme/spring.contest/contents/contest.yaml")[0]["sha"]
        == "blob-1"
    )
    assert recorder.headers("PUT", "/api/v1/repos/acme/spring.contest/contents/contest.yaml") == [
        "Bearer access"
    ]
    # Forgejo answers a write over a moved file 409, as the live test sees.
    with pytest.raises(Conflict):
        await forgejo.content.write_file(
            ada, ContestId("acme/spring"), "contest.yaml", b"y", message="Edit", expected=read.token
        )


async def test_one_files_history_is_listed_by_its_path_on_the_default_branch(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/repos/acme/spring.contest/commits",
        ok(
            [
                {
                    "sha": "commit-2",
                    "author": {"id": 8, "login": "bob"},
                    "commit": {
                        "message": "Add a hint\n",
                        "committer": {"date": "2026-10-10T11:41:57Z"},
                    },
                }
            ]
        ),
    )
    ada = AsUser(7, _credential())

    (change,) = await forgejo.content.history(ada, ContestId("acme/spring"), "public/hint.txt")

    assert (change.version, change.author_id, change.author, change.message) == (
        "commit-2",
        8,
        "bob",
        "Add a hint",
    )
    (asked,) = [seen for seen in recorder.seen if seen.url.path.endswith("/commits")]
    assert (asked.url.params["path"], asked.url.params["sha"]) == ("public/hint.txt", "main")


async def test_a_change_the_platform_made_names_no_author(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/repos/acme/spring.sum.task/commits",
        ok(
            [
                {
                    "sha": "commit-1",
                    "author": {"id": 2, "login": CONFIG.platform_account},
                    "commit": {
                        "message": "Make the task\n",
                        "committer": {"date": "2026-10-10T11:41:57Z"},
                    },
                }
            ]
        ),
    )

    (change,) = await forgejo.content.history(AsUser(7, _credential()), TaskId("acme/spring/sum"))

    assert (change.author_id, change.author) == (None, None)


async def test_creating_a_file_that_exists_is_a_conflict(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/repos/acme/spring.contest/contents/contest.yaml",
        ok({"type": "file", "sha": "blob-1", "content": ""}),
    )
    with pytest.raises(Conflict):
        await forgejo.content.write_file(
            PLATFORM, ContestId("acme/spring"), "contest.yaml", b"y", message="New", expected=None
        )


async def test_roles_are_read_in_one_listing_of_the_users_teams_as_the_user(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/user/teams",
        ok(
            [
                {"id": 1, "name": "acme-admin", "organization": {"username": "acme"}},
                {"id": 2, "name": "acme.spring.sum-observer", "organization": {"username": "acme"}},
                {"id": 3, "name": "acme-ci", "organization": {"username": "acme"}},
                {"id": 4, "name": "Owners", "organization": {"username": "other"}},
            ]
        ),
    )

    grants = await forgejo.orgs.roles_of(AsUser(7, _credential()))

    assert grants == (
        RoleGrant(Scope("acme"), Role.ADMIN),
        RoleGrant(Scope("acme", "spring", "sum"), Role.OBSERVER),
    )
    assert recorder.calls().count("GET /api/v1/user/teams") == 1
    assert recorder.headers("GET", "/api/v1/user/teams") == ["Bearer access"]
    assert "sudo" not in str(recorder.seen[0].url)


async def test_an_org_is_created_public_with_its_three_teams_and_labels(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("POST", "/api/v1/orgs/acme/teams", ok({"id": 1}))
    recorder.on("GET", "/api/v1/orgs/acme/teams/search", ok({"data": []}))

    await forgejo.orgs.create_org(OrgId("acme"), description="Acme")
    await forgejo.orgs.create_roles(OrgId("acme"))
    await forgejo.orgs.create_thread_labels(OrgId("acme"))

    assert recorder.sent("POST", "/api/v1/orgs")[0]["visibility"] == "public"
    teams = [body["name"] for body in recorder.sent("POST", "/api/v1/orgs/acme/teams")]
    assert teams == ["acme-admin", "acme-manager", "acme-observer"]
    assert all(
        body["includes_all_repositories"]
        for body in recorder.sent("POST", "/api/v1/orgs/acme/teams")
    )
    labels = [body["name"] for body in recorder.sent("POST", "/api/v1/orgs/acme/labels")]
    assert labels == ["announcement", "clarification", "answered"]


async def test_a_thread_in_an_org_without_its_labels_is_refused_and_no_label_is_made(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/orgs/acme/labels", ok([{"id": 1, "name": "clarification"}]))

    with pytest.raises(NotFound, match="no label announcement"):
        await forgejo.threads.post_thread(
            PLATFORM, ContestId("acme/spring"), ThreadKind.ANNOUNCEMENT, title="t", body="b"
        )

    assert recorder.sent("POST", "/api/v1/orgs/acme/labels") == []
    assert recorder.sent("POST", "/api/v1/repos/acme/spring.contest/issues") == []


async def test_a_thread_is_posted_with_the_label_of_its_kind(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/orgs/acme/labels", ok([{"id": 4, "name": "announcement"}]))
    recorder.on("POST", "/api/v1/repos/acme/spring.contest/issues", ok(_issue(12)))

    thread = await forgejo.threads.post_thread(
        PLATFORM, ContestId("acme/spring"), ThreadKind.ANNOUNCEMENT, title="t", body="b"
    )

    assert (thread.id, thread.place, thread.number) == (
        "acme/spring.contest#12",
        "acme/spring",
        12,
    )
    assert thread.kind is ThreadKind.ANNOUNCEMENT
    assert recorder.sent("POST", "/api/v1/repos/acme/spring.contest/issues") == [
        {"title": "t", "body": "b", "labels": [4]}
    ]


async def test_a_thread_whose_label_did_not_hold_is_labelled_by_the_platform(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/labels",
        ok([{"id": 4, "name": "clarification"}]),
        ok([{"id": 9, "name": "clarification"}]),
    )
    recorder.on("POST", f"/api/v1/repos/acme/spring.{U8}.desk/issues", ok(_issue(3, labels=[])))
    recorder.on(
        "POST",
        f"/api/v1/repos/acme/spring.{U8}.desk/issues/3/labels",
        ok([{"id": 9, "name": "clarification"}]),
    )
    workspace = forgejo.workspaces.workspace_of(
        ContestId("acme/spring"), EntrantOwner(uuid.UUID(int=8))
    )

    thread = await forgejo.threads.post_thread(
        PLATFORM, workspace, ThreadKind.CLARIFICATION, title="t", body="b"
    )

    assert thread.kind is ThreadKind.CLARIFICATION
    assert recorder.sent("POST", f"/api/v1/repos/acme/spring.{U8}.desk/issues/3/labels") == [
        {"labels": [9]}
    ]


def _issue(number: int, *labels: str, state: str = "open", **extra: object) -> dict[str, object]:
    return {
        "number": number,
        "title": "t",
        "body": "b",
        "state": state,
        "created_at": "2026-09-26T10:00:00+00:00",
        "labels": [{"name": label} for label in labels or ("announcement",)],
        "user": {"id": 7},
        **extra,
    }


async def test_marking_labels_and_closes_and_unmarking_takes_both_back(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """Unmarking sets the issue's other labels in place of all, since
    Forgejo refuses to take an org's label off by its id; a label already
    gone is no error, so either can be repeated."""
    desk = f"/api/v1/repos/acme/spring.{U8}.desk/issues/3"
    recorder.on("GET", "/api/v1/orgs/acme/labels", ok([{"id": 6, "name": "answered"}]))
    recorder.on(
        "GET",
        desk,
        ok(_issue(3, labels=[{"id": 4, "name": "clarification"}, {"id": 6, "name": "answered"}])),
        ok(_issue(3, labels=[{"id": 4, "name": "clarification"}])),
    )
    thread = forgejo.threads.thread_of(WorkspaceId(f"acme/spring/@{U8}"), 3)

    await forgejo.threads.mark_answered(PLATFORM, thread)
    await forgejo.threads.unmark_answered(PLATFORM, thread)
    await forgejo.threads.unmark_answered(PLATFORM, thread)

    assert recorder.sent("POST", f"{desk}/labels") == [{"labels": [6]}]
    assert recorder.sent("PUT", f"{desk}/labels") == [{"labels": [4]}]
    assert f"DELETE {desk}/labels/6" not in recorder.calls()
    assert recorder.sent("PATCH", desk) == [
        {"state": "closed"},
        {"state": "open"},
        {"state": "open"},
    ]


async def test_the_org_search_keeps_its_own_orgs_open_clarifications_with_their_comments(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/repos/issues/search",
        ok(
            [
                _issue(
                    3, "clarification", repository={"owner": "acme", "name": f"spring.{U8}.desk"}
                ),
                _issue(4, "clarification", repository={"owner": "other", "name": f"x.{U8}.desk"}),
            ]
        ),
    )
    recorder.on(
        "GET",
        f"/api/v1/repos/acme/spring.{U8}.desk/issues/3/comments",
        ok([{"id": 1, "body": "A", "created_at": "2026-09-26T10:05:00+00:00", "user": {"id": 9}}]),
    )

    (found,) = await forgejo.threads.search_threads(
        PLATFORM, OrgId("acme"), ThreadKind.CLARIFICATION
    )

    assert (found.place, found.number, found.kind) == (
        f"acme/spring/@{U8}",
        3,
        ThreadKind.CLARIFICATION,
    )
    assert [comment.body for comment in found.comments] == ["A"]
    [search] = [
        dict(request.url.params)
        for request in recorder.seen
        if request.url.path == "/api/v1/repos/issues/search"
    ]
    assert (search["state"], search["labels"], search["owner"]) == (
        "open",
        "clarification",
        "acme",
    )


@pytest.mark.parametrize(
    ("kind", "repository", "expected"),
    [
        ("issues", "spring.contest", ("announcement", "acme/spring", None, None)),
        (
            "issue_comment",
            "spring.sum.task",
            ("announcement", "acme/spring", "acme/spring/sum", None),
        ),
        (
            "issue_comment",
            f"spring.{U8}.desk",
            ("clarification", "acme/spring", None, uuid.UUID(int=8)),
        ),
    ],
)
def test_an_event_about_a_thread_reads_as_the_change(
    forgejo: ForgejoForge, kind: str, repository: str, expected: tuple[object, ...]
) -> None:
    body = json.dumps(
        {
            "repository": {"name": repository, "owner": {"login": "acme"}},
            "issue": {"number": 5, "labels": [{"name": expected[0]}]},
        }
    ).encode()

    change = forgejo.threads.read_event(kind, body)

    assert change is not None
    asker = change.asker.entrant_id if change.asker is not None else None
    assert (change.kind.value, change.contest, change.task, asker) == expected
    assert change.thread.endswith("#5")


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("push", b'{"repository": {"name": "spring.contest", "owner": {"login": "acme"}}}'),
        ("issues", b"not json"),
        (
            "issues",
            b'{"repository": {"name": "x.workflow", "owner": {"login": "acme"}},'
            b' "issue": {"number": 1, "labels": [{"name": "announcement"}]}}',
        ),
        (
            "issues",
            b'{"repository": {"name": "spring.contest", "owner": {"login": "acme"}},'
            b' "issue": {"number": 1, "labels": []}}',
        ),
        (
            "issue_comment",
            b'{"repository": {"name": "spring.contest", "owner": {"login": "acme"}},'
            b' "issue": {"number": 1, "labels": [{"name": "announcement"}],'
            b' "pull_request": {"merged": false}}}',
        ),
        (
            "issues",
            b'{"repository": {"name": f"spring.{U8}.desk", "owner": {"login": "acme"}},'
            b' "issue": {"number": 1, "labels": [{"name": "announcement"}]}}',
        ),
    ],
)
def test_an_event_about_anything_else_reads_as_nothing(
    forgejo: ForgejoForge, kind: str, body: bytes
) -> None:
    assert forgejo.threads.read_event(kind, body) is None


async def test_roles_and_labels_that_exist_are_kept_on_a_rerun(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme-admin"},
                    {"id": 2, "name": "acme-manager"},
                    {"id": 3, "name": "acme-observer"},
                ]
            }
        ),
    )
    recorder.on("GET", "/api/v1/orgs/acme/labels", ok([{"id": 1, "name": "announcement"}]))

    await forgejo.orgs.create_roles(OrgId("acme"))
    await forgejo.orgs.create_thread_labels(OrgId("acme"))

    assert recorder.sent("POST", "/api/v1/orgs/acme/teams") == []
    labels = [body["name"] for body in recorder.sent("POST", "/api/v1/orgs/acme/labels")]
    assert labels == ["clarification", "answered"]


async def test_a_place_to_submit_is_deleted_only_while_it_holds_no_submission(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    workspace, task = WorkspaceId(f"acme/spring/@{U8}"), TaskId("acme/spring/sum")
    held = {"name": "submission/1", "commit": {"sha": "c-1", "created": "2026-09-30T10:00:00Z"}}
    recorder.on("GET", f"{repo}/tags", ok([held]), ok([{"name": "v-other"}]))
    recorder.on("DELETE", repo, httpx.Response(204))

    with pytest.raises(Conflict):
        await forgejo.workspaces.delete_submission_place(workspace, task)
    assert f"DELETE {repo}" not in recorder.calls()
    await forgejo.workspaces.delete_submission_place(workspace, task)

    assert recorder.calls().count(f"DELETE {repo}") == 1


async def test_a_place_to_submit_not_there_is_no_error(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    recorder.on("GET", f"{repo}/tags", ok({"message": "not found"}, 404))

    await forgejo.workspaces.delete_submission_place(
        WorkspaceId(f"acme/spring/@{U8}"), TaskId("acme/spring/sum")
    )

    assert f"DELETE {repo}" not in recorder.calls()


async def test_a_submission_is_written_as_the_contestant_and_named_at_that_commit(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    created = "2026-09-30T10:00:00Z"
    first = {"name": "submission/1", "commit": {"sha": "c-1", "created": created}}
    second = {
        "name": "submission/2",
        "message": "idempotency_key: key-12345678\n",
        "commit": {"sha": "c-bob", "created": created},
    }
    recorder.on("GET", f"{repo}/branches/main", ok({"commit": {"id": "head-0"}}))
    tree = [
        {"path": "files/submission/old.py", "sha": "b-old", "type": "blob"},
        {"path": "main.py", "sha": "b-main", "type": "blob"},
    ]
    recorder.on("GET", f"{repo}/git/trees/main", ok({"tree": tree}))
    recorder.on(
        "GET", f"{repo}/tags", ok([first, {"name": "v-other"}]), ok([first, second]), ok([])
    )
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-bob"}}))
    bob = AsUser(8, _credential())

    submission = await forgejo.workspaces.record_submission(
        bob,
        WorkspaceId(f"acme/spring/@{U8}"),
        TaskId("acme/spring/sum"),
        {"main.py": b"x"},
        key="key-12345678",
    )

    assert (submission.id, submission.number, submission.version) == (
        f"acme/spring/@{U8}/sum#2",
        2,
        "c-bob",
    )
    assert (submission.key, submission.at) == (
        "key-12345678",
        datetime(2026, 9, 30, 10, tzinfo=UTC),
    )
    assert recorder.headers("POST", f"{repo}/contents") == ["Bearer access"]
    [written] = recorder.sent("POST", f"{repo}/contents")
    assert [(entry["operation"], entry["path"]) for entry in written["files"]] == [
        ("delete", "files/submission/old.py"),
        ("update", "main.py"),
    ]
    assert recorder.sent("POST", f"{repo}/tags") == [
        {
            "tag_name": "submission/2",
            "target": "c-bob",
            "message": "idempotency_key: key-12345678\n",
        }
    ]
    assert recorder.headers("POST", f"{repo}/tags") == ["token admin"]


async def test_a_submissions_uploads_are_listed_in_a_commit_after_its_files(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    listed = {
        "name": "submission/2",
        "message": "idempotency_key: key-12345678\n",
        "commit": {"sha": "c-listed", "created": "2026-09-30T10:00:00Z"},
    }
    recorder.on("GET", f"{repo}/branches/main", ok({"commit": {"id": "head-0"}}))
    before = [
        {"path": ".gitattributes", "sha": "b-attributes", "type": "blob"},
        {"path": "files/data/old.bin", "sha": "b-old", "type": "blob"},
    ]
    after = [{"path": "files/data/big file.bin", "sha": "b-pointer", "type": "blob"}]
    recorder.on("GET", f"{repo}/git/trees/main", ok({"tree": before}), ok({"tree": after}))
    first = {"name": "submission/1", "commit": {"sha": "c-1", "created": "2026-09-29T10:00:00Z"}}
    recorder.on("GET", f"{repo}/tags", ok([first]), ok([first, listed]))
    recorder.on(
        "POST",
        f"{repo}/contents",
        ok({"commit": {"sha": "c-files"}}),
        ok({"commit": {"sha": "c-listed"}}),
    )
    pointer = pointer_text("a" * 64, 9)

    submission = await forgejo.workspaces.record_submission(
        AsUser(8, _credential()),
        WorkspaceId(f"acme/spring/@{U8}"),
        TaskId("acme/spring/sum"),
        {"files/data/big file.bin": pointer, "submission.json": b"{}"},
        key="key-12345678",
    )

    assert submission.version == "c-listed"
    files, listing = recorder.sent("POST", f"{repo}/contents")
    assert [(entry["operation"], entry["path"]) for entry in files["files"]] == [
        ("delete", ".gitattributes"),
        ("delete", "files/data/old.bin"),
        ("create", "files/data/big file.bin"),
        ("create", "submission.json"),
    ]
    [entry] = listing["files"]
    assert (entry["operation"], entry["path"]) == ("create", ".gitattributes")
    assert base64.b64decode(entry["content"]) == (
        b'"files/data/big file.bin" filter=lfs diff=lfs merge=lfs -text\n'
    )
    assert [body["target"] for body in recorder.sent("POST", f"{repo}/tags")] == ["c-listed"]


async def test_a_submission_number_another_took_first_is_taken_by_the_next(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    commit = {"sha": "c-bob", "created": "2026-09-30T10:00:00Z"}
    raced = {"name": "submission/1", "commit": {"sha": "c-other", "created": commit["created"]}}
    mine = {"name": "submission/2", "message": "idempotency_key: key-12345678\n", "commit": commit}
    recorder.on("GET", f"{repo}/branches/main", ok({}, 404))
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-bob"}}))
    recorder.on("GET", f"{repo}/tags", ok([]), ok([raced]), ok([raced, mine]))
    recorder.on("POST", f"{repo}/tags", ok({"message": "tag already exists"}, 409), ok({}))

    submission = await forgejo.workspaces.record_submission(
        AsUser(8, _credential()),
        WorkspaceId(f"acme/spring/@{U8}"),
        TaskId("acme/spring/sum"),
        {"main.py": b"x"},
        key="key-12345678",
    )

    assert submission.number == 2
    assert [body["tag_name"] for body in recorder.sent("POST", f"{repo}/tags")] == [
        "submission/1",
        "submission/2",
    ]
    [written] = recorder.sent("POST", f"{repo}/contents")
    assert written["new_branch"] == "main"


async def test_the_submissions_are_listed_with_their_keys_and_a_file_is_read_at_its_commit(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    commit = {"sha": "c-2", "created": "2026-09-30T10:00:00Z"}
    recorder.on(
        "GET",
        f"{repo}/tags",
        ok(
            [
                {
                    "name": "submission/2",
                    "message": "idempotency_key: k-2222222\n",
                    "commit": commit,
                },
                {"name": "scratch", "commit": commit},
                {"name": "submission/1", "commit": {**commit, "sha": "c-1"}},
            ]
        ),
    )
    recorder.on("GET", f"{repo}/media/files/submission/main.py", httpx.Response(200, content=b"x"))
    recorder.on("GET", f"{repo}/raw/files/submission/main.py", httpx.Response(200, content=b"p"))
    workspace, task = WorkspaceId(f"acme/spring/@{U8}"), TaskId("acme/spring/sum")

    listed = await forgejo.workspaces.list_submissions(workspace, task)
    content = await forgejo.workspaces.read_submission_file(
        AsUser(8, _credential()), listed[1].id, "files/submission/main.py", max_size=1
    )
    door = await forgejo.workspaces.download(
        AsUser(8, _credential()), listed[1].id, "files/submission/my main.py"
    )
    assert door.path == (f"{repo}/media/files/submission/my%20main.py?ref=c-2")
    assert door.authorization == "Bearer access"
    with pytest.raises(Rejected, match="larger than 0 bytes"):
        await forgejo.workspaces.read_submission_file(
            AsUser(8, _credential()), listed[1].id, "files/submission/main.py", max_size=0
        )

    assert [(made.number, made.version, made.key) for made in listed] == [
        (1, "c-1", None),
        (2, "c-2", "k-2222222"),
    ]
    assert content == b"x"
    read = next(request for request in recorder.seen if "/media/" in request.url.path)
    assert read.url.params["ref"] == "c-2"
    blob = await forgejo.workspaces.read_submission_blob(
        AsUser(8, _credential()), listed[1].id, "files/submission/main.py", max_size=1
    )
    assert blob == b"p"
    raw = next(request for request in recorder.seen if "/raw/" in request.url.path)
    assert raw.url.params["ref"] == "c-2"
    assert read.headers["Authorization"] == "Bearer access"


async def test_a_publication_tags_the_saved_commit_with_its_note_and_writes_nothing(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    created = "2026-09-29T10:00:00Z"
    recorder.on(
        "GET",
        f"{repo}/tags",
        ok(
            [
                {
                    "name": "published/1",
                    "message": "grading_changed: false\nchanges: []\n",
                    "commit": {"sha": "c-1", "created": created},
                },
                {"name": "v1", "message": "", "commit": {"sha": "c-0", "created": created}},
                {
                    "name": "published/2",
                    "message": "grading_changed: true\nchanges:\n- limits.rate changed\n",
                    "commit": {"sha": "c-2", "created": created},
                },
            ]
        ),
    )

    publication = await forgejo.workspaces.publish(
        TaskId("acme/spring/sum"), VersionId("c-3"), "grading_changed: false\n"
    )
    listed = await forgejo.workspaces.list_publications(TaskId("acme/spring/sum"))

    assert publication == "acme/spring/sum#3"
    assert recorder.sent("POST", f"{repo}/tags") == [
        {"tag_name": "published/3", "target": "c-3", "message": "grading_changed: false\n"}
    ]
    assert recorder.headers("POST", f"{repo}/tags") == ["token admin"]
    assert f"POST {repo}/contents" not in recorder.calls()
    assert [call for call in recorder.calls() if call.split(" ")[1].startswith("/api/repos")] == []
    assert [(entry.number, entry.version, entry.grading_changed) for entry in listed] == [
        (1, "c-1", False),
        (2, "c-2", True),
    ]
    assert listed[1].changes == ("limits.rate changed",)
    assert listed[1].id == "acme/spring/sum#2"
    assert listed[0].at == datetime(2026, 9, 29, 10, 0, tzinfo=UTC)


async def test_a_task_is_made_bare_and_secured_with_what_is_missing(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("GET", "/api/v1/orgs/acme", ok({"username": "acme"}))
    recorder.on("GET", f"{repo}/branches/main", ok({}, 404))
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-1"}}))
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )
    for team in (1, 2, 4, 5, 6):
        recorder.on("GET", f"/api/v1/teams/{team}/repos/acme/spring.sum.task", ok({}, 404))
    recorder.on("GET", "/api/v1/teams/3/repos/acme/spring.sum.task", ok({"id": 9}))
    recorder.on("GET", f"{repo}/branch_protections/**", ok({}, 404))
    recorder.on(
        "GET",
        f"{repo}/tag_protections",
        ok([{"id": 7, "name_pattern": "*", "whitelist_usernames": ["someone"]}]),
    )
    recorder.on("GET", repo, ok({"has_actions": False}))

    task = await forgejo.content.create_task(
        ContestId("acme/spring"), "sum", {"task.yaml": b"name: Sum\n"}
    )
    assert "PUT /api/v1/teams/1/repos/acme/spring.sum.task" not in recorder.calls()
    assert f"POST {repo}/branch_protections" not in recorder.calls()
    put_back = await forgejo.content.secure(task)

    assert task == "acme/spring/sum"
    attached = [call for call in recorder.calls() if call.startswith("PUT /api/v1/teams/")]
    assert attached == [
        f"PUT /api/v1/teams/{team}/repos/acme/spring.sum.task" for team in (1, 2, 4, 5, 6)
    ]
    # Every branch, the default one among them, and every tag is the
    # platform's alone, so nobody pushes a workflow of their own (P12, P30).
    assert f"GET {repo}/branch_protections/main" not in recorder.calls()
    assert recorder.sent("POST", f"{repo}/branch_protections") == [
        {"rule_name": "**", **PLATFORM_ONLY}
    ]
    assert recorder.sent("PATCH", f"{repo}/tag_protections/7") == [
        {"name_pattern": "*", "whitelist_usernames": ["platform-account"]}
    ]
    assert recorder.sent("PATCH", repo) == [{"has_actions": True}]
    assert put_back == 8


PLATFORM_ONLY = {
    "enable_push": True,
    "enable_push_whitelist": True,
    "push_whitelist_usernames": ["platform-account"],
    "push_whitelist_deploy_keys": False,
    "enable_merge_whitelist": True,
    "merge_whitelist_usernames": ["platform-account"],
    "apply_to_admins": True,
    "block_on_rejected_reviews": False,
}
"""A protected branch, which the platform alone writes."""


def _contest_teams_attached(recorder: Recorder) -> None:
    """acme/spring's three role teams, each attached to its repository."""
    teams = [{"id": team, "name": f"acme.spring-{role}"} for team, role in enumerate(Role, 1)]
    recorder.on("GET", "/api/v1/orgs/acme/teams/search", ok({"data": teams}))
    for team in range(1, len(teams) + 1):
        recorder.on("GET", f"/api/v1/teams/{team}/repos/acme/spring.contest", ok({"id": 9}))


async def test_a_place_already_written_by_the_platform_alone_is_left_as_it_is(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.contest"
    _contest_teams_attached(recorder)
    recorder.on(
        "GET", f"{repo}/branch_protections/main", ok({"branch_name": "main", **PLATFORM_ONLY})
    )

    await forgejo.content.secure(ContestId("acme/spring"))

    assert f"PATCH {repo}/branch_protections/main" not in recorder.calls()


@pytest.mark.parametrize(("named", "put_back"), [([], 0), (["platform-account", "mallory"], 1)])
async def test_a_workflows_protections_read_without_the_platform_are_left_unless_they_name_another(
    forgejo: ForgejoForge, recorder: Recorder, named: list[str], put_back: int
) -> None:
    """Forgejo names only a repository's readers in who may push, merge or
    tag, which leaves the platform out of a person's workflow's lists though
    it is kept there; a list naming anyone else is put back."""
    repo = "/api/v1/repos/ada/own.workflow"
    shown = {**PLATFORM_ONLY, "push_whitelist_usernames": named, "merge_whitelist_usernames": []}
    recorder.on("GET", f"{repo}/branch_protections/**", ok({"rule_name": "**", **shown}))
    tags = {"id": 7, "name_pattern": "*", "whitelist_usernames": named}
    recorder.on("GET", f"{repo}/tag_protections", ok([tags]))

    made = await forgejo.content.secure(WorkflowPlace(WorkflowId("ada/own")))

    assert recorder.sent("PATCH", f"{repo}/branch_protections/**") == [PLATFORM_ONLY] * put_back
    assert (
        recorder.sent("PATCH", f"{repo}/tag_protections/7")
        == [{"name_pattern": "*", "whitelist_usernames": ["platform-account"]}] * put_back
    )
    assert made == 2 * put_back


async def test_a_new_place_is_protected_for_the_platform_alone(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.contest"
    _contest_teams_attached(recorder)
    recorder.on("GET", f"{repo}/branch_protections/main", ok({}, 404))

    await forgejo.content.secure(ContestId("acme/spring"))

    assert recorder.sent("POST", f"{repo}/branch_protections") == [
        {"rule_name": "main", **PLATFORM_ONLY}
    ]


@pytest.mark.parametrize(
    ("found", "put_back"),
    [({"branch_name": "main"}, 1), ({"branch_name": "main", **PLATFORM_ONLY}, 0)],
)
async def test_a_protection_another_maker_put_on_a_new_place_meanwhile_is_put_right(
    forgejo: ForgejoForge, recorder: Recorder, found: dict[str, object], put_back: int
) -> None:
    repo = "/api/v1/repos/acme/spring.contest"
    _contest_teams_attached(recorder)
    recorder.on("GET", f"{repo}/branch_protections/main", ok({}, 404), ok(found))
    recorder.on(
        "POST",
        f"{repo}/branch_protections",
        ok({"message": "Branch protection already exist"}, 403),
    )

    made = await forgejo.content.secure(ContestId("acme/spring"))

    patched = recorder.sent("PATCH", f"{repo}/branch_protections/main")
    assert (made, patched) == (put_back, [PLATFORM_ONLY] * put_back)


@pytest.mark.parametrize("email", ["ada@acme.test", None])
async def test_a_save_the_platform_writes_for_someone_names_them_by_their_private_address(
    forgejo: ForgejoForge, recorder: Recorder, email: str | None
) -> None:
    """Forgejo's own address for an account that keeps its address private,
    which it knows for theirs as well, so a commit never shows the address
    they signed up with."""
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-3"}}))
    recorder.on("GET", f"{repo}/collaborators/Ada/permission", ok({"permission": "write"}))
    recorder.on(
        "GET",
        "/api/v1/users/search",
        ok({"data": [{"id": 7, "login": "Ada", "full_name": "Ada L", "email": email}]}),
    )

    await forgejo.content.save_files(
        PLATFORM,
        TaskId("acme/spring/sum"),
        {"task.yaml": b"a"},
        expected={"task.yaml": ConflictToken("blob-1")},
        message="Save",
        author=7,
    )

    (sent,) = recorder.sent("POST", f"{repo}/contents")
    person = {"name": "Ada L", "email": "ada@noreply.forge.test"}
    assert (sent["author"], sent["committer"]) == (person, person)
    assert recorder.headers("POST", f"{repo}/contents") == ["token admin"]


@pytest.mark.parametrize("permission", ["write", "admin", "owner", "read", "none", None])
@pytest.mark.parametrize("many", [False, True])
async def test_a_persons_write_checks_current_permission_before_writing(
    forgejo: ForgejoForge, recorder: Recorder, permission: str | None, many: bool
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("GET", f"{repo}/contents/task.yaml", ok({}, 404))
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))
    recorder.on(
        "GET",
        f"{repo}/collaborators/ada/permission",
        ok({"permission": permission}) if permission is not None else ok({}, 404),
    )
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-3"}}))
    recorder.on("POST", f"{repo}/contents/task.yaml", ok({"commit": {"sha": "c-3"}}))

    async def write() -> VersionId:
        if many:
            return await forgejo.content.save_files(
                PLATFORM,
                TaskId("acme/spring/sum"),
                {"task.yaml": b"a"},
                expected={},
                message="Save",
                author=7,
            )
        return await forgejo.content.write_file(
            PLATFORM,
            TaskId("acme/spring/sum"),
            "task.yaml",
            b"a",
            expected=None,
            message="Save",
            author=7,
        )

    if permission in {"write", "admin", "owner"}:
        assert await write() == VersionId("c-3")
    else:
        with pytest.raises(Forbidden, match="no longer have write access"):
            await write()
        assert not [request for request in recorder.seen if request.method != "GET"]
    assert recorder.calls().count("GET /api/v1/users/search") == 1
    assert recorder.calls().count(f"GET {repo}/collaborators/ada/permission") == 1


@pytest.mark.parametrize("many", [False, True])
async def test_a_platform_write_without_a_person_does_not_check_permissions(
    forgejo: ForgejoForge, recorder: Recorder, many: bool
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("GET", f"{repo}/contents/task.yaml", ok({}, 404))
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-3"}}))
    recorder.on("POST", f"{repo}/contents/task.yaml", ok({"commit": {"sha": "c-3"}}))
    if many:
        await forgejo.content.save_files(
            PLATFORM,
            TaskId("acme/spring/sum"),
            {"task.yaml": b"a"},
            expected={},
            message="Save",
        )
    else:
        await forgejo.content.write_file(
            PLATFORM,
            TaskId("acme/spring/sum"),
            "task.yaml",
            b"a",
            expected=None,
            message="Save",
        )
    assert not [
        request
        for request in recorder.seen
        if request.url.path.endswith("/permission") or request.url.path == "/api/v1/users/search"
    ]


async def test_a_save_is_one_commit_carrying_each_files_blob(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-2"}}))
    ada = AsUser(7, _credential())

    version = await forgejo.content.save_files(
        ada,
        TaskId("acme/spring/sum"),
        {"task.yaml": b"a", "plans/default.json": b"{}", "plans/old.json": None},
        expected={"task.yaml": ConflictToken("blob-1"), "plans/old.json": ConflictToken("b-o")},
        message="Save",
    )

    assert version == "c-2"
    (sent,) = recorder.sent("POST", f"{repo}/contents")
    assert (sent["branch"], sent["message"]) == ("main", "Save")
    assert sent["files"] == [
        {
            "operation": "create",
            "path": "plans/default.json",
            "content": base64.b64encode(b"{}").decode(),
        },
        {"operation": "delete", "path": "plans/old.json", "sha": "b-o"},
        {
            "operation": "update",
            "path": "task.yaml",
            "content": base64.b64encode(b"a").decode(),
            "sha": "blob-1",
        },
    ]
    assert recorder.headers("POST", f"{repo}/contents") == ["Bearer access"]


@pytest.mark.parametrize(
    ("listed", "token", "operations"),
    [
        (b"new", None, [("create", "-a.bin"), ("create", "z.bin"), ("create", ".gitattributes")]),
        (
            b"new",
            "b-list",
            [
                ("delete", ".gitattributes"),
                ("create", "-a.bin"),
                ("create", "z.bin"),
                ("update", ".gitattributes"),
            ],
        ),
        (None, "b-list", [("delete", ".gitattributes"), ("create", "-a.bin"), ("create", "z.bin")]),
    ],
    ids=["made", "changed", "removed"],
)
async def test_a_saves_list_of_large_files_comes_out_before_its_files_and_back_after(
    forgejo: ForgejoForge,
    recorder: Recorder,
    listed: bytes | None,
    token: str | None,
    operations: list[tuple[str, str]],
) -> None:
    # The forge applies the list as it stands at each file it writes, and
    # `-` sorts before `.`, so the order is not the paths'.
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c-2"}}))
    expected = {".gitattributes": ConflictToken(token)} if token is not None else {}

    await forgejo.content.save_files(
        PLATFORM,
        TaskId("acme/spring/sum"),
        {"z.bin": b"z", "-a.bin": b"a", ".gitattributes": listed},
        expected=expected,
        message="Save",
    )

    (sent,) = recorder.sent("POST", f"{repo}/contents")
    assert [(entry["operation"], entry["path"]) for entry in sent["files"]] == operations
    if token is not None:
        assert sent["files"][0]["sha"] == token
    if listed is not None:
        assert sent["files"][-1]["content"] == base64.b64encode(listed).decode()
        assert sent["files"][-1].get("sha") == token


async def test_the_files_at_a_version_are_read_page_by_page(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on("GET", f"{repo}/branches/main", ok({"commit": {"id": "head-1"}}))
    recorder.on(
        "GET",
        f"{repo}/git/trees/head-1",
        ok({"tree": [{"path": "a", "type": "blob", "sha": "s-a"}], "truncated": True}),
        ok(
            {
                "tree": [
                    {"path": "d", "type": "tree", "sha": "s-d"},
                    {"path": "d/b", "type": "blob", "sha": "s-b"},
                ],
                "truncated": False,
            }
        ),
    )

    files = await forgejo.content.list_files(PLATFORM, TaskId("acme/spring/sum"))

    assert files.version == "head-1"
    assert files.tokens == {"a": "s-a", "d/b": "s-b"}
    pages = [
        request.url.params["page"]
        for request in recorder.seen
        if request.url.path == f"{repo}/git/trees/head-1"
    ]
    assert pages == ["1", "2"]


async def test_contests_and_tasks_are_listed_by_a_search_of_what_the_caller_sees(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """A search matches the part anywhere in a name, so the answer is checked
    name by name; the org's number is read once.
    """
    recorder.on("GET", "/api/v1/orgs/acme", ok({"id": 42}))
    recorder.on(
        "GET",
        "/api/v1/repos/search",
        ok(
            {
                "ok": True,
                "data": [
                    {"name": "spring.contest"},
                    {"name": "autumn.contest"},
                    {"name": "spring.contest.task"},
                ],
            }
        ),
        ok(
            {
                "ok": True,
                "data": [
                    {"name": "spring.sum.task"},
                    {"name": "autumn.sum.task"},
                    {"name": f"spring.task.{U7}.sub"},
                ],
            }
        ),
    )
    ada = AsUser(7, _credential())

    contests = await forgejo.content.list_contests(ada, OrgId("acme"))
    tasks = await forgejo.content.list_tasks(ada, ContestId("acme/spring"))

    assert contests == ("acme/autumn", "acme/spring")
    assert tasks == ("acme/spring/sum",)
    searches = [
        dict(request.url.params)
        for request in recorder.seen
        if request.url.path == "/api/v1/repos/search"
    ]
    assert [(search["q"], search["uid"], search["exclusive"]) for search in searches] == [
        (".contest", "42", "true"),
        (".task", "42", "true"),
    ]
    assert set(recorder.headers("GET", "/api/v1/repos/search")) == {"Bearer access"}
    assert recorder.calls().count("GET /api/v1/orgs/acme") == 1
    assert "GET /api/v1/orgs/acme/repos" not in recorder.calls()


async def test_a_write_the_host_refuses_as_moved_is_read_again_and_repeated(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = f"/api/v1/repos/acme/spring.sum.{U8}.sub"
    recorder.on("GET", f"{repo}/branches/main", ok({"commit": {"id": "head-0"}}))
    recorder.on("GET", f"{repo}/git/trees/main", ok({"tree": []}))
    recorder.on(
        "POST",
        f"{repo}/contents",
        ok({"message": "the tree moved"}, 409),
        ok({"commit": {"sha": "c-2"}}),
    )
    made = {"name": "submission/1", "commit": {"sha": "c-2", "created": "2026-09-30T10:00:00Z"}}
    recorder.on("GET", f"{repo}/tags", ok([]), ok([made]))

    submission = await forgejo.workspaces.record_submission(
        AsUser(8, _credential()),
        WorkspaceId(f"acme/spring/@{U8}"),
        TaskId("acme/spring/sum"),
        {"main.py": b"x"},
        key="key-12345678",
    )

    assert submission.id == f"acme/spring/@{U8}/sum#1"
    assert recorder.calls().count(f"POST {repo}/contents") == 2
    assert recorder.calls().count(f"GET {repo}/git/trees/main") == 2
    assert recorder.sent("POST", f"{repo}/tags")[0]["target"] == "c-2"


async def test_a_workflow_under_a_person_is_made_and_written_by_the_platform_in_their_name(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/ada/classic.workflow"
    recorder.on("GET", "/api/v1/orgs/ada", ok({"message": "no such org"}, 404))
    recorder.on("GET", f"{repo}/branches/main", ok({}, 404))
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c"}}))
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))
    ada = AsUser(7, _credential())

    workflow = await forgejo.workflows.create_workflow(
        ada, "ada", "classic", {"workflow.yaml": b"steps: []"}
    )

    assert workflow == "ada/classic"
    assert recorder.headers("POST", "/api/v1/admin/users/ada/repos") == ["token admin"]
    assert recorder.sent("POST", "/api/v1/admin/users/ada/repos")[0]["private"] is False
    assert "POST /api/v1/user/repos" not in recorder.calls()
    assert recorder.headers("POST", f"{repo}/contents") == ["token admin"]
    (sent,) = recorder.sent("POST", f"{repo}/contents")
    assert sent["author"] == {"name": "Ada", "email": "ada@noreply.forge.test"}
    assert f"POST {repo}/branch_protections" not in recorder.calls()
    assert recorder.headers("PUT", f"{repo}/topics/unicon-workflow") == ["token admin"]


async def test_a_create_whose_repository_another_maker_filled_first_writes_nothing(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/grading.workflow"
    recorder.on("GET", "/api/v1/orgs/acme", ok({"username": "acme"}))
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))
    recorder.on("GET", f"{repo}/branches/main", ok({"name": "main"}))
    recorder.on("GET", repo, ok({"name": "grading.workflow", "topics": ["unicon-workflow"]}))
    recorder.on(
        "GET",
        f"{repo}/git/trees/main",
        ok({"tree": [{"path": "workflow.yaml", "type": "blob", "sha": "b"}]}),
    )

    with pytest.raises(Conflict):
        await forgejo.workflows.create_workflow(
            AsUser(7, _credential()),
            "acme",
            "grading",
            {"workflow.yaml": b"steps: []"},
        )

    assert f"POST {repo}/contents" not in recorder.calls()


LOST_PUSH = (
    "PushRejected Error: exit status 1 - remote: error: cannot lock ref 'refs/heads/main': "
    "reference already exists"
)
"""Forgejo's 403 to the later of two first commits of one repository."""


@pytest.mark.parametrize(
    ("message", "error"), [(LOST_PUSH, Conflict), ("PushRejected Error: hook declined", Forbidden)]
)
async def test_the_later_of_two_first_commits_is_a_conflict(
    forgejo: ForgejoForge, recorder: Recorder, message: str, error: type[Exception]
) -> None:
    """Both makers find the empty repository, and Forgejo refuses the later
    first commit as a rejected push; any other rejected push stays refused."""
    repo = "/api/v1/repos/acme/grading.workflow"
    recorder.on("GET", "/api/v1/orgs/acme", ok({"username": "acme"}))
    recorder.on("POST", "/api/v1/orgs/acme/repos", ok({"message": "already exists"}, 409))
    recorder.on("GET", f"{repo}/branches/main", ok({}, 404))
    recorder.on("POST", f"{repo}/contents", ok({"message": message}, 403))
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))
    recorder.on("GET", repo, ok({"name": "grading.workflow", "topics": ["unicon-workflow"]}))

    with pytest.raises(error):
        await forgejo.workflows.create_workflow(
            AsUser(7, _credential()), "acme", "grading", {"workflow.yaml": b"steps: []"}
        )


async def test_an_org_workflow_is_made_marked_and_written_by_the_platform(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/grading.workflow"
    recorder.on("GET", "/api/v1/orgs/acme", ok({"username": "acme"}))
    recorder.on("GET", f"{repo}/branches/main", ok({}, 404))
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c"}}))
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))

    workflow = await forgejo.workflows.create_workflow(
        AsUser(7, _credential()), "acme", "grading", {"workflow.yaml": b"steps: []"}
    )

    assert workflow == "acme/grading"
    assert recorder.headers("POST", "/api/v1/orgs/acme/repos") == ["token admin"]
    assert recorder.sent("POST", "/api/v1/orgs/acme/repos")[0]["private"] is False
    assert recorder.headers("POST", f"{repo}/contents") == ["token admin"]
    assert recorder.headers("PUT", f"{repo}/topics/unicon-workflow") == ["token admin"]


def _workflow_repo(recorder: Recorder, push: bool) -> str:
    repo = "/api/v1/repos/acme/grading.workflow"
    recorder.on(
        "GET",
        repo,
        ok(
            {
                "name": "grading.workflow",
                "topics": ["unicon-workflow"],
                "permissions": {"admin": False, "push": push, "pull": True},
            }
        ),
    )
    return repo


async def test_a_workflows_files_and_versions_are_written_as_the_platform_for_its_writer(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = _workflow_repo(recorder, push=True)
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))
    recorder.on("POST", f"{repo}/contents", ok({"commit": {"sha": "c"}}))
    manager = AsUser(7, _credential())
    workflow = WorkflowId("acme/grading")

    await forgejo.workflows.write_workflow_files(
        manager, workflow, {"workflow.yaml": WrittenEdit(b"steps: []", None)}, message="Edit"
    )
    await forgejo.workflows.create_workflow_version(manager, workflow, "v1", VersionId("c" * 40))

    assert recorder.headers("GET", repo) == ["Bearer access"] * 2
    assert recorder.headers("POST", f"{repo}/contents") == ["token admin"]
    (sent,) = recorder.sent("POST", f"{repo}/contents")
    assert sent["author"] == {"name": "Ada", "email": "ada@noreply.forge.test"}
    assert recorder.headers("POST", f"{repo}/tags") == ["token admin"]
    assert recorder.sent("POST", f"{repo}/tags") == [{"tag_name": "v1", "target": "c" * 40}]


async def test_someone_who_only_reads_a_workflow_writes_nothing_to_it(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    _workflow_repo(recorder, push=False)
    observer = AsUser(8, _credential())
    workflow = WorkflowId("acme/grading")

    with pytest.raises(Forbidden):
        await forgejo.workflows.write_workflow_files(
            observer, workflow, {"workflow.yaml": WrittenEdit(b"x", None)}, message="Edit"
        )
    with pytest.raises(Forbidden):
        await forgejo.workflows.create_workflow_version(observer, workflow, "v1")

    assert [call for call in recorder.calls() if not call.startswith("GET ")] == []


async def test_a_workflow_is_locked_for_the_platform_with_every_branch_and_version(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/ada/classic.workflow"
    recorder.on("GET", f"{repo}/branch_protections/**", ok({}, 404))

    put_back = await forgejo.content.secure(WorkflowPlace(WorkflowId("ada/classic")))

    assert put_back == 2
    assert recorder.sent("POST", f"{repo}/branch_protections") == [
        {"rule_name": "**", **PLATFORM_ONLY}
    ]
    assert recorder.sent("POST", f"{repo}/tag_protections") == [
        {"name_pattern": "*", "whitelist_usernames": ["platform-account"]}
    ]
    assert f"GET {repo}" not in recorder.calls()
    assert "PUT /api/v1/teams" not in " ".join(recorder.calls())


async def test_a_spent_refresh_is_forbidden_and_a_wrong_registration_is_misconfigured(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "POST",
        "/login/oauth/access_token",
        httpx.Response(400, json={"error": "unauthorized_client", "error_description": "used"}),
        httpx.Response(400, json={"error": "invalid_client"}),
    )
    with pytest.raises(Forbidden):
        await forgejo.identity.refresh_credential(_credential())
    with pytest.raises(Misconfigured):
        await forgejo.identity.refresh_credential(_credential())


async def test_a_sign_in_exchanges_the_code_and_reads_the_nonce(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    claims = base64.urlsafe_b64encode(b'{"nonce":"n-1"}').decode().rstrip("=")
    recorder.on(
        "POST",
        "/login/oauth/access_token",
        ok(
            {
                "access_token": "a",
                "refresh_token": "r",
                "expires_in": 3600,
                "id_token": f"x.{claims}.y",
            }
        ),
    )
    recorder.on("GET", "/login/oauth/userinfo", ok({"sub": "7", "preferred_username": "ada"}))

    signed = await forgejo.identity.complete_sign_in(code="c", verifier="v")

    assert signed.user.id == 7
    assert signed.nonce == "n-1"
    form = recorder.seen[0].content.decode()
    assert "code_verifier=v" in form and "client_secret=secret" in form
    assert forgejo.identity.sign_up_url() == "http://forge.test/user/sign_up"
    assert forgejo.identity.public_url() == "http://forge.test"


async def test_a_deleted_person_loses_what_they_own_and_keeps_what_others_read(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))
    recorder.on("GET", "/api/v1/users/ada/repos", ok([{"name": "classic.workflow"}]))

    await forgejo.identity.delete_user(7)

    calls = recorder.calls()
    assert calls.index("DELETE /api/v1/repos/ada/classic.workflow") < calls.index(
        "DELETE /api/v1/admin/users/ada"
    )
    deletion = next(
        request for request in recorder.seen if request.url.path == "/api/v1/admin/users/ada"
    )
    assert "purge" not in str(deletion.url)


CAROL = {"id": 9, "login": "carol", "full_name": "", "email": None}


async def test_an_event_push_is_made_once_for_the_org(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    url = "http://backend:8000/api/v1/events/forge/acme"
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/hooks",
        ok([]),
        ok([{"id": 3, "config": {"url": url}}]),
    )

    await forgejo.orgs.create_event_push(OrgId("acme"), url=url, secret="s3cret")
    await forgejo.orgs.create_event_push(OrgId("acme"), url=url, secret="s3cret")

    assert recorder.calls().count("POST /api/v1/orgs/acme/hooks") == 1
    (sent,) = recorder.sent("POST", "/api/v1/orgs/acme/hooks")
    assert sent["type"] == "forgejo"
    assert sent["active"] is True
    assert sent["config"] == {"url": url, "content_type": "json", "secret": "s3cret"}
    assert set(sent["events"]) >= {"push", "create", "delete", "issues", "issue_comment"}


async def test_an_orgs_own_fields_are_read_as_the_platform(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/orgs/acme",
        ok({"username": "acme", "full_name": "ACME", "description": "Acme Corp"}),
        ok({"username": "acme", "full_name": "", "description": ""}),
        ok({}, 404),
    )

    named = await forgejo.orgs.read_org(OrgId("acme"))
    bare = await forgejo.orgs.read_org(OrgId("acme"))

    assert named == OrgProfile(display_name="ACME", description="Acme Corp")
    assert bare == OrgProfile(display_name=None, description="")
    with pytest.raises(NotFound):
        await forgejo.orgs.read_org(OrgId("acme"))
    assert recorder.headers("GET", "/api/v1/orgs/acme") == ["token admin"] * 3


async def test_an_org_is_deleted_and_one_not_there_is_no_error(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/orgs/acme/repos", ok([]), ok([]), ok({}, 404))
    recorder.on("DELETE", "/api/v1/orgs/acme", httpx.Response(204), ok({}, 404))

    await forgejo.orgs.delete_org(OrgId("acme"))
    await forgejo.orgs.delete_org(OrgId("acme"))
    await forgejo.orgs.delete_org(OrgId("acme"))

    assert recorder.headers("DELETE", "/api/v1/orgs/acme") == ["token admin"] * 2


async def test_an_org_that_still_holds_a_place_is_refused(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/orgs/acme/repos", ok([{"name": "spring.contest"}]))

    with pytest.raises(Rejected):
        await forgejo.orgs.delete_org(OrgId("acme"))

    assert "DELETE /api/v1/orgs/acme" not in recorder.calls()


async def test_a_place_is_deleted_with_its_own_teams_and_no_others(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok(
            {
                "data": [
                    {"id": 1, "name": "acme.spring-admin"},
                    {"id": 2, "name": "acme.spring-manager"},
                    {"id": 3, "name": "acme.spring-observer"},
                    {"id": 4, "name": "acme.spring.sum-admin"},
                    {"id": 5, "name": "acme.spring.sum-manager"},
                    {"id": 6, "name": "acme.spring.sum-observer"},
                ]
            }
        ),
    )
    recorder.on("DELETE", "/api/v1/repos/acme/spring.sum.task", httpx.Response(204))

    await forgejo.content.delete_place(TaskId("acme/spring/sum"))

    deletions = [call for call in recorder.calls() if call.startswith("DELETE")]
    assert deletions == [
        "DELETE /api/v1/teams/4",
        "DELETE /api/v1/teams/5",
        "DELETE /api/v1/teams/6",
        "DELETE /api/v1/repos/acme/spring.sum.task",
    ]


async def test_a_place_whose_repository_stays_gets_its_teams_back_with_their_members(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    contest = [
        {"id": 1, "name": "acme.spring-admin"},
        {"id": 2, "name": "acme.spring-manager"},
        {"id": 3, "name": "acme.spring-observer"},
    ]
    task = [
        {"id": 4, "name": "acme.spring.sum-admin"},
        {"id": 5, "name": "acme.spring.sum-manager"},
        {"id": 6, "name": "acme.spring.sum-observer"},
    ]
    made = [
        {"id": 14, "name": "acme.spring.sum-admin"},
        {"id": 15, "name": "acme.spring.sum-manager"},
        {"id": 16, "name": "acme.spring.sum-observer"},
    ]
    # Read for the members and to delete; then, at each step of making the
    # teams again, without the task's until they are made.
    searches = [ok({"data": contest + task})] * 6 + [ok({"data": contest})] * 6
    recorder.on("GET", "/api/v1/orgs/acme/teams/search", *searches, ok({"data": contest + made}))
    recorder.on("GET", "/api/v1/teams/5/members", ok([USER]))
    recorder.on("DELETE", "/api/v1/repos/acme/spring.sum.task", ok({"message": "no"}, 422))
    recorder.on("POST", "/api/v1/orgs/acme/teams", *(ok(team, 201) for team in made))
    for team in made:
        recorder.on("GET", f"/api/v1/teams/{team['id']}/repos/acme/spring.sum.task", ok({}, 404))

    with pytest.raises(Rejected):
        await forgejo.content.delete_place(TaskId("acme/spring/sum"))

    calls = recorder.calls()
    assert [call for call in calls if call.startswith("PUT")] == [
        "PUT /api/v1/teams/14/repos/acme/spring.sum.task",
        "PUT /api/v1/teams/15/repos/acme/spring.sum.task",
        "PUT /api/v1/teams/16/repos/acme/spring.sum.task",
        "PUT /api/v1/teams/15/members/ada",
    ]


async def test_a_place_not_there_is_no_error(forgejo: ForgejoForge, recorder: Recorder) -> None:
    recorder.on("GET", "/api/v1/orgs/acme/teams/search", ok({"data": []}))
    recorder.on("DELETE", "/api/v1/repos/acme/spring.contest", ok({}, 404))

    await forgejo.content.delete_place(ContestId("acme/spring"))

    assert recorder.calls().count("DELETE /api/v1/repos/acme/spring.contest") == 1


async def test_a_role_is_revoked_from_its_own_team_and_no_other(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/orgs/acme/teams/search",
        ok({"data": [{"id": 5, "name": "acme-manager"}, {"id": 1, "name": "acme-admin"}]}),
    )
    recorder.on("GET", "/api/v1/teams/1/members", ok([USER, CAROL]))
    recorder.on("GET", "/api/v1/users/search", ok({"data": [CAROL]}))

    holders = await forgejo.orgs.holders_of(Scope("acme"), Role.ADMIN)
    await forgejo.orgs.revoke_role(9, Scope("acme"), Role.ADMIN)

    assert [holder.id for holder in holders] == [7, 9]
    assert "DELETE /api/v1/teams/1/members/carol" in recorder.calls()
    assert "DELETE /api/v1/teams/5/members/carol" not in recorder.calls()


async def test_anyones_roles_are_read_in_one_listing_the_platform_asks_for_them(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [{**USER, "id": 8, "login": "bob"}]}))
    recorder.on(
        "GET",
        "/api/v1/user/teams",
        ok(
            [
                {"id": 1, "name": "acme.spring-manager", "organization": {"username": "acme"}},
                {"id": 3, "name": "acme-ci", "organization": {"username": "acme"}},
            ]
        ),
    )

    grants = await forgejo.orgs.roles_of_user(8)

    assert grants == (RoleGrant(Scope("acme", "spring"), Role.MANAGER),)
    assert recorder.calls().count("GET /api/v1/user/teams") == 1
    assert recorder.headers("GET", "/api/v1/user/teams") == ["token admin"]
    (listing,) = [request for request in recorder.seen if request.url.path == "/api/v1/user/teams"]
    assert listing.url.params["sudo"] == "bob"


async def test_an_account_is_created_and_found_by_its_name(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("POST", "/api/v1/admin/users", ok(CAROL, 201))
    recorder.on("GET", "/api/v1/users/search", ok({"data": [CAROL]}))
    recorder.on("GET", "/api/v1/users/carol", ok(CAROL))

    created = await forgejo.identity.create_user(
        "carol",
        "a@unicon.invalid",
        "pw-1",
        must_change_password=False,
    )
    found = await forgejo.identity.find_user_by_username("carol")

    assert created.id == found.id == 9
    (sent,) = recorder.sent("POST", "/api/v1/admin/users")
    assert (sent["must_change_password"], sent["password"]) == (False, "pw-1")


async def test_a_name_goes_into_a_path_quoted_whole_and_a_dot_segment_reaches_nothing(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/bob/repos?x#y", ok({**USER, "login": "bob/repos?x#y"}))
    content = base64.b64encode(b"x").decode()
    recorder.on(
        "GET",
        "/api/v1/repos/acme/spring.contest/contents/notes/a b?.md",
        ok({"type": "file", "sha": "blob-1", "content": content}),
    )

    found = await forgejo.identity.find_user_by_username("bob/repos?x#y")
    await forgejo.content.read_file(PLATFORM, ContestId("acme/spring"), "notes/a b?.md")

    assert found.username == "bob/repos?x#y"
    assert [request.url.raw_path for request in recorder.seen] == [
        b"/api/v1/users/bob%2Frepos%3Fx%23y",
        b"/api/v1/repos/acme/spring.contest/contents/notes/a%20b%3F.md",
    ]
    for dots in ("..", ".", ""):
        with pytest.raises(NotFound):
            await forgejo.identity.find_user_by_username(dots)
    with pytest.raises(NotFound):
        await forgejo.content.read_file(PLATFORM, ContestId("acme/spring"), "../secrets")
    assert len(recorder.seen) == 2


async def test_a_version_is_read_at_its_tags_commit_whatever_its_name_spells(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/grading.workflow"
    named, tagged = "a" * 40, "b" * 40
    recorder.on("GET", repo, ok({"name": "grading.workflow", "topics": ["unicon-workflow"]}))
    recorder.on("GET", f"{repo}/tags", ok([{"name": named, "commit": {"sha": tagged}}]))
    recorder.on("GET", f"{repo}/contents/workflow.yaml", ok({"type": "file", "sha": "s"}))

    await forgejo.workflows.read_workflow_file(
        AsUser(7, _credential()), WorkflowId("acme/grading"), named, "workflow.yaml"
    )

    [read] = [seen for seen in recorder.seen if seen.url.path == f"{repo}/contents/workflow.yaml"]
    assert read.url.params["ref"] == tagged


async def test_a_workflows_files_but_no_link_are_listed_and_read_at_the_commit_given(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/grading.workflow"
    commit = "c" * 40
    recorder.on("GET", repo, ok({"name": "grading.workflow", "topics": ["unicon-workflow"]}))
    recorder.on(
        "GET",
        f"{repo}/git/trees/{commit}",
        ok(
            {
                "tree": [
                    {
                        "path": "diff/program.yaml",
                        "type": "blob",
                        "mode": "100644",
                        "sha": "b",
                        "size": 2,
                    },
                    {"path": "diff/linked.yaml", "type": "blob", "mode": "120000", "sha": "l"},
                ]
            }
        ),
    )
    recorder.on(
        "GET",
        f"{repo}/contents/diff/program.yaml",
        ok({"type": "file", "sha": "b", "content": base64.b64encode(b"{}").decode(), "size": 2}),
    )
    ada, workflow = AsUser(7, _credential()), WorkflowId("acme/grading")

    listed = await forgejo.workflows.workflow_files(ada, workflow, VersionId(commit))
    read = await forgejo.workflows.read_workflow_at(
        ada, workflow, VersionId(commit), "diff/program.yaml"
    )

    assert (listed.version, dict(listed.tokens)) == (commit, {"diff/program.yaml": "b"})
    assert dict(listed.sizes) == {"diff/program.yaml": 2}
    assert read.content == b"{}"
    [seen] = [seen for seen in recorder.seen if seen.url.path.endswith("/program.yaml")]
    assert seen.url.params["ref"] == commit


async def test_a_workflows_files_are_read_at_a_commit_and_never_at_a_name(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/grading.workflow"
    recorder.on("GET", repo, ok({"name": "grading.workflow", "topics": ["unicon-workflow"]}))
    ada, workflow = AsUser(7, _credential()), WorkflowId("acme/grading")

    for name in ("v1", "main"):
        with pytest.raises(NotFound):
            await forgejo.workflows.workflow_files(ada, workflow, VersionId(name))
        with pytest.raises(NotFound):
            await forgejo.workflows.read_workflow_at(
                ada, workflow, VersionId(name), "diff/program.yaml"
            )
    assert [seen.url.path for seen in recorder.seen if seen.url.path != repo] == []


async def test_a_workflows_readme_start_is_read_as_a_range_of_its_media_at_a_commit(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/grading.workflow"
    commit = "c" * 40
    recorder.on("GET", repo, ok({"name": "grading.workflow", "topics": ["unicon-workflow"]}))
    recorder.on("GET", f"{repo}/media/README.md", httpx.Response(206, content=b"# Grading"))
    ada, workflow = AsUser(7, _credential()), WorkflowId("acme/grading")

    read = await forgejo.workflows.read_workflow_media_prefix(
        ada, workflow, VersionId(commit), "README.md", size=65536
    )

    assert read == b"# Grading"
    [seen] = [seen for seen in recorder.seen if seen.url.path.endswith("/README.md")]
    assert seen.url.params["ref"] == commit
    assert seen.headers["Range"] == "bytes=0-65535"
    with pytest.raises(NotFound):
        await forgejo.workflows.read_workflow_media_prefix(
            ada, workflow, VersionId("v1"), "README.md", size=65536
        )


async def test_a_workflow_version_is_the_commit_its_tag_stands_at(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/grading.workflow"
    recorder.on("GET", repo, ok({"name": "grading.workflow", "topics": ["unicon-workflow"]}))
    recorder.on(
        "GET",
        f"{repo}/tags",
        ok(
            [
                {"name": "v2", "commit": {"sha": "d" * 40}},
                {"name": "v1", "commit": {"sha": "c" * 40}},
            ]
        ),
    )
    ada, workflow = AsUser(7, _credential()), WorkflowId("acme/grading")

    assert await forgejo.workflows.workflow_version(ada, workflow, "v1") == "c" * 40
    with pytest.raises(NotFound):
        await forgejo.workflows.workflow_version(ada, workflow, "v3")


@pytest.mark.parametrize("user_id", [0, -1])
async def test_an_id_no_user_can_have_is_no_user_and_asks_nothing(
    forgejo: ForgejoForge, recorder: Recorder, user_id: int
) -> None:
    """Forgejo's search filters by `uid` only when it is above 0, so 0
    answers whoever comes first."""
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))

    with pytest.raises(NotFound):
        await forgejo.identity.find_user(user_id)
    assert [seen for seen in recorder.seen if seen.url.path == "/api/v1/users/search"] == []


async def test_a_search_answering_another_user_is_no_user(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on("GET", "/api/v1/users/search", ok({"data": [USER]}))

    with pytest.raises(NotFound):
        await forgejo.identity.find_user(8)


async def test_reading_a_folder_as_a_file_or_a_file_as_a_folder_is_not_found(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """Forgejo's contents answer a list for a folder and one entry for a
    file, so either asked as the other is not there, as the fake says."""
    contents = "/api/v1/repos/acme/spring.contest/contents"
    recorder.on("GET", f"{contents}/public", ok([{"type": "file", "path": "public/a", "size": 1}]))
    recorder.on("GET", f"{contents}/contest.yaml", ok({"type": "file", "path": "contest.yaml"}))

    with pytest.raises(NotFound):
        await forgejo.content.read_file(PLATFORM, ContestId("acme/spring"), "public")
    with pytest.raises(NotFound):
        await forgejo.content.list_tree(PLATFORM, ContestId("acme/spring"), "contest.yaml")


async def test_a_file_over_forgejos_inline_size_is_read_whole_through_the_raw_endpoint(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """Forgejo's contents leave `content` empty past its largest inline blob
    (10 MiB by default), and so does its blobs endpoint, each with the right
    `size`; an empty read saved back would empty the file. The raw endpoint
    reads it whole, at the commit the contents name."""
    whole = b"x" * 20
    repo = "/api/v1/repos/acme/spring.contest"
    recorder.on(
        "GET",
        f"{repo}/contents/data.txt",
        ok(
            {
                "type": "file",
                "sha": "blob-9",
                "content": "",
                "size": len(whole),
                "last_commit_sha": "c-9",
            }
        ),
    )
    recorder.on(
        "GET", f"{repo}/git/blobs/blob-9", ok({"sha": "blob-9", "content": "", "size": len(whole)})
    )
    recorder.on("GET", f"{repo}/raw/data.txt", httpx.Response(200, content=whole))

    read = await forgejo.content.read_file(PLATFORM, ContestId("acme/spring"), "data.txt")

    assert (read.content, read.token) == (whole, ConflictToken("blob-9"))
    raw = next(request for request in recorder.seen if "/raw/" in request.url.path)
    assert raw.url.params["ref"] == "c-9"


async def test_a_short_read_of_a_file_is_an_error_never_its_content(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """A file whose bytes do not come back whole is not read as fewer bytes."""
    repo = "/api/v1/repos/acme/spring.contest"
    recorder.on(
        "GET",
        f"{repo}/contents/data.txt",
        ok({"type": "file", "sha": "blob-9", "content": "", "size": 20, "last_commit_sha": "c-9"}),
    )
    recorder.on("GET", f"{repo}/raw/data.txt", httpx.Response(200, content=b"x" * 7))

    with pytest.raises(Unavailable):
        await forgejo.content.read_file(PLATFORM, ContestId("acme/spring"), "data.txt")


async def test_a_read_names_the_commit_holding_the_file_and_a_door_reads_it_there(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """A read names the commit that last changed the file, or the version it
    was read at when the forge names none; the door is the media endpoint
    for the file at that commit, a large-file upload's bytes included, with
    each segment quoted and the person's own credential, and calls nothing.
    """
    repo = "/api/v1/repos/acme/spring.sum.task"
    commit = "c" * 40
    recorder.on(
        "GET",
        f"{repo}/contents/data/a.txt",
        ok({"type": "file", "sha": "b-1", "content": "eA==", "size": 1, "last_commit_sha": commit}),
        ok({"type": "file", "sha": "b-1", "content": "eA==", "size": 1}),
    )
    task = TaskId("acme/spring/sum")
    ada = AsUser(7, _credential())

    latest = await forgejo.content.read_file(ada, task, "data/a.txt")
    unnamed = await forgejo.content.read_file(ada, task, "data/a.txt", at=VersionId("d" * 40))
    seen = len(recorder.seen)
    door = await forgejo.content.media_door(ada, task, "data/my file#1.bin", at=VersionId(commit))

    assert (latest.version, unnamed.version) == (commit, "d" * 40)
    assert door.path == f"{repo}/media/data/my%20file%231.bin?ref={commit}"
    assert door.authorization == "Bearer access"
    assert len(recorder.seen) == seen


async def test_a_read_at_a_name_the_forge_names_no_commit_for_names_no_version(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """A branch's or a tag's name moves, so a read at one with no commit
    from the forge gives no version a download could be refused at."""
    repo = "/api/v1/repos/acme/spring.sum.task"
    recorder.on(
        "GET", f"{repo}/contents/data/a.txt", ok({"type": "file", "sha": "b-1", "content": "eA=="})
    )

    read = await forgejo.content.read_file(
        PLATFORM, TaskId("acme/spring/sum"), "data/a.txt", at=VersionId("published/1")
    )

    assert read.version is None


async def test_a_listing_names_the_commit_holding_each_file_as_listed(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    repo = "/api/v1/repos/acme/spring.sum.task"
    commit = "e" * 40
    recorder.on(
        "GET",
        f"{repo}/contents/data",
        ok(
            [
                {"type": "file", "path": "data/a.bin", "size": 9, "last_commit_sha": commit},
                {"type": "dir", "path": "data/more", "last_commit_sha": commit},
                {"type": "file", "path": "data/b.bin", "size": 1},
            ]
        ),
    )

    listed = await forgejo.content.list_tree(PLATFORM, TaskId("acme/spring/sum"), "data")

    assert [(entry.path, entry.version) for entry in listed] == [
        ("data/a.bin", commit),
        ("data/more", None),
        ("data/b.bin", None),
    ]


async def test_a_listing_gives_each_files_blob_as_its_token_and_a_folder_none(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "GET",
        "/api/v1/repos/acme/spring.sum.task/contents/tests/main/1",
        ok(
            [
                {"type": "file", "path": "tests/main/1/input", "size": 4, "sha": "a" * 40},
                {"type": "dir", "path": "tests/main/1/more", "sha": "b" * 40},
            ]
        ),
    )

    listed = await forgejo.content.list_tree(PLATFORM, TaskId("acme/spring/sum"), "tests/main/1")

    assert [entry.token for entry in listed] == [ConflictToken("a" * 40), None]


async def test_blobs_are_read_many_to_a_call_within_the_urls_length(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    path = "/api/v1/repos/acme/spring.sum.task/git/blobs"
    shas = [f"{index:040x}" for index in range(100)]

    # Every call answers every blob but one; each takes those it asked for.
    blobs = [
        {
            "sha": sha,
            "size": 3,
            "encoding": "base64",
            "content": base64.b64encode(sha[-3:].encode()).decode(),
        }
        for sha in shas
        if sha != shas[7]
    ]
    recorder.on("GET", path, ok(blobs))

    found = await forgejo.content.read_blobs(
        PLATFORM, TaskId("acme/spring/sum"), [ConflictToken(sha) for sha in shas]
    )

    # 45 SHA-1s fit one URL, so 100 take three calls; one the forge did not
    # answer for is left out.
    asked = [request.url.params["shas"] for request in recorder.seen]
    assert len(asked) == 3
    assert all(len(shas_) <= 1900 for shas_ in asked)
    assert len(found) == 99 and ConflictToken(shas[7]) not in found
    assert found[ConflictToken(shas[0])] == shas[0][-3:].encode()
    assert {request.url.path for request in recorder.seen} == {path}


async def test_an_account_whose_email_is_taken_is_a_conflict_as_a_taken_name_is(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    recorder.on(
        "POST",
        "/api/v1/admin/users",
        ok({"message": "e-mail already in use [email: a@unicon.invalid]"}, 422),
        ok({"message": "user already exists [name: bob]"}, 422),
    )

    for username in ("ada", "bob"):
        with pytest.raises(Conflict):
            await forgejo.identity.create_user(
                username, "a@unicon.invalid", "pw-1", must_change_password=True
            )


async def test_removing_a_file_with_no_token_is_a_conflict_while_it_is_there(
    forgejo: ForgejoForge, recorder: Recorder
) -> None:
    """As the fake and the port say: no token means "not there", so a file
    that is there has moved since, and one that is not cannot be removed."""
    contents = "/api/v1/repos/acme/spring.contest/contents"
    recorder.on("GET", f"{contents}/notes.md", ok({"type": "file", "sha": "b-1", "content": ""}))
    recorder.on("GET", f"{contents}/gone.md", ok({"message": "not found"}, 404))
    contest = ContestId("acme/spring")

    with pytest.raises(Conflict):
        await forgejo.content.save_files(
            PLATFORM, contest, {"notes.md": None}, expected={}, message="Remove"
        )
    with pytest.raises(NotFound):
        await forgejo.content.save_files(
            PLATFORM, contest, {"gone.md": None}, expected={}, message="Remove"
        )
    assert recorder.sent("POST", f"{contents}") == []


@pytest.mark.parametrize("query", ["", "needle"])
async def test_workflow_search_filters_one_page_and_keeps_its_next_page(
    forgejo: ForgejoForge, recorder: Recorder, query: str
) -> None:
    ada = AsUser(7, _credential())
    workflow = {
        "id": 91,
        "owner": {"login": "bob"},
        "name": "special.workflow",
        "topics": ["unicon-workflow"],
        "private": False,
        "description": "Find a needle",
    }
    records = [workflow] if not query else [workflow, {"id": 92, "name": "ordinary", "topics": []}]
    recorder.on(
        "GET",
        "/api/v1/repos/search",
        httpx.Response(200, json={"data": records}, headers={"X-Total-Count": "41"}),
    )
    recorder.on("GET", "/api/v1/repos/bob/special.workflow/tags", ok([{"name": "v1"}]))
    found, following = await forgejo.workflows.search_workflows(
        ada, q=query, scope=None, page=1, limit=20
    )
    assert [(each.owner, each.name, each.description, each.key) for each in found] == [
        ("bob", "special", "Find a needle", "91")
    ]
    assert following == 2
    request = next(each for each in recorder.seen if each.url.path == "/api/v1/repos/search")
    assert request.url.params["includeDesc"] == "true"
    assert "is_private" not in request.url.params
    assert request.url.params["q"] == (query or "unicon-workflow")
    assert request.url.params.get("topic") == ("true" if not query else None)

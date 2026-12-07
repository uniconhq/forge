"""The Forgejo CI adapter against a real Forgejo. Runs only when
`UNICON_LIVE_FORGE_ADMIN_PASSWORD` also gives the platform account's
password. A grading's run is started at its task's tag with a token of its
own, which reads its submission's repo and no other until it is deleted.
When `UNICON_LIVE_EXEC_SLOT` also names a slot whose `unicon-exec-<slot>`
runner is up, the run's one job checks the task out with the job token and
the submission with the grading's token on that runner, and the run is
read back as the platform, its artifact downloaded and read as the sweep
reads it.
"""

import asyncio
import base64
import json
import os
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

import httpx
import pytest

from forge.adapters.ci.forgejo import TOKEN_PREFIX, ForgejoCi, ForgejoGrading
from forge.adapters.forgejo_http import ForgejoAuth, Http
from forge.adapters.http import new_client
from forge.adapters.ids import TaskRef, WorkspaceRef, publication_id, submission_id
from forge.domain.grading import EXEC_LABEL, GRADE_FILE, Dispatch, RunInput
from forge.domain.ids import OrgId, VersionId
from forge.domain.names import EntrantOwner
from forge.domain.step_data import read_artifact, zip_cap
from forge.services.run_read import download
from tests.live.conftest import ADMIN_TOKEN, LIVE, URL, delete_org, platform_account

ADMIN_PASSWORD = os.environ.get("UNICON_LIVE_FORGE_ADMIN_PASSWORD")
SLOT = os.environ.get("UNICON_LIVE_EXEC_SLOT")

pytestmark = [
    *LIVE,
    pytest.mark.skipif(not ADMIN_PASSWORD, reason="no platform password given"),
]

GRADE = """\
on:
  workflow_dispatch:
    inputs:
      run: {type: string, required: true}
jobs:
  solution:
    runs-on: unicon-exec-${{ fromJSON(inputs.run).exec_slot }}
    steps:
      - uses: actions/checkout@main
        with: {path: step/in}
      - uses: actions/checkout@main
        with:
          repository: ${{ fromJSON(inputs.run).submission_repo }}
          ref: ${{ fromJSON(inputs.run).submission_commit }}
          token: ${{ fromJSON(inputs.run).submission_token }}
          path: step/sub
      - run: |
          mkdir -p step/out/out && cp step/in/answer.txt step/sub/code.txt step/out/out/
          echo '{"schema_version": 6, "outputs": {"outcome": "accepted"}}' > step/out/outputs.json
      - uses: forgejo/upload-artifact@main
        with: {name: out-solution, path: step/out}
"""


def _files(admin: httpx.Client, org: str, repo: str, files: dict[str, str]) -> str:
    """The repo made with `files` on `main`; the commit they are in."""
    made = admin.post(
        f"/api/v1/orgs/{org}/repos",
        json={"name": repo, "private": True, "auto_init": True, "default_branch": "main"},
    )
    assert made.status_code == 201, made.text
    made = admin.post(
        f"/api/v1/repos/{org}/{repo}/contents",
        json={
            "branch": "main",
            "message": "Files",
            "files": [
                {
                    "operation": "create",
                    "path": path,
                    "content": base64.b64encode(text.encode()).decode(),
                }
                for path, text in files.items()
            ],
        },
    )
    assert made.status_code == 201, made.text
    return str(made.json()["commit"]["sha"])


@pytest.fixture(scope="module")
def task(admin: httpx.Client, stamp: str) -> Iterator[tuple[TaskRef, WorkspaceRef, str]]:
    """A task repo whose grading file is tagged `published/1`, and an
    entrant's submission of it with its commit.
    """
    ref = TaskRef(f"live-ci-{stamp}", "spring", "echo")
    workspace = WorkspaceRef(ref.org, ref.contest, EntrantOwner(uuid.uuid4()))
    made = admin.post("/api/v1/orgs", json={"username": ref.org, "visibility": "private"})
    assert made.status_code == 201, made.text
    _files(
        admin, ref.org, ref.repo, {f".forgejo/workflows/{GRADE_FILE}": GRADE, "answer.txt": "42"}
    )
    turned_on = admin.patch(f"/api/v1/repos/{ref.org}/{ref.repo}", json={"has_actions": True})
    assert turned_on.status_code == 200, turned_on.text
    made = admin.post(
        f"/api/v1/repos/{ref.org}/{ref.repo}/tags",
        json={"tag_name": "published/1", "target": "main"},
    )
    assert made.status_code == 201, made.text
    commit = _files(admin, ref.org, workspace.submission_repo(ref.task), {"code.txt": "print(42)"})
    yield ref, workspace, commit
    delete_org(admin, ref.org)


@pytest.fixture
async def grading(admin: httpx.Client) -> AsyncIterator[ForgejoGrading]:
    assert URL and ADMIN_TOKEN and ADMIN_PASSWORD
    client = Http(new_client(URL), ForgejoAuth(ADMIN_TOKEN))
    try:
        yield ForgejoCi(
            client, platform_account=platform_account(admin), password=ADMIN_PASSWORD
        ).grading
    finally:
        await client.aclose()


def _dispatch(task: tuple[TaskRef, WorkspaceRef, str]) -> Dispatch:
    ref, workspace, commit = task
    return Dispatch(
        grading=uuid.uuid4(),
        org=OrgId(ref.org),
        publication=publication_id(ref, 1),
        workflow=GRADE_FILE,
        submission=submission_id(workspace, ref.task, 1),
        submission_version=VersionId(commit),
    )


async def test_a_gradings_token_reads_its_submission_alone_until_it_is_deleted(
    admin: httpx.Client,
    task: tuple[TaskRef, WorkspaceRef, str],
    grading: ForgejoGrading,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref, workspace, _ = task
    given: list[str] = []
    text = RunInput.text

    def kept(self: RunInput, repo: str, commit: str, token: str) -> str:
        made = text(self, repo, commit, token)
        given.append(made)
        return made

    monkeypatch.setattr(RunInput, "text", kept)
    row = _dispatch(task)
    # No runner takes this slot, so the run waits.
    await grading.start(row, RunInput(["r1"], "nowhere", {}, {}))

    token = json.loads(given[0])["submission_token"]
    submission = f"/api/v1/repos/{ref.org}/{workspace.submission_repo(ref.task)}"
    as_token = {"Authorization": f"token {token}"}
    assert httpx.get(f"{URL}{submission}", headers=as_token).status_code == 200
    assert httpx.get(f"{URL}/api/v1/repos/{ref.org}/{ref.repo}", headers=as_token).status_code in (
        403,
        404,
    )
    assert row.grading in await grading.token_holders()
    listed = admin.get(f"/api/v1/users/{platform_account(admin)}/tokens").json()
    assert f"{TOKEN_PREFIX}{row.grading}" in [each["name"] for each in listed]

    await grading.drop_token(row.grading)
    await grading.drop_token(row.grading)

    assert row.grading not in await grading.token_holders()
    assert httpx.get(f"{URL}{submission}", headers=as_token).status_code == 401


@pytest.mark.skipif(not SLOT, reason="no live exec runner named")
async def test_a_run_lands_on_its_exec_runner_reads_its_submission_and_is_read_back(
    admin: httpx.Client, task: tuple[TaskRef, WorkspaceRef, str], grading: ForgejoGrading
) -> None:
    assert SLOT
    ref, _, _ = task
    row = _dispatch(task)

    run = await grading.start(row, RunInput(["r1"], SLOT, {"solution": 5}, {"solution": 256}))

    state = await grading.run_state(ref.id, run.id)
    for _ in range(300):
        if state.ended(datetime.now(UTC)):
            break
        await asyncio.sleep(1)
        state = await grading.run_state(ref.id, run.id)
    await grading.drop_token(row.grading)
    assert state.status == "success"
    jobs = admin.get(f"/api/v1/repos/{ref.org}/{ref.repo}/actions/runs/{run.id}/jobs").json()
    assert [(job["name"], job["runs_on"]) for job in jobs] == [
        ("solution", [EXEC_LABEL.format(slot=SLOT)])
    ]
    (artifact,) = await grading.artifacts(ref.id, run.id)
    assert (artifact.name, artifact.expired) == ("out-solution", False)
    with tempfile.TemporaryFile() as file:
        await download(grading.artifact_zip(ref.id, artifact.id), zip_cap(1, 2, None), file)
        file.seek(0)
        found = read_artifact(file, item_mb=1, items=2, ceiling=None)
        assert found.outputs == {"schema_version": 6, "outputs": {"outcome": "accepted"}}
        assert found.open("out/answer.txt").read() == b"42"
        assert found.open("out/code.txt").read() == b"print(42)"

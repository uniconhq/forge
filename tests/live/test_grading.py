"""The Forgejo CI adapter against a real Forgejo with its runners. Runs only
when `UNICON_LIVE_EXEC_SLOT` also names a slot whose `unicon-exec-<slot>`
runner is up: an org is set up, a task's grading file is dispatched at its
tag, its one job checks the task out with the org's secret on that runner,
and the run is read back as the org's account, its artifact downloaded and
read as the sweep reads it.
"""

import asyncio
import base64
import os
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from forge.adapters.ci.forgejo import ForgejoCi, ForgejoGrading
from forge.adapters.forgejo_http import ForgejoAuth, Http
from forge.adapters.http import new_client
from forge.adapters.ids import TaskRef, publication_id
from forge.domain.grading import EXEC_LABEL, GRADE_FILE, Dispatch, RunInput
from forge.domain.identity import AsOrgAccount, OrgAccountRef
from forge.domain.ids import OrgId
from forge.domain.step_data import read_artifact, zip_cap
from forge.services.run_read import download
from tests.live.conftest import ADMIN_TOKEN, LIVE, PASSWORD, URL, delete_org, delete_user, make_user

SLOT = os.environ.get("UNICON_LIVE_EXEC_SLOT")

pytestmark = [
    *LIVE,
    pytest.mark.skipif(not SLOT, reason="no live exec runner named"),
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
        with: {token: "${{ secrets.UNICON_CHECKOUT }}", path: step/in}
      - run: |
          mkdir -p step/out/out && cp step/in/answer.txt step/out/out/
          echo '{"schema_version": 6, "outputs": {"outcome": "accepted"}}' > step/out/outputs.json
      - uses: forgejo/upload-artifact@main
        with: {name: out-solution, path: step/out}
"""


@pytest.fixture(scope="module")
def task(admin: httpx.Client, stamp: str) -> Iterator[tuple[TaskRef, dict[str, Any]]]:
    """A task repo whose grading file is tagged `published/1`, in an org its
    CI account owns.
    """
    ref = TaskRef(f"live-ci-{stamp}", "spring", "echo")
    account = make_user(admin, f"live-ci-{stamp}-account")
    made = admin.post(f"/api/v1/admin/users/{account['login']}/orgs", json={"username": ref.org})
    assert made.status_code == 201, made.text
    made = admin.post(
        f"/api/v1/orgs/{ref.org}/repos",
        json={"name": ref.repo, "private": True, "auto_init": True, "default_branch": "main"},
    )
    assert made.status_code == 201, made.text
    turned_on = admin.patch(f"/api/v1/repos/{ref.org}/{ref.repo}", json={"has_actions": True})
    assert turned_on.status_code == 200, turned_on.text
    files = {f".forgejo/workflows/{GRADE_FILE}": GRADE, "answer.txt": "42"}
    made = admin.post(
        f"/api/v1/repos/{ref.org}/{ref.repo}/contents",
        json={
            "branch": "main",
            "message": "Publish",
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
    made = admin.post(
        f"/api/v1/repos/{ref.org}/{ref.repo}/tags",
        json={"tag_name": "published/1", "target": "main"},
    )
    assert made.status_code == 201, made.text
    yield ref, account
    delete_org(admin, ref.org)
    delete_user(admin, account["login"])


@pytest.fixture
async def grading() -> AsyncIterator[ForgejoGrading]:
    assert URL and ADMIN_TOKEN
    client = Http(new_client(URL), ForgejoAuth(ADMIN_TOKEN))
    try:
        yield ForgejoCi(client).grading
    finally:
        await client.aclose()


def dispatch_token(admin: httpx.Client, username: str) -> str:
    """The org account's token as `org_accounts` mints it."""
    minted = httpx.post(
        f"{admin.base_url}/api/v1/users/{username}/tokens",
        auth=(username, PASSWORD),
        json={"name": "dispatch", "scopes": ["write:repository"]},
        timeout=30,
    )
    assert minted.status_code == 201, minted.text
    return str(minted.json()["sha1"])


async def test_a_dispatched_run_lands_on_its_exec_runner_and_is_read_back(
    admin: httpx.Client, task: tuple[TaskRef, dict[str, Any]], grading: ForgejoGrading
) -> None:
    assert SLOT
    ref, account = task
    org = OrgId(ref.org)
    await grading.set_up_org(org, OrgAccountRef(account["login"], account["id"], PASSWORD))
    as_ = AsOrgAccount(ref.org, forge_token=dispatch_token(admin, account["login"]))
    row = Dispatch(
        grading=uuid.uuid4(),
        org=org,
        publication=publication_id(ref, 1),
        workflow=GRADE_FILE,
        submission=None,
        submission_version=None,
    )

    run = await grading.start(
        as_, row, RunInput(["r1"], [], SLOT, {"solution": 5}, {"solution": 256})
    )

    assert run.number == 1
    state = await grading.run_state(as_, ref.id, run.id)
    for _ in range(300):
        if state.ended(datetime.now(UTC)):
            break
        await asyncio.sleep(1)
        state = await grading.run_state(as_, ref.id, run.id)
    assert state.status == "success"
    jobs = admin.get(f"/api/v1/repos/{ref.org}/{ref.repo}/actions/runs/{run.id}/jobs").json()
    assert [(job["name"], job["runs_on"]) for job in jobs] == [
        ("solution", [EXEC_LABEL.format(slot=SLOT)])
    ]
    (artifact,) = await grading.artifacts(as_, ref.id, run.id)
    assert (artifact.name, artifact.expired) == ("out-solution", False)
    with tempfile.TemporaryFile() as file:
        await download(grading.artifact_zip(as_, ref.id, artifact.id), zip_cap(1, 1, None), file)
        file.seek(0)
        found = read_artifact(file, item_mb=1, items=1, ceiling=None)
        assert found.outputs == {"schema_version": 6, "outputs": {"outcome": "accepted"}}
        assert found.open("out/answer.txt").read() == b"42"
    await grading.tear_down_org(org)
    assert admin.get(f"/api/v1/orgs/{ref.org}/actions/secrets").json() == []

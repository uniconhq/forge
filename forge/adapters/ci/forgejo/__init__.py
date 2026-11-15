"""The CI's area over Forgejo Actions (6.1): an org's checkout secret, a
task's run dispatched at its publication's tag, and the run and its
artifacts read back. Each call is a few lines on the client the git host's
adapter shares: the org's account dispatches and reads, and the platform
keeps the secrets.
"""

import base64
import contextlib
from collections.abc import AsyncGenerator
from datetime import datetime

from forge.adapters.forgejo_http import Http
from forge.adapters.http import json_of, list_of, segment
from forge.adapters.ids import PUBLISHED_PREFIX, parse_publication, parse_submission, parse_task
from forge.domain.ci_files.jobs import CHECKOUT_SECRET
from forge.domain.errors import NotFound, Rejected
from forge.domain.grading import DISPATCH_INPUT_MAX, Artifact, Dispatch, Run, RunInput, RunState
from forge.domain.identity import PLATFORM, AsOrgAccount, OrgAccountRef
from forge.domain.ids import OrgId, RunId, TaskId

CHECKOUT_TOKEN = "unicon-checkout"
CHECKOUT_SCOPES = ["read:repository"]


class ForgejoCi:
    def __init__(self, http: Http) -> None:
        self.grading = ForgejoGrading(http)

    async def aclose(self) -> None:
        """The client is closed by whoever built it."""


class ForgejoGrading:
    def __init__(self, http: Http) -> None:
        self._http = http

    async def set_up_org(self, org: OrgId, account: OrgAccountRef) -> None:
        token = await self._checkout_token(account)
        await self._http.call(
            PLATFORM,
            "PUT",
            f"/api/v1/orgs/{segment(org)}/actions/secrets/{CHECKOUT_SECRET}",
            json={"data": token},
        )

    async def tear_down_org(self, org: OrgId) -> None:
        with contextlib.suppress(NotFound):
            await self._http.call(
                PLATFORM, "DELETE", f"/api/v1/orgs/{segment(org)}/actions/secrets/{CHECKOUT_SECRET}"
            )

    async def start(self, as_: AsOrgAccount, row: Dispatch, run: RunInput) -> Run:
        repo, commit = "", ""
        if row.submission is not None and row.submission_version is not None:
            workspace, name, _ = parse_submission(row.submission)
            repo = f"{workspace.org}/{workspace.submission_repo(name)}"
            commit = str(row.submission_version)
        try:
            inputs = {"run": run.text(repo, commit)}
        except ValueError as exc:
            raise Rejected(str(exc)) from None
        if row.results is not None:
            if len(row.results.encode()) > DISPATCH_INPUT_MAX:
                raise Rejected(f"the results link is over {DISPATCH_INPUT_MAX} bytes")
            inputs["results"] = row.results
        task, number = parse_publication(row.publication)
        made = json_of(
            await self._http.call(
                as_,
                "POST",
                f"/api/v1/repos/{segment(task.org)}/{segment(task.repo)}/actions/workflows/"
                f"{segment(row.workflow)}/dispatches",
                json={
                    "ref": f"{PUBLISHED_PREFIX}{number}",
                    "inputs": inputs,
                    "return_run_info": True,
                },
            )
        )
        if not isinstance(made.get("id"), int) or not isinstance(made.get("run_number"), int):
            raise Rejected("the CI answered without a run")
        return Run(RunId(str(made["id"])), made["run_number"])

    async def run_state(self, as_: AsOrgAccount, task: TaskId, run: RunId) -> RunState:
        found = json_of(await self._http.call(as_, "GET", self._run(task, run)))
        started = found.get("started")
        return RunState(
            str(found["status"]),
            None if started is None else datetime.fromisoformat(started),
            datetime.fromisoformat(found["updated"]),
        )

    async def artifacts(self, as_: AsOrgAccount, task: TaskId, run: RunId) -> list[Artifact]:
        listed = await self._http.get_all(as_, f"{self._run(task, run)}/artifacts")
        return [
            Artifact(each["id"], each["name"], each["size_in_bytes"], each["expired"])
            for each in listed
        ]

    def artifact_zip(self, as_: AsOrgAccount, task: TaskId, artifact: int) -> AsyncGenerator[bytes]:
        return self._http.stream(as_, f"{self._repo(task)}/actions/artifacts/{artifact}/zip")

    async def _checkout_token(self, account: OrgAccountRef) -> str:
        """A `read:repository` token of the org's account, made with its
        password; the one made before is deleted first, since Forgejo
        refuses a second token of one name."""
        basic = base64.b64encode(f"{account.username}:{account.password}".encode()).decode()
        headers = {"Authorization": f"Basic {basic}"}
        path = f"/api/v1/users/{segment(account.username)}/tokens"
        for token in list_of(await self._http.request("GET", path, headers=headers)):
            if token.get("name") == CHECKOUT_TOKEN:
                await self._http.request("DELETE", f"{path}/{token['id']}", headers=headers)
        minted = await self._http.request(
            "POST", path, json={"name": CHECKOUT_TOKEN, "scopes": CHECKOUT_SCOPES}, headers=headers
        )
        return str(json_of(minted)["sha1"])

    def _repo(self, task: TaskId) -> str:
        found = parse_task(task)
        return f"/api/v1/repos/{segment(found.org)}/{segment(found.repo)}"

    def _run(self, task: TaskId, run: RunId) -> str:
        return f"{self._repo(task)}/actions/runs/{segment(run)}"

"""The CI's area over Forgejo Actions (6.1): a task's run dispatched at its
publication's tag, the run and its artifacts read back, all as the
platform, and each grading's token. Each call is a few lines on the client
the git host's adapter shares.

A grading's token is a `read:repository` token of the platform's account
limited to the submission's one repo. Forgejo makes and deletes a token
only for its account's password, so those two calls sign in with it.
"""

import base64
import contextlib
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime

from forge.adapters.forgejo_http import Http
from forge.adapters.http import json_of, segment
from forge.adapters.ids import PUBLISHED_PREFIX, parse_publication, parse_submission, parse_task
from forge.domain.errors import NotFound, Rejected
from forge.domain.grading import DISPATCH_INPUT_MAX, Artifact, Dispatch, Run, RunInput, RunState
from forge.domain.identity import PLATFORM
from forge.domain.ids import RunId, TaskId

TOKEN_PREFIX = "grading-"
TOKEN_SCOPES = ["read:repository"]


class ForgejoCi:
    def __init__(self, http: Http, *, platform_account: str, password: str) -> None:
        self.grading = ForgejoGrading(http, platform_account=platform_account, password=password)

    async def aclose(self) -> None:
        """The client is closed by whoever built it."""


class ForgejoGrading:
    def __init__(self, http: Http, *, platform_account: str, password: str) -> None:
        self._http = http
        self._tokens = f"/api/v1/users/{segment(platform_account)}/tokens"
        basic = base64.b64encode(f"{platform_account}:{password}".encode()).decode()
        self._basic = {"Authorization": f"Basic {basic}"}

    async def start(self, row: Dispatch, run: RunInput) -> Run:
        repo, commit, token = "", "", ""
        if row.submission is not None and row.submission_version is not None:
            workspace, name, _ = parse_submission(row.submission)
            repo = f"{workspace.org}/{workspace.submission_repo(name)}"
            commit = str(row.submission_version)
            token = await self._token(row.grading, workspace.org, workspace.submission_repo(name))
        try:
            inputs = {"run": run.text(repo, commit, token)}
        except ValueError as exc:
            raise Rejected(str(exc)) from None
        if row.results is not None:
            if len(row.results.encode()) > DISPATCH_INPUT_MAX:
                raise Rejected(f"the results link is over {DISPATCH_INPUT_MAX} bytes")
            inputs["results"] = row.results
        task, number = parse_publication(row.publication)
        made = json_of(
            await self._http.call(
                PLATFORM,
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

    async def token_holders(self) -> list[uuid.UUID]:
        names = [str(token["name"]) for token in await self._http.get_all(PLATFORM, self._tokens)]
        return [
            uuid.UUID(name.removeprefix(TOKEN_PREFIX))
            for name in names
            if name.startswith(TOKEN_PREFIX)
        ]

    async def drop_token(self, grading: uuid.UUID) -> None:
        with contextlib.suppress(NotFound):
            await self._http.request(
                "DELETE", f"{self._tokens}/{TOKEN_PREFIX}{grading}", headers=self._basic
            )

    async def run_state(self, task: TaskId, run: RunId) -> RunState:
        found = json_of(await self._http.call(PLATFORM, "GET", self._run(task, run)))
        started = found.get("started")
        return RunState(
            str(found["status"]),
            None if started is None else datetime.fromisoformat(started),
            datetime.fromisoformat(found["updated"]),
        )

    async def artifacts(self, task: TaskId, run: RunId) -> list[Artifact]:
        listed = await self._http.get_all(PLATFORM, f"{self._run(task, run)}/artifacts")
        return [
            Artifact(each["id"], each["name"], each["size_in_bytes"], each["expired"])
            for each in listed
        ]

    def artifact_zip(self, task: TaskId, artifact: int) -> AsyncGenerator[bytes]:
        return self._http.stream(PLATFORM, f"{self._repo(task)}/actions/artifacts/{artifact}/zip")

    async def _token(self, grading: uuid.UUID, owner: str, repo: str) -> str:
        """The grading's token, named by it and limited to `owner/repo`."""
        minted = await self._http.request(
            "POST",
            self._tokens,
            json={
                "name": f"{TOKEN_PREFIX}{grading}",
                "scopes": TOKEN_SCOPES,
                "repositories": [{"owner": owner, "name": repo}],
            },
            headers=self._basic,
        )
        return str(json_of(minted)["sha1"])

    def _repo(self, task: TaskId) -> str:
        found = parse_task(task)
        return f"/api/v1/repos/{segment(found.org)}/{segment(found.repo)}"

    def _run(self, task: TaskId, run: RunId) -> str:
        return f"{self._repo(task)}/actions/runs/{segment(run)}"

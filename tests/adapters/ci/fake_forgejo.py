"""Forgejo's Actions API in memory, answering each call the CI adapter makes
over a mock transport, with the controls the in-memory CI has: `begin`,
`end`, `forget`, `upload` and `expire` move a run along, and `unavailable`
makes every call answer 503. Every request is kept in `seen`. The
platform's tokens are listed with its admin token, and made and deleted,
by name, only with its password. As Forgejo 17.0.1 does, a token limited to
repos reads only those (`reads`), an artifact's zip is its body with no
redirect, and a run's artifacts come newest first, 30 a page unless asked,
50 at most.
"""

import base64
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from forge.adapters import http
from forge.adapters.ci.forgejo import ForgejoCi
from forge.adapters.forgejo_http import ForgejoAuth
from forge.domain.clock import Clock
from forge.domain.ids import RunId

ADMIN = "admin"
PLATFORM_ACCOUNT = "unicon-backend"
PASSWORD = "secret"
URL = "http://forgejo.test"

TOKENS = re.compile(rf"/api/v1/users/{PLATFORM_ACCOUNT}/tokens(?:/([^/]+))?")
DISPATCH = re.compile(r"/api/v1/repos/([^/]+/[^/]+)/actions/workflows/([^/]+)/dispatches")
RUN = re.compile(r"/api/v1/repos/([^/]+/[^/]+)/actions/runs/(\d+)(/artifacts)?")
ZIP = re.compile(r"/api/v1/repos/([^/]+/[^/]+)/actions/artifacts/(\d+)/zip")


@dataclass
class HeldRun:
    repo: str
    workflow: str
    ref: str
    text: str
    results: str | None
    number: int
    updated: datetime
    status: str = "waiting"
    started: datetime | None = None
    gone: bool = False
    artifacts: dict[int, tuple[str, bytes, bool]] = field(default_factory=dict)


class FakeForgejo:
    def __init__(self, clock: Clock) -> None:
        self.runs: dict[RunId, HeldRun] = {}
        self.tokens: list[dict[str, Any]] = []
        self.unavailable = False
        self.seen: list[httpx.Request] = []
        self._clock = clock
        self._ids = 0
        client = httpx.AsyncClient(base_url=URL, transport=httpx.MockTransport(self.handle))
        self.ci = ForgejoCi(
            http.Http(client, ForgejoAuth(ADMIN), backoff_seconds=0),
            platform_account=PLATFORM_ACCOUNT,
            password=PASSWORD,
        )
        self.grading = self.ci.grading

    def reads(self, token: str, repo: str) -> bool:
        """Whether `token` reads the private repo `repo`."""
        return any(
            each["sha1"] == token and repo in [held["full_name"] for held in each["repositories"]]
            for each in self.tokens
        )

    def begin(self, run: RunId) -> None:
        found = self.runs[run]
        found.status = "running"
        found.started = found.updated = self._clock.now()

    def end(self, run: RunId, status: str = "success") -> None:
        found = self.runs[run]
        found.status = status
        found.updated = self._clock.now()

    def forget(self, run: RunId) -> None:
        self.runs[run].gone = True

    def upload(self, run: RunId, name: str, content: bytes) -> int:
        made = self._next()
        self.runs[run].artifacts[made] = (name, content, False)
        return made

    def expire(self, run: RunId, name: str) -> None:
        found = self.runs[run].artifacts
        for key, (each, content, _) in list(found.items()):
            if each == name:
                found[key] = (each, content, True)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.unavailable:
            return httpx.Response(503)
        path, method = request.url.path, request.method
        if found := TOKENS.fullmatch(path):
            return self._tokens(request, found[1])
        if request.headers.get("Authorization") != f"token {ADMIN}":
            return httpx.Response(401)
        if (found := DISPATCH.fullmatch(path)) and method == "POST":
            return self._dispatch(found[1], found[2], json.loads(request.content))
        if found := RUN.fullmatch(path):
            held = self.runs.get(RunId(found[2]))
            if held is None or held.gone or held.repo != found[1]:
                return _missing()
            if found[3]:
                return httpx.Response(200, json=_page(request, self._listed(held)))
            return httpx.Response(200, json=self._run(RunId(found[2]), held))
        if found := ZIP.fullmatch(path):
            return self._zip(found[1], int(found[2]))
        return _missing()

    def _tokens(self, request: httpx.Request, name: str | None) -> httpx.Response:
        basic = base64.b64encode(f"{PLATFORM_ACCOUNT}:{PASSWORD}".encode()).decode()
        given = request.headers.get("Authorization")
        if request.method == "GET" and given == f"token {ADMIN}":
            return httpx.Response(200, json=_page(request, self.tokens))
        if given != f"Basic {basic}":
            return httpx.Response(401, json={"message": "auth method not allowed"})
        if request.method == "DELETE":
            if not any(each["name"] == name for each in self.tokens):
                return _missing()
            self.tokens[:] = [each for each in self.tokens if each["name"] != name]
            return httpx.Response(204)
        made = json.loads(request.content)
        if any(each["name"] == made["name"] for each in self.tokens):
            return httpx.Response(400, json={"message": "access token name has been used already"})
        minted = {
            "id": self._next(),
            "name": made["name"],
            "scopes": made["scopes"],
            "repositories": [
                {**each, "full_name": f"{each['owner']}/{each['name']}"}
                for each in made.get("repositories", [])
            ],
            "sha1": f"token-{len(self.seen)}",
        }
        self.tokens.append(minted)
        return httpx.Response(201, json=minted)

    def _dispatch(self, repo: str, workflow: str, body: dict[str, Any]) -> httpx.Response:
        number = 1 + sum(1 for held in self.runs.values() if held.repo == repo)
        made = RunId(str(self._next()))
        inputs = body["inputs"]
        self.runs[made] = HeldRun(
            repo,
            workflow,
            body["ref"],
            inputs["run"],
            inputs.get("results"),
            number,
            self._clock.now(),
        )
        return httpx.Response(201, json={"id": int(made), "run_number": number, "jobs": []})

    def _zip(self, repo: str, artifact: int) -> httpx.Response:
        found = self._artifact(artifact)
        if found is None or found[0] != repo or found[1]:
            return _missing()
        return httpx.Response(200, content=found[2])

    def _artifact(self, artifact: int) -> tuple[str, bool, bytes] | None:
        for held in self.runs.values():
            if not held.gone and artifact in held.artifacts:
                _, content, expired = held.artifacts[artifact]
                return held.repo, expired, content
        return None

    def _run(self, run: RunId, held: HeldRun) -> dict[str, Any]:
        return {
            "id": int(run),
            "run_number": held.number,
            "status": held.status,
            "started": None if held.started is None else _when(held.started),
            "updated": _when(held.updated),
        }

    def _listed(self, held: HeldRun) -> list[dict[str, Any]]:
        return [
            {"id": key, "name": name, "size_in_bytes": len(content), "expired": expired}
            for key, (name, content, expired) in reversed(held.artifacts.items())
        ]

    def _next(self) -> int:
        self._ids += 1
        return self._ids


def _page(request: httpx.Request, listed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    limit = min(int(request.url.params.get("limit", 30)), 50)
    page = int(request.url.params.get("page", 1))
    return listed[(page - 1) * limit : page * limit]


def _when(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _missing() -> httpx.Response:
    return httpx.Response(404, json={"message": "not found"})

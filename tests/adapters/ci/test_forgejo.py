"""The Forgejo CI adapter's calls on the wire: a run dispatched at the
publication's tag by the platform with its inputs, a grading of a
submission given a token of its own that reads that submission's repo
alone, the tokens listed and deleted by their gradings, and the run and its
artifacts read back as the platform, every page of them.
"""

import base64
import json
import uuid

import pytest

from forge.adapters.ci.forgejo import TOKEN_PREFIX, TOKEN_SCOPES
from forge.adapters.ids import TaskRef, WorkspaceRef, publication_id, submission_id
from forge.domain.errors import Rejected
from forge.domain.grading import (
    DISPATCH_INPUT_MAX,
    GRADE_FILE,
    SCORE_FILE,
    Dispatch,
    RunInput,
    RunState,
)
from forge.domain.ids import OrgId, VersionId
from forge.domain.names import EntrantOwner
from forge.testing import FakeClock
from tests.adapters.ci.fake_forgejo import ADMIN, PASSWORD, PLATFORM_ACCOUNT, FakeForgejo

ISLANDS = TaskRef("acme", "spring", "islands")
ENTRANT = WorkspaceRef("acme", "spring", EntrantOwner(uuid.UUID(int=1)))
RUN = RunInput(["r1"], "small", {"exec-mean": 5}, {"exec-mean": 256})


def _score(results: str) -> Dispatch:
    return Dispatch(
        grading=uuid.uuid4(),
        org=OrgId("acme"),
        publication=publication_id(ISLANDS, 3),
        workflow=SCORE_FILE,
        submission=None,
        submission_version=None,
        results=results,
    )


def _grading(number: int) -> Dispatch:
    return Dispatch(
        grading=uuid.uuid4(),
        org=OrgId("acme"),
        publication=publication_id(ISLANDS, 3),
        workflow=GRADE_FILE,
        submission=submission_id(ENTRANT, ISLANDS.task, number),
        submission_version=VersionId("c" * 40),
    )


async def test_a_grading_reads_its_own_submission_with_a_token_of_its_own(
    clock: FakeClock,
) -> None:
    forgejo = FakeForgejo(clock)
    row = _grading(1)

    run = await forgejo.grading.start(row, RUN)

    given = json.loads(forgejo.runs[run.id].text)
    repo = f"acme/{ENTRANT.submission_repo(ISLANDS.task)}"
    assert (given["submission_repo"], given["submission_commit"]) == (repo, "c" * 40)
    assert forgejo.reads(given["submission_token"], repo)
    assert not forgejo.reads(given["submission_token"], f"acme/{ISLANDS.repo}")
    (minted,) = forgejo.tokens
    assert minted["name"] == f"{TOKEN_PREFIX}{row.grading}"
    assert minted["scopes"] == TOKEN_SCOPES
    made = next(r for r in forgejo.seen if r.method == "POST" and r.url.path.endswith("/tokens"))
    basic = base64.b64encode(f"{PLATFORM_ACCOUNT}:{PASSWORD}".encode()).decode()
    assert made.headers["Authorization"] == f"Basic {basic}"


async def test_another_grading_gets_another_token(clock: FakeClock) -> None:
    forgejo = FakeForgejo(clock)
    first = await forgejo.grading.start(_grading(1), RUN)
    second = await forgejo.grading.start(_grading(2), RUN)

    tokens = [json.loads(forgejo.runs[run.id].text)["submission_token"] for run in (first, second)]

    assert tokens[0] != tokens[1]
    assert len(forgejo.tokens) == 2


async def test_a_gradings_token_is_listed_by_its_grading_and_deleted_by_it(
    clock: FakeClock,
) -> None:
    forgejo = FakeForgejo(clock)
    rows = [_grading(1), _grading(2)]
    for row in rows:
        await forgejo.grading.start(row, RUN)

    assert await forgejo.grading.token_holders() == [row.grading for row in rows]

    await forgejo.grading.drop_token(rows[0].grading)
    await forgejo.grading.drop_token(rows[0].grading)

    assert await forgejo.grading.token_holders() == [rows[1].grading]
    dropped = [r for r in forgejo.seen if r.method == "DELETE"]
    assert dropped[0].url.path.endswith(f"/tokens/{TOKEN_PREFIX}{rows[0].grading}")


async def test_a_score_run_is_dispatched_at_the_tag_by_the_platform_with_its_link(
    clock: FakeClock,
) -> None:
    forgejo = FakeForgejo(clock)

    run = await forgejo.grading.start(_score("http://objects.test/runs.json"), RUN)

    held = forgejo.runs[run.id]
    assert (held.repo, held.workflow, held.ref) == (
        f"acme/{ISLANDS.repo}",
        SCORE_FILE,
        "published/3",
    )
    given = json.loads(held.text)
    assert (given["submission_repo"], given["submission_token"]) == ("", "")
    assert forgejo.tokens == []
    assert held.results == "http://objects.test/runs.json"
    dispatched = next(r for r in forgejo.seen if r.url.path.endswith("/dispatches"))
    assert dispatched.headers["Authorization"] == f"token {ADMIN}"
    assert json.loads(dispatched.content)["return_run_info"] is True
    with pytest.raises(Rejected):
        await forgejo.grading.start(_score("x" * (DISPATCH_INPUT_MAX + 1)), RUN)


async def test_a_run_is_read_as_the_platform(clock: FakeClock) -> None:
    forgejo = FakeForgejo(clock)
    run = await forgejo.grading.start(_score("http://objects.test/runs.json"), RUN)

    assert await forgejo.grading.run_state(ISLANDS.id, run.id) == RunState(
        "waiting", None, clock.now()
    )
    read = [r for r in forgejo.seen if r.method == "GET"]
    assert {r.headers["Authorization"] for r in read} == {f"token {ADMIN}"}


async def test_every_page_of_a_runs_artifacts_is_read_newest_first(clock: FakeClock) -> None:
    forgejo = FakeForgejo(clock)
    run = await forgejo.grading.start(_score("http://objects.test/runs.json"), RUN)
    made = [forgejo.upload(run.id, f"out-{index:02d}", b"zipped") for index in range(55)]

    listed = await forgejo.grading.artifacts(ISLANDS.id, run.id)

    assert [each.id for each in listed] == made[::-1]

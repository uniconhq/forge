"""The Forgejo CI adapter's calls on the wire: the checkout token minted as
the org's account and kept as the org's secret, a run dispatched at the
publication's tag by the org's account with its inputs, and the run and
its artifacts read back as the org's account, every page of them.
"""

import base64
import json
import uuid

import pytest

from forge.adapters.ci.forgejo import CHECKOUT_SCOPES, CHECKOUT_TOKEN
from forge.adapters.ids import TaskRef, publication_id
from forge.domain.errors import Rejected
from forge.domain.grading import DISPATCH_INPUT_MAX, SCORE_FILE, Dispatch, RunInput, RunState
from forge.domain.identity import AsOrgAccount, OrgAccountRef
from forge.domain.ids import OrgId
from forge.testing import FakeClock
from tests.adapters.ci.fake_forgejo import ADMIN, FakeForgejo

ISLANDS = TaskRef("acme", "spring", "islands")
ACME = AsOrgAccount("acme", forge_token="acme-token")
RUN = RunInput(["r1"], [], "small", {"exec-mean": 5}, {"exec-mean": 256})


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


async def test_an_orgs_checkout_token_is_minted_once_and_kept_as_its_secret(
    clock: FakeClock,
) -> None:
    forgejo = FakeForgejo(clock)
    account = OrgAccountRef("unicon-ci-acme", 3, "secret")

    await forgejo.grading.set_up_org(OrgId("acme"), account)
    await forgejo.grading.set_up_org(OrgId("acme"), account)

    held = forgejo.tokens["unicon-ci-acme"]
    assert [each["name"] for each in held] == [CHECKOUT_TOKEN]
    assert forgejo.checkout_keys == {"acme": held[0]["sha1"]}
    minted = [r for r in forgejo.seen if r.method == "POST" and r.url.path.endswith("/tokens")]
    assert json.loads(minted[0].content)["scopes"] == CHECKOUT_SCOPES
    basic = base64.b64encode(b"unicon-ci-acme:secret").decode()
    assert minted[0].headers["Authorization"] == f"Basic {basic}"
    secret = [r for r in forgejo.seen if r.method == "PUT"]
    assert secret[0].headers["Authorization"] == f"token {ADMIN}"


async def test_a_score_run_is_dispatched_at_the_tag_by_the_orgs_account_with_its_link(
    clock: FakeClock,
) -> None:
    forgejo = FakeForgejo(clock)

    run = await forgejo.grading.start(ACME, _score("http://objects.test/runs.json"), RUN)

    held = forgejo.runs[run.id]
    assert (held.repo, held.workflow, held.ref) == (
        f"acme/{ISLANDS.repo}",
        SCORE_FILE,
        "published/3",
    )
    assert json.loads(held.text)["submission_repo"] == ""
    assert held.results == "http://objects.test/runs.json"
    dispatched = next(r for r in forgejo.seen if r.url.path.endswith("/dispatches"))
    assert dispatched.headers["Authorization"] == "token acme-token"
    assert json.loads(dispatched.content)["return_run_info"] is True
    with pytest.raises(Rejected):
        await forgejo.grading.start(ACME, _score("x" * (DISPATCH_INPUT_MAX + 1)), RUN)


async def test_a_run_is_read_as_the_orgs_account(clock: FakeClock) -> None:
    forgejo = FakeForgejo(clock)
    run = await forgejo.grading.start(ACME, _score("http://objects.test/runs.json"), RUN)

    assert await forgejo.grading.run_state(ACME, ISLANDS.id, run.id) == RunState(
        "waiting", None, clock.now()
    )
    read = [r for r in forgejo.seen if r.method == "GET"]
    assert {r.headers["Authorization"] for r in read} == {"token acme-token"}


async def test_every_page_of_a_runs_artifacts_is_read_newest_first(clock: FakeClock) -> None:
    forgejo = FakeForgejo(clock)
    run = await forgejo.grading.start(ACME, _score("http://objects.test/runs.json"), RUN)
    made = [forgejo.upload(run.id, f"out-{index:02d}", b"zipped") for index in range(55)]

    listed = await forgejo.grading.artifacts(ACME, ISLANDS.id, run.id)

    assert [each.id for each in listed] == made[::-1]

"""A workflow's request: checked as a version would be at its paths,
refused a version for what `main.yml` can't hold, built again before its
tag, and read back from a version.
"""

import copy
from typing import Any

import pytest

from forge.domain.ci_files.main_file import MAIN_FILE
from forge.domain.sessions import Session
from forge.domain.yaml_models import InvalidDefinition
from forge.runtime.setup import Setup
from forge.services import workflows
from forge.testing import CLASSIC, CLASSIC_REQUEST
from tests.services.conftest import Acme, signed_in


async def _own(setup: Setup, acme: Acme, files: dict[str, bytes] = CLASSIC) -> Session:
    bob = await signed_in(setup, acme.fake, 8)
    await workflows.create(setup, bob, "bob", "tuned")
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    acme.fake.state.commit(repo, files, "Write steps", 8)
    return bob


async def _refused(setup: Setup, acme: Acme, request: dict[str, Any]) -> list[object]:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    await workflows.save(setup, bob, "bob", "tuned", request, draft.token)
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")
    assert "v1" not in acme.fake.state.repos[("bob", "tuned.workflow")].versions
    return [problem["path"] for problem in refused.value.errors]


async def test_a_request_is_checked_as_a_version_would_be_at_its_paths(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")

    named = copy.deepcopy(draft.request)
    named["inputs"]["Bad"] = {"type": "number"}
    wired = copy.deepcopy(draft.request)
    wired["steps"][1]["with"]["data"]["output"] = "${{ steps.solver.output }}"

    assert await workflows.check(setup, bob, draft.request) == ()
    assert [p["path"] for p in await workflows.check(setup, bob, named)] == [("inputs", "Bad")]
    assert [p["path"] for p in await workflows.check(setup, bob, wired)] == [
        ("steps", 1, "with", "data", "output")
    ]


async def test_a_version_refuses_a_step_id_that_is_not_a_job_key(setup: Setup, acme: Acme) -> None:
    request = copy.deepcopy(CLASSIC_REQUEST)
    request["steps"][1]["id"] = "2nd"
    request["outputs"] = {"score": "${{ steps.2nd.score }}"}

    assert ("steps", 1, "id") in await _refused(setup, acme, request)


async def test_a_version_refuses_a_workflow_file_passed_into_a_box(
    setup: Setup, acme: Acme
) -> None:
    inputs = CLASSIC_REQUEST["inputs"]
    given = {name: f"${{{{ inputs.{name} }}}}" for name in inputs}
    request = {
        "inputs": inputs,
        "steps": [
            {
                "id": "run",
                "use": "unicon/classic@v6",
                "with": given | {"input": "${{ workflow.diff/program.yaml }}"},
            }
        ],
        "outputs": {"score": "${{ steps.run.score }}"},
    }

    assert await _refused(setup, acme, request) == [("steps", 0, "with", "input")]


async def test_a_version_builds_main_yml_again_before_its_tag(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    written = repo.files[MAIN_FILE]

    await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    tagged = acme.fake.state.version_files(repo, "v1")[MAIN_FILE]
    assert tagged != written
    assert repo.history[-1].message == workflows.EDIT_MESSAGE
    assert repo.versions["v1"] == repo.history[-1].version
    assert b"repository: bob/tuned.workflow" in tagged


async def test_a_version_reads_as_its_request(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    read = await workflows.read_version(setup, bob, "bob/tuned@v1")

    assert read.request["inputs"]["code"] == {"type": "folder", "title": "Solution"}
    assert read.request["outputs"]["score"] == "${{ steps.compare.score }}"
    [language] = [each for each in read.inputs if each.id == "language"]
    assert language.options is not None
    assert [(option.id, option.name) for option in language.options][:3] == [
        ("c", "C"),
        ("cpp", "C++"),
        ("java", "Java"),
    ]


async def test_a_version_names_the_languages_an_input_gives_a_box(setup: Setup, acme: Acme) -> None:
    inputs = {**CLASSIC_REQUEST["inputs"], "colour": {"type": "enum", "options": ["cpp", "red"]}}
    given = {name: f"${{{{ inputs.{name} }}}}" for name in CLASSIC_REQUEST["inputs"]}
    request = {
        "inputs": inputs,
        "steps": [{"id": "run", "use": "unicon/classic@v6", "with": given}],
        "outputs": {"score": "${{ steps.run.score }}"},
    }
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    await workflows.save(setup, bob, "bob", "tuned", request, draft.token)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    read = await workflows.read_version(setup, bob, "bob/tuned@v1")

    named = {each.id: each.options for each in read.inputs if each.options is not None}
    assert [option.name for option in named["language"]][:2] == ["C", "C++"]
    assert [option.name for option in named["colour"]] == ["cpp", "red"]


async def test_a_key_the_request_does_not_know_is_refused_at_save(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    request = {**draft.request, "colour": "red"}

    with pytest.raises(InvalidDefinition) as refused:
        await workflows.save(setup, bob, "bob", "tuned", request, draft.token)

    assert [problem["path"] for problem in refused.value.errors] == [("colour",)]

"""Editing a workflow after it is made: its draft read with the token a
save carries, a save as the person with the conflict check, a version made
only of a draft that checks and never changed after, a definition checked
on its own, who reads it and who versions it, a read at a version as a
named user, a copy at a version, the workflows a person may
read, the newest version a task's notice names, and a version checked
against the files of its own commit.
"""

import copy
from pathlib import Path
from typing import Any

import pytest

from forge.domain.ci_files.main_file import MAIN_FILE, REFERENCE_IN_LIST
from forge.domain.errors import Conflict, Forbidden, InvalidName, NotFound
from forge.domain.identity import PLATFORM, AsUser
from forge.domain.ids import WorkflowId
from forge.domain.program_manifest import MAX_MANIFEST, TOO_LARGE
from forge.domain.roles import Role, Scope
from forge.domain.run_plan import RETIRED
from forge.domain.sessions import Session
from forge.domain.workflow_definition import VALUES_FILE, parse_workflow_ref
from forge.domain.yaml_models import InvalidDefinition, path_text
from forge.runtime.setup import Setup
from forge.services import primitives, workflows
from forge.testing import CLASSIC, PRIMITIVES, RUN_WORKFLOWS, request_of, workflow_files
from tests.conftest import sibling
from tests.services.conftest import Acme, signed_in

REQUEST = request_of(CLASSIC)
"""The built-in workflow's request, as its `main.yml` reads back."""


def _changed(change: Any) -> dict[str, Any]:
    """A copy of `REQUEST` that `change` has changed."""
    request = copy.deepcopy(REQUEST)
    change(request)
    return request


BROKEN_REFERENCE = _changed(
    lambda r: r["steps"][1]["with"]["files"].update(output="${{ steps.solver.output }}")
)


def _change(acme: Acme, words: str) -> None:
    """A change to bob/tuned, so a new version has a state of its own."""
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    acme.fake.state.commit(repo, {"notes.md": words.encode()}, "Write notes", 8)


async def _own(setup: Setup, acme: Acme) -> Session:
    """bob, signed in, with his own workflow bob/tuned."""
    bob = await signed_in(setup, acme.fake, 8)
    await workflows.create(setup, bob, "bob", "tuned")
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    acme.fake.state.commit(repo, CLASSIC, "Write workflow steps", 8)
    return bob


async def test_draft_checks_saved_and_staged_paths_without_reading_their_contents(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    unchanged = await workflows.check(setup, bob, REQUEST)
    assert not unchanged
    missing = await workflows.check(setup, bob, REQUEST, paths=[])
    assert any("diff/" in problem["message"] for problem in missing)
    staged = await workflows.check(setup, bob, REQUEST, paths=list(CLASSIC))
    assert not staged
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    acme.fake.state.commit(
        repo,
        {path: None for path in CLASSIC if path not in (MAIN_FILE, VALUES_FILE)},
        "Remove files",
        8,
    )
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")
    assert all(problem in refused.value.errors for problem in missing)


async def test_the_owner_reads_the_draft_saves_it_and_versions_it(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)

    page = await workflows.view(setup, bob, "bob", "tuned")
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    assert page.editable is True
    assert page.versions == ()
    edited = copy.deepcopy(draft.request)
    edited["steps"][1]["with"]["time_limit"] = 4
    saved = await workflows.save(setup, bob, "bob", "tuned", edited, draft.token)

    assert saved.request == edited
    assert saved.token != draft.token
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    assert request_of(repo.files) == edited
    assert repo.history[-1].author_id == 8
    assert await workflows.create_version(setup, bob, "bob", "tuned", "v1") == "v1"
    later = copy.deepcopy(edited)
    later["steps"][1]["with"]["time_limit"] = 5
    await workflows.save(setup, bob, "bob", "tuned", later, saved.token)

    assert (await workflows.read_version(setup, bob, "bob/tuned@v1")).request == edited
    assert (await workflows.view(setup, bob, "bob", "tuned")).versions == ("v1",)


async def test_a_save_with_a_stale_token_is_a_conflict(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    changed = draft.request | {"description": "Tuned"}
    await workflows.save(setup, bob, "bob", "tuned", changed, draft.token)

    with pytest.raises(Conflict, match="has changed since you opened it"):
        await workflows.save(setup, bob, "bob", "tuned", draft.request, draft.token)
    with pytest.raises(Conflict):
        await workflows.save(setup, bob, "bob", "tuned", draft.request, None)


async def test_a_draft_with_problems_saves_and_its_version_is_refused_at_each_path(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")

    await workflows.save(setup, bob, "bob", "tuned", BROKEN_REFERENCE, draft.token)
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert refused.value.errors == [
        {
            "path": ("steps", 1, "with", "files", "output"),
            "message": "There is no step called solver before this one.",
        }
    ]
    assert acme.fake.state.repos[("bob", "tuned.workflow")].versions == {}


async def test_a_version_of_a_half_done_draft_is_refused(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    half = {"steps": [{"id": "solution"}]}
    await workflows.save(setup, bob, "bob", "tuned", half, draft.token)

    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert {path_text(error["path"]) for error in refused.value.errors} == {"steps[0].use"}


@pytest.mark.parametrize(
    "version",
    ["", "v 1", "-v1", "published/1", "v" * 41, "v0", "v01", "V2", "2", "v2.1", "beta"],
)
async def test_a_version_name_that_breaks_the_rules_is_refused(
    setup: Setup, acme: Acme, version: str
) -> None:
    bob = await _own(setup, acme)

    with pytest.raises(InvalidName) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", version)

    assert str(refused.value) == (
        f"{version!r} cannot be used as a version. Name a version v and a whole number from "
        "1, with no leading zero, such as v1, v2 or v10."
    )
    assert acme.fake.state.repos[("bob", "tuned.workflow")].versions == {}


@pytest.mark.parametrize("version", ["v1", "v9", "v10", "v123"])
async def test_a_version_is_v_and_a_whole_number(setup: Setup, acme: Acme, version: str) -> None:
    bob = await _own(setup, acme)

    assert await workflows.create_version(setup, bob, "bob", "tuned", version) == version


async def test_a_version_name_taken_is_a_conflict(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    with pytest.raises(Conflict, match="already has a version v1"):
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")
    with pytest.raises(Conflict, match="v1 is this same state"):
        await workflows.create_version(setup, bob, "bob", "tuned", "v2")


async def test_someone_else_may_not_save_or_version_a_workflow(setup: Setup, acme: Acme) -> None:
    await _own(setup, acme)
    ada = await signed_in(setup, acme.fake, 7)

    with pytest.raises(Forbidden):
        await workflows.save(setup, ada, "bob", "tuned", {"steps": []}, None)
    with pytest.raises(Forbidden):
        await workflows.create_version(setup, ada, "bob", "tuned", "v1")
    assert (await workflows.view(setup, ada, "bob", "tuned")).editable is False


# Checking a definition on its own


async def test_a_valid_definition_checks_with_no_problem(setup: Setup, acme: Acme) -> None:
    bob = await signed_in(setup, acme.fake, 8)

    assert await workflows.check(setup, bob, REQUEST) == ()


async def test_a_bad_step_reference_is_named_at_its_path(setup: Setup, acme: Acme) -> None:
    bob = await signed_in(setup, acme.fake, 8)

    found = await workflows.check(setup, bob, BROKEN_REFERENCE)

    assert found == (
        {
            "path": ("steps", 1, "with", "files", "output"),
            "message": "There is no step called solver before this one.",
        },
    )
    assert acme.fake.calls_to("write_workflow_files") == []


async def test_a_check_names_what_a_draft_save_refuses(setup: Setup, acme: Acme) -> None:
    bob = await signed_in(setup, acme.fake, 8)
    listed = _changed(lambda r: r["steps"][0]["with"].update(args=["${{ inputs.code }}"]))

    found = await workflows.check(setup, bob, listed)

    assert {"path": ("steps", 0, "with", "args", 0), "message": REFERENCE_IN_LIST} in found


async def test_a_unit_on_an_input_that_is_no_number_is_refused_by_a_check_and_a_version(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    stray = _changed(lambda r: r["inputs"]["language"].update(unit="words"))
    refusal = {
        "path": ("inputs", "language", "unit"),
        "message": "Only a number takes a unit, and language is one of a list. Remove the "
        "unit, or make language a number.",
    }

    found = await workflows.check(setup, bob, stray)
    await workflows.save(setup, bob, "bob", "tuned", stray, draft.token)
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert found == (refusal,)
    assert refused.value.errors == [refusal]


async def test_a_unit_on_a_reported_text_is_refused_by_a_check_and_a_version(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    stray = _changed(lambda r: r["outputs"]["log"].update(unit="lines"))
    refusal = {
        "path": ("outputs", "log", "unit"),
        "message": "Only a number takes a unit, and log is text. Remove the unit.",
    }

    found = await workflows.check(setup, bob, stray)
    await workflows.save(setup, bob, "bob", "tuned", stray, draft.token)
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert found == (refusal,)
    assert refused.value.errors == [refusal]


async def test_a_definition_that_does_not_parse_is_answered_with_its_paths(
    setup: Setup, acme: Acme
) -> None:
    bob = await signed_in(setup, acme.fake, 8)

    found = await workflows.check(setup, bob, {"test": {"input": "file"}, "steps": [], "name": "x"})

    assert {path_text(problem["path"]) for problem in found} == {"test", "steps", "name"}


# Who reads a workflow


async def test_anyone_signed_in_reads_a_version_and_only_its_owner_versions_it(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    acme.fake.add_user(31, "cat")
    cat = await signed_in(setup, acme.fake, 31)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert (await workflows.read_version(setup, cat, "bob/tuned@v1")).request
    page = await workflows.view(setup, cat, "bob", "tuned")
    assert page.editable is False
    with pytest.raises(Forbidden):
        await workflows.create_version(setup, cat, "bob", "tuned", "v2")


async def test_a_new_workflow_is_locked_for_the_platform_and_written_in_its_makers_name(
    setup: Setup, acme: Acme
) -> None:
    bob = await signed_in(setup, acme.fake, 8)

    await workflows.create(setup, bob, "bob", "fresh")

    repo = acme.fake.state.repos[("bob", "fresh.workflow")]
    assert (repo.private, repo.platform_only, repo.rewrites_refused) == (False, True, True)
    assert (repo.every_branch_platform_only, repo.reserved, repo.actions) == (True, {""}, False)
    assert repo.history[-1].author_id == 8


async def test_an_orgs_manager_edits_its_workflow_and_its_observer_only_reads_it(
    setup: Setup, acme: Acme
) -> None:
    ada = await signed_in(setup, acme.fake, 7)
    await workflows.create(setup, ada, "acme", "tuned")
    await acme.fake.orgs.grant_role(8, Scope("acme"), Role.OBSERVER)
    bob = await signed_in(setup, acme.fake, 8)

    managed = await workflows.view(setup, ada, "acme", "tuned")
    observed = await workflows.view(setup, bob, "acme", "tuned")
    draft = await workflows.read_draft(setup, ada, "acme", "tuned")

    assert managed.editable is True
    assert observed.editable is False
    with pytest.raises(Forbidden, match="manager role at acme"):
        await workflows.read_draft(setup, bob, "acme", "tuned")
    with pytest.raises(Forbidden, match="manager role at acme"):
        await workflows.save(setup, bob, "acme", "tuned", {"steps": []}, draft.token)


# Copying


async def test_a_copy_is_the_sources_files_at_a_version_public_marked_and_locked(
    setup: Setup, acme: Acme
) -> None:
    bob = await signed_in(setup, acme.fake, 8)

    made = await workflows.copy(setup, bob, "unicon/classic@v6", "bob", "mine")

    assert made.id == WorkflowId("bob/mine")
    repo = acme.fake.state.repos[("bob", "mine.workflow")]
    assert (repo.private, repo.platform_only, repo.reserved) == (False, True, {""})
    assert repo.marked == "workflow"
    assert {path: repo.files[path] for path in CLASSIC if path not in (MAIN_FILE, VALUES_FILE)} == {
        path: content for path, content in CLASSIC.items() if path not in (MAIN_FILE, VALUES_FILE)
    }
    assert request_of(repo.files) == REQUEST
    assert b"repository: bob/mine.workflow" in repo.files[MAIN_FILE]
    assert repo.history[-1].author_id == 8
    draft = await workflows.read_draft(setup, bob, "bob", "mine")
    await workflows.save(setup, bob, "bob", "mine", {"steps": []}, draft.token)
    source = acme.fake.state.repos[("unicon", "classic.workflow")]
    assert source.files == CLASSIC


async def test_a_copy_takes_the_version_named_not_the_draft(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")
    first = (await workflows.read_version(setup, bob, "bob/tuned@v1")).request
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    await workflows.save(setup, bob, "bob", "tuned", first | {"description": "later"}, draft.token)

    await workflows.copy(setup, bob, "bob/tuned@v1", "bob", "again")

    again = acme.fake.state.repos[("bob", "again.workflow")].files
    assert request_of(again) == first


async def test_a_copy_of_a_version_that_is_not_there_is_not_found(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")
    ada = await signed_in(setup, acme.fake, 7)

    with pytest.raises(NotFound, match="There is no workflow bob/tuned@v9 that you can read"):
        await workflows.copy(setup, ada, "bob/tuned@v9", "ada", "taken")
    assert ("ada", "taken.workflow") not in acme.fake.state.repos


# Listing and the newest version


async def test_a_person_lists_what_they_may_read_and_what_they_may_edit(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    ada = await signed_in(setup, acme.fake, 7)
    await workflows.create(setup, ada, "ada", "hers")
    await workflows.create(setup, ada, "acme", "orgs")

    listed = await workflows.listing(setup, bob)

    assert [(item.owner, item.name, item.editable) for item in listed] == [
        ("bob", "tuned", True),
    ]
    by_ada = await workflows.listing(setup, ada)
    assert [(item.owner, item.name, item.editable) for item in by_ada] == [
        ("acme", "orgs", True),
        ("ada", "hers", True),
    ]


async def test_the_newest_version_is_named_once_it_comes_after_the_one_pinned(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")
    as_bob = AsUser(8, acme.fake.mint(8))
    pinned = parse_workflow_ref("bob/tuned@v1")

    async with setup.unit_of_work() as ctx:
        assert await workflows.newer_version(ctx, as_bob, pinned) is None
    _change(acme, "2")
    await workflows.create_version(setup, bob, "bob", "tuned", "v2")
    _change(acme, "10")
    await workflows.create_version(setup, bob, "bob", "tuned", "v10")
    async with setup.unit_of_work() as ctx:
        assert await workflows.newer_version(ctx, as_bob, pinned) == "v10"
        assert (
            await workflows.newer_version(ctx, as_bob, parse_workflow_ref("bob/tuned@v10")) is None
        )
        anyone = AsUser(7, acme.fake.mint(7))
        assert await workflows.newer_version(ctx, anyone, pinned) == "v10"


async def test_the_larger_number_is_newer(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    for version in ("v9", "v10"):
        _change(acme, version)
        await workflows.create_version(setup, bob, "bob", "tuned", version)
    as_bob = AsUser(8, acme.fake.mint(8))

    async with setup.unit_of_work() as ctx:
        nine = parse_workflow_ref("bob/tuned@v9")
        assert await workflows.newer_version(ctx, as_bob, nine) == "v10"


async def test_a_tag_under_another_name_is_read_but_never_offered_as_newer(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    await workflows.create_version(setup, bob, "bob", "tuned", "v1")
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    acme.fake.state.create_version(PLATFORM, repo, "beta")
    as_bob = AsUser(8, acme.fake.mint(8))

    read = await workflows.read_version(setup, bob, "bob/tuned@beta")
    (listed,) = [item for item in await workflows.listing(setup, bob) if item.name == "tuned"]
    async with setup.unit_of_work() as ctx:
        on_v1 = await workflows.newer_version(ctx, as_bob, parse_workflow_ref("bob/tuned@v1"))
        on_beta = await workflows.newer_version(ctx, as_bob, parse_workflow_ref("bob/tuned@beta"))

    assert read.request == request_of(repo.files)
    assert listed.versions == ("beta", "v1")
    assert on_v1 is None
    assert on_beta is None


async def test_a_version_is_of_the_save_the_person_made_or_not_made(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    draft = await workflows.read_draft(setup, bob, "bob", "tuned")
    mine = await workflows.save(
        setup, bob, "bob", "tuned", draft.request | {"description": "a"}, draft.token
    )
    await workflows.save(
        setup, bob, "bob", "tuned", draft.request | {"description": "b"}, mine.token
    )

    with pytest.raises(Conflict, match="has been saved again since your save"):
        await workflows.create_version(setup, bob, "bob", "tuned", "v1", mine.token)
    assert acme.fake.state.repos[("bob", "tuned.workflow")].versions == {}


async def test_the_list_leaves_other_peoples_public_workflows_to_the_marketplace(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    ada = await signed_in(setup, acme.fake, 7)
    await workflows.create(setup, ada, "ada", "open")

    listed = await workflows.listing(setup, bob)

    assert [(item.owner, item.name) for item in listed] == [("bob", "tuned")]
    assert await workflows.read_version(setup, bob, "unicon/classic@v6")


async def test_a_primitive_version_with_no_declaration_is_listed_with_why(
    setup: Setup, acme: Acme
) -> None:
    bob = await signed_in(setup, acme.fake, 8)
    repo = acme.fake.state.repos[("unicon", "exec.primitive")]
    acme.fake.state.commit(repo, {"primitive.yaml": None}, "empty", None)
    acme.fake.state.create_version(PLATFORM, repo, "v5")

    listed = await primitives.listing(setup, bob)

    empty = next(found for found in listed if found.ref == "unicon/exec@v5")
    assert (empty.declaration, empty.problem) == (
        None,
        "Unicon cannot read the settings of unicon/exec@v5.",
    )
    assert any(found.ref == "unicon/exec@v4" and found.declaration for found in listed)


async def test_a_retired_primitive_version_is_listed_with_why_and_refused_by_a_check(
    setup: Setup, acme: Acme
) -> None:
    """A forge that was never reset still holds compile and exec@v1: the
    palette lists each with no declaration and the words a step naming it
    is refused with, which a check of a workflow using either gives."""
    bob = await signed_in(setup, acme.fake, 8)
    exec_v2 = PRIMITIVES["unicon/exec@v4"]
    acme.fake.primitives.add("compile", {"v3": exec_v2})
    acme.fake.primitives.add("exec", {"v1": exec_v2})

    listed = await primitives.listing(setup, bob)

    for ref in ("unicon/compile@v3", "unicon/exec@v1"):
        found = next(each for each in listed if each.ref == ref)
        assert (found.declaration, found.problem) == (None, RETIRED)
    assert RETIRED == (
        "unicon/compile and unicon/exec@v1, unicon/exec@v2 and unicon/exec@v3 are retired; "
        "use unicon/exec@v4."
    )
    for use in ("unicon/compile@v3", "unicon/exec@v1", "unicon/exec@v3"):
        retired = _changed(lambda r, use=use: r["steps"][0].update(use=use))
        assert await workflows.check(setup, bob, retired) == (
            {"path": ("steps", 0, "use"), "message": RETIRED},
        )


async def test_a_capitalised_username_lists_and_opens_its_workflows_in_lower_case(
    setup: Setup, acme: Acme
) -> None:
    acme.fake.add_user(33, "Bob2")
    bob = await signed_in(setup, acme.fake, 33)
    await workflows.create(setup, bob, "Bob2", "tuned")
    acme.fake.state.commit(
        acme.fake.state.repos[("Bob2", "tuned.workflow")], CLASSIC, "Write workflow steps", 33
    )
    await workflows.create_version(setup, bob, "bob2", "tuned", "v1")

    (mine,) = [item for item in await workflows.listing(setup, bob) if item.editable]

    assert (mine.owner, mine.name) == ("bob2", "tuned")
    assert (await workflows.view(setup, bob, mine.owner, mine.name)).editable
    made = await workflows.copy(setup, bob, f"{mine.owner}/tuned@v1", "bob2", "both")
    assert made.owner == "bob2"


async def test_a_repository_without_the_workflow_mark_is_no_workflow(
    setup: Setup, acme: Acme
) -> None:
    bob = await signed_in(setup, acme.fake, 8)
    acme.fake.state.create_repo(PLATFORM, "bob", "loose.workflow", {MAIN_FILE: CLASSIC[MAIN_FILE]})

    with pytest.raises(NotFound):
        await workflows.view(setup, bob, "bob", "loose")
    assert "loose" not in [item.name for item in await workflows.listing(setup, bob)]
    with pytest.raises(NotFound):
        await workflows.save(setup, bob, "bob", "loose", REQUEST, None)
    with pytest.raises(NotFound):
        await workflows.copy(setup, bob, "bob/loose@v1", "bob", "copied")


async def test_a_create_of_a_name_left_unmarked_finishes_it(setup: Setup, acme: Acme) -> None:
    bob = await signed_in(setup, acme.fake, 8)
    acme.fake.state.create_repo(PLATFORM, "bob", "loose.workflow", {MAIN_FILE: CLASSIC[MAIN_FILE]})

    with pytest.raises(Conflict):
        await workflows.create(setup, bob, "bob", "loose")

    assert (await workflows.view(setup, bob, "bob", "loose")).editable
    assert acme.fake.state.repo("bob", "loose.workflow").rewrites_refused


def _held(folder: Path) -> dict[str, bytes]:
    """A workflow's files in deploy's dev seed, its request built
    into `main.yml`."""
    held = {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    return workflow_files(held.pop("request.yaml"), **held)


@pytest.mark.parametrize("ref", list(RUN_WORKFLOWS))
async def test_a_built_in_run_workflow_versions_with_its_own_files(
    setup: Setup, acme: Acme, ref: str
) -> None:
    bob = await _own(setup, acme)
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    held = _held(sibling("deploy", RUN_WORKFLOWS[ref]))
    checked = acme.fake.state.commit(repo, held, "copy", 8)

    assert await workflows.create_version(setup, bob, "bob", "tuned", "v1") == "v1"
    reads = [*acme.fake.calls_to("workflow_files"), *acme.fake.calls_to("read_workflow_at")]
    assert reads
    for read in reads:
        assert isinstance(read.identity, AsUser) and read.identity.user_id == 8
    assert {read.arguments["at"] for read in reads} == {checked, repo.versions["v1"]}
    # Only main.yml, built again, differs between the commit checked and the tag.
    tagged = acme.fake.state.version_files(repo, "v1")
    assert {path for path in held if tagged[path] != held[path]} == {MAIN_FILE}


async def test_a_manifest_over_the_largest_size_is_refused_unread(setup: Setup, acme: Acme) -> None:
    bob = await _own(setup, acme)
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    held = _held(sibling("deploy", RUN_WORKFLOWS["unicon/classic@v6"]))
    held["diff/program.yaml"] = b"#" * (MAX_MANIFEST + 1)
    acme.fake.state.commit(repo, held, "copy", 8)

    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert refused.value.errors == [
        {"path": ("steps", 1, "with", "manifest"), "message": f"diff/program.yaml: {TOO_LARGE}"}
    ]
    read = [call.arguments["path"] for call in acme.fake.calls_to("read_workflow_at")]
    assert read == [VALUES_FILE]


async def test_a_run_workflows_path_its_commit_lacks_is_refused_by_a_version_alone(
    setup: Setup, acme: Acme
) -> None:
    bob = await _own(setup, acme)
    held = _held(sibling("deploy", RUN_WORKFLOWS["unicon/classic@v6"]))
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    acme.fake.state.commit(
        repo,
        {MAIN_FILE: held[MAIN_FILE], "diff/diff.py": None, "diff/program.yaml": None},
        "copy",
        8,
    )

    assert await workflows.check(setup, bob, request_of(held)) == ()
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert refused.value.errors == [
        {"path": ("steps", 1, "with", "source"), "message": "The workflow has no folder diff/."},
        {
            "path": ("steps", 1, "with", "manifest"),
            "message": "The workflow has no file diff/program.yaml.",
        },
    ]


async def test_a_manifest_listed_but_not_read_as_a_file_is_refused_at_its_port(
    setup: Setup, acme: Acme, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a symbolic link the host listed anyway would be."""
    bob = await _own(setup, acme)
    repo = acme.fake.state.repos[("bob", "tuned.workflow")]
    held = _held(sibling("deploy", RUN_WORKFLOWS["unicon/classic@v6"]))
    acme.fake.state.commit(repo, held, "copy", 8)

    read = acme.fake.workflows.read_workflow_at

    async def unreadable(as_: Any, workflow: Any, at: Any, path: str) -> Any:
        if path == "diff/program.yaml":
            raise NotFound("diff/program.yaml is not a file")
        return await read(as_, workflow, at, path)

    monkeypatch.setattr(acme.fake.workflows, "read_workflow_at", unreadable)
    with pytest.raises(InvalidDefinition) as refused:
        await workflows.create_version(setup, bob, "bob", "tuned", "v1")

    assert refused.value.errors == [
        {
            "path": ("steps", 1, "with", "manifest"),
            "message": "The workflow has no file diff/program.yaml.",
        }
    ]

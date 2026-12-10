import uuid
from collections.abc import Mapping

from forge.domain.ci_files.task_file import TaskFacts, forge_writes
from forge.domain.content import Edit
from forge.domain.definitions import (
    PUBLIC_FOLDER,
    STATEMENT_FILE,
    TASK_FILE,
    TaskDefinition,
    request_shape_problems,
)
from forge.domain.environment import EnvironmentLock
from forge.domain.errors import Conflict, Rejected
from forge.domain.identity import PLATFORM
from forge.domain.ids import TaskId, VersionId
from forge.domain.publication_record import Check, Publication, write_note
from forge.domain.regrades import RegradeCause
from forge.domain.roles import Role, contest_id_of, holds, task_scope
from forge.domain.run_plan import (
    Snapshot,
    pin_moved,
    run_plan_changes,
    scores_only,
    steps_run_again,
)
from forge.domain.run_plan.environment_plan import asked_of
from forge.domain.run_task import self_reported_question
from forge.domain.save_effect import ReadChanges
from forge.domain.workflow_definition import typed_code
from forge.domain.yaml_models import InvalidDefinition, Problem, unknown_keys
from forge.log import get_logger
from forge.runtime.actions import action
from forge.runtime.context import Context
from forge.services import entrant_view, entries, gradings, pipelines, places, task_files, timelines
from forge.services.access import Organiser, require
from forge.services.planning import Checked
from forge.services.task_save import preparing, sources
from forge.services.task_save.checking import _ask, _checked_first, check
from forge.services.task_save.effect import (
    _differing,
    _programs_again,
    _report,
    _save_effect,
    _scored_again,
)
from forge.services.task_save.environments import anticipated, at
from forge.services.task_save.guards import (
    _refuse_admin_only,
    _refuse_reserved,
    _refuse_untokened_removals,
)
from forge.services.task_save.listing import _resolve
from forge.services.task_save.records import (
    LANDED_UNDER,
    PIN_ANSWER,
    REQUEST_MOVED,
    SAVE_MESSAGE,
    Draft,
    Preparing,
    Published,
    RequestEdit,
)
from forge.services.task_save.sources import _published_snapshot, _saved_snapshot
from forge.services.task_save.stored_facts import _hiding_digest, _marks_digest
from forge.services.task_save.writing import _built, _draft, _landed_under, _write

log = get_logger(__name__)

CHANGED_WHILE_PREPARING = "The task changed while its packages were prepared. Save again."


@action
async def save(
    ctx: Context,
    organiser: Organiser,
    task: TaskId,
    changes: Mapping[str, Edit],
    *,
    request: RequestEdit | None = None,
    confirm: bool = False,
    asked: str | None = None,
    keep_as_draft: bool = False,
    message: str | None = None,
) -> Published | Draft | Preparing:
    """Save the task's files, each path with its new content, or none to
    remove it, and the token it was read with, with the task `request` when
    it changes, and publish the result when it is valid; forge's files,
    built from the request, are written in the same change, a draft's too.
    Needs the manager role at the task. `keep_as_draft` writes
    the files and publishes nothing, on any save; otherwise `confirm`
    publishes anything new while its contest runs (#449). `asked` is the
    question's own `asked`: a confirmation of a question asked about another
    head or another latest publication than now is asked again, so nobody
    publishes a change the question did not describe. A token that has
    moved is `Conflict`, with nothing written.
    """
    scope = task_scope(task)
    require(organiser, scope, Role.MANAGER)
    _refuse_reserved(changes)
    _refuse_untokened_removals(changes)
    await preparing.replace(ctx, task)
    as_ = organiser.identity
    if request is not None:
        unknown = unknown_keys(request.request, TaskDefinition)
        if unknown:
            raise InvalidDefinition(TASK_FILE, unknown)
        typed = typed_code(request.request, references=False)
        if typed:
            raise InvalidDefinition(TASK_FILE, typed)
        shaped = request_shape_problems(request.request)
        if shaped:
            raise InvalidDefinition(TASK_FILE, shaped)
    written = await _resolve(ctx, organiser, task, changes)
    head = await ctx.forge.content.list_files(as_, task)
    at_head = await task_files.read_at(ctx, task, head.version)
    held = at_head.request
    if request is not None and request.token != task_files.request_token(head):
        raise Conflict(REQUEST_MOVED)
    settings = dict(request.request) if request is not None else held
    if not holds(organiser.grants, scope, Role.ADMIN):
        await _refuse_admin_only(ctx, organiser, task, head, written, held, settings)
    said = message or SAVE_MESSAGE

    await timelines.hold_rules(ctx, contest_id_of(scope))
    await timelines.hold_task(ctx, task)
    checked = await check(ctx, as_, task, head, written, settings)
    # A draft keeps the lock its head was prepared with.
    facts = checked.facts or TaskFacts(lock=at_head.lock)
    written = {**written, **await _built(ctx, task, head, settings, facts)}
    if checked.errors:
        version = await _write(ctx, organiser, task, head, written, said)
        return _draft(organiser, task, version, checked.errors, ())
    assert checked.definition is not None and checked.facts is not None
    assert checked.run_plan is not None and checked.run_task is not None
    environment = asked_of(
        checked.run_plan, checked.definition.environment, checked.run_task.entrant
    )
    needs_preparation = (
        any(each.requirements() for each in environment.values()) and checked.facts.lock is None
    )

    # A publication still checked, or refused, is not the task's,
    # so a save says what it changes against the one entrants are graded on.
    await pipelines.take_over(ctx, task)
    made = await ctx.forge.workspaces.list_publications(task)
    live = await entrant_view.live(ctx, task, made)
    latest = live[-1] if live else None
    newest = made[-1] if made else None
    previous = await at(ctx, task, latest.version) if latest is not None else None
    changed: tuple[str, ...] = ()
    rerun: tuple[str, ...] = ()
    scores = False
    pinned = False
    read = ReadChanges()
    anew = True
    if latest is not None:
        before, published_files = await _published_snapshot(ctx, as_, task, latest)
        differ = await _differing(ctx, as_, task, head, written, published_files)
        # What the plan changes is said from the two plans.
        after = await _saved_snapshot(ctx, as_, task, head, written, checked, published_files)
        if needs_preparation:
            assert environment is not None and checked.run_task is not None
            after = anticipated(after, environment, checked.run_task.entrant, previous)
        changed = run_plan_changes(before, after)
        pinned = pin_moved(before, after)
        scores = await _scores_only(ctx, task, latest, before, after, changed)
        rerun = steps_run_again(before, after)
        read = ReadChanges(
            statement=STATEMENT_FILE in differ,
            public=any(path.startswith(PUBLIC_FOLDER) for path in differ),
        )
        anew = bool(differ)
    if keep_as_draft:
        version = await _write(ctx, organiser, task, head, written, said)
        return _draft(organiser, task, version, (), changed)
    basis = f"{head.version}:{latest.id if latest is not None else ''}"
    # What the organiser confirmed is the latest publication's, taken over
    # or not.
    question = (
        self_reported_question(
            checked.run_task,
            await sources._runs_file_of(ctx, task, newest) if newest is not None else None,
        )
        if checked.run_task is not None
        else None
    )
    # A self-reported column, or a pin moved, is confirmed only by an
    # answer to the question that named it: a bare confirm, or one to
    # another question, is no answer (stage 5 section 6 item 68).
    expected = basis if question is None else f"{basis}:{_marks_digest(checked.run_task)}"
    if pinned:
        expected = f"{expected}:{PIN_ANSWER}"
    if checked.hiding:
        expected = f"{expected}:{_hiding_digest(checked.hiding)}"
    exact = question is not None or pinned or bool(checked.hiding)
    confirmed = confirm and (asked == expected if exact else asked in (None, basis))
    if not confirmed:
        await _ask(
            ctx,
            task,
            checked,
            latest,
            question,
            changed,
            rerun,
            scores,
            read,
            expected,
            anew=anew,
            pinned=pinned,
        )

    if needs_preparation:
        assert environment is not None
        version = await _write(ctx, organiser, task, head, written, said)
        if await _landed_under(ctx, as_, task, head, version, written):
            return _draft(organiser, task, version, (Problem(path=(), message=LANDED_UNDER),), ())

        async def publish(later: Context, lock: EnvironmentLock, locked: VersionId) -> Published:
            await timelines.hold_rules(later, contest_id_of(scope))
            await timelines.hold_task(later, task)
            listing = await later.forge.content.list_files(PLATFORM, task)
            if listing.version != locked:
                raise Conflict(CHANGED_WHILE_PREPARING)
            # What the save said it changes is against the publication live
            # then; one checked first may have gone live since.
            await pipelines.take_over(later, task)
            now_live = await entrant_view.live(later, task)
            if (now_live[-1].id if now_live else None) != (latest.id if latest else None):
                raise Conflict(CHANGED_WHILE_PREPARING)
            final = await check(later, PLATFORM, task, listing, {}, settings, lock=lock)
            if final.errors:
                raise Rejected(
                    "The prepared task could not be published: "
                    + "; ".join(error["message"] for error in final.errors)
                )
            if _hiding_digest(final.hiding) != _hiding_digest(checked.hiding):
                raise Rejected(
                    "What entrants were shown changed while packages were prepared. "
                    "Save again to confirm the updated warnings."
                )
            final_changed: tuple[str, ...] = ()
            final_rerun: tuple[str, ...] = ()
            final_scores = False
            if latest is not None:
                actual = await _saved_snapshot(
                    later, PLATFORM, task, listing, {}, final, published_files
                )
                final_changed = run_plan_changes(before, actual)
                final_scores = await _scores_only(
                    later, task, latest, before, actual, final_changed
                )
                final_rerun = steps_run_again(before, actual)
            assert final.facts is not None
            built = await _built(later, task, listing, settings, final.facts)
            published_at = await _write(later, organiser, task, listing, built, "Prepare task plan")
            if await _landed_under(later, PLATFORM, task, listing, published_at, set(built)):
                raise Rejected(CHANGED_WHILE_PREPARING)
            return await _publish(
                later,
                organiser,
                task,
                final,
                published_at,
                latest,
                newest,
                final_changed,
                final_rerun,
                final_scores,
                read,
            )

        return await preparing.start(
            ctx, organiser, task, version, environment, publish, previous=previous
        )

    version = await _write(ctx, organiser, task, head, written, said)
    if version != head.version and await _landed_under(ctx, as_, task, head, version, written):
        return _draft(organiser, task, version, (Problem(path=(), message=LANDED_UNDER),), ())
    return await _publish(
        ctx, organiser, task, checked, version, latest, newest, changed, rerun, scores, read
    )


@action
async def restore(
    ctx: Context,
    organiser: Organiser,
    task: TaskId,
    version: VersionId,
    *,
    confirm: bool = False,
    asked: str | None = None,
    keep_as_draft: bool = False,
) -> Published | Draft | Preparing:
    """Save the task as it was at `version` as a new save, with a save's
    checks, question and choice of a draft: its request, and each of its files written back,
    an upload by its pointer, and each file added since removed. Needs the
    manager role at the task.
    """
    require(organiser, task_scope(task), Role.MANAGER)
    as_ = organiser.identity
    head = await ctx.forge.content.list_files(as_, task)
    old = await ctx.forge.content.list_files(as_, task, at=version)
    changes: dict[str, Edit] = {}
    for path in sorted(old.tokens.keys() | head.tokens.keys()):
        if forge_writes(path) or old.tokens.get(path) == head.tokens.get(path):
            continue
        if path not in old.tokens:
            changes[path] = Edit(None, head.tokens[path])
            continue
        content = (await ctx.forge.content.read_file(as_, task, path, at=version)).content
        changes[path] = Edit(content, head.tokens.get(path))
    request = (await task_files.read_at(ctx, task, version)).request
    return await save(
        ctx,
        organiser,
        task,
        changes,
        request=RequestEdit(request, task_files.request_token(head)),
        confirm=confirm,
        asked=asked,
        keep_as_draft=keep_as_draft,
        message=f"Restore {version[:7]}",
    )


async def _publish(
    ctx: Context,
    organiser: Organiser,
    task: TaskId,
    checked: Checked,
    version: VersionId,
    latest: Publication | None,
    newest: Publication | None,
    changed: tuple[str, ...],
    rerun: tuple[str, ...],
    scores: bool,
    read: ReadChanges,
) -> Published:
    assert checked.definition is not None
    notes = checked.run_plan.notes if checked.run_plan is not None else ()
    if newest is not None and version == newest.version:
        # A save that published a change to how the task grades and stopped
        # before its regrade left the publication live and its submissions
        # graded as before: a save of the same files grades them again.
        # A task checked first is graded again when its check passes.
        regraded = rescored = 0
        started: uuid.UUID | None = None
        if (
            newest.grading_changed
            and not _checked_first(checked)
            and await gradings.behind(ctx, task, newest.id)
        ):
            regrading = await gradings.regrade(
                ctx,
                task,
                newest.id,
                cause=RegradeCause.SAVE,
                by=organiser.user.id,
                limit=checked.definition.submissions.max,
                scores=newest.scores_only,
            )
            regraded, rescored = regrading.queued, regrading.rescored
            started = regrading.regrade
        effect = await _save_effect(
            ctx, task, checked.definition, latest, (), regraded, ReadChanges(), rescores=rescored
        )
        again = (
            await pipelines.check_again(ctx, task, newest.id, checked.run_plan, organiser.user.id)
            if checked.run_plan is not None
            else None
        )
        return Published(
            newest.id,
            newest.number,
            newest.grading_changed,
            newest.changes,
            notes,
            regraded,
            rescored,
            effect,
            again,
            started,
        )
    notes = (*notes, *await _report(ctx, task, checked.definition, checked))
    note = write_note(
        bool(changed),
        changed,
        checked.workflows,
        checked_first=_checked_first(checked),
        scores_only=scores,
    )
    # A publication checked first is held back by its note until a save row
    # passes, so a save that fails once it is made leaves it unchecked, never
    # the task's (`published.live`).
    if latest is not None:
        # A value given an `entered` block the live version lacks starts with
        # no marks, before any mark can be entered under the new version
        # (stage 5 section 6 item 57).
        prior = entries.entered_values(await sources._definition_of(ctx, task, latest))
        added = entries.entered_values(checked.definition) - prior
        if added:
            await entries.start_again(ctx, task, added, organiser.user.id)
    publication = await ctx.forge.workspaces.publish(task, version, note)
    number = await sources._number_of(ctx, task, publication)
    checking: Check | None = None
    if checked.run_plan is not None:
        saving = await pipelines.queue_save(
            ctx, task, publication, checked.run_plan, organiser.user.id
        )
        checking = "checking" if saving is not None else None
    regraded = rescored = 0
    started = None
    if _regrades(changed, checked):
        regrading = await gradings.regrade(
            ctx,
            task,
            publication,
            cause=RegradeCause.SAVE,
            by=organiser.user.id,
            limit=checked.definition.submissions.max,
            scores=scores,
        )
        regraded, rescored = regrading.queued, regrading.rescored
        started = regrading.regrade
    counting = regraded, rescored
    if changed and _checked_first(checked):
        # Graded again once the save row passes: counted as the take-over
        # will choose them.
        counting = await gradings.to_regrade(
            ctx, task, limit=checked.definition.submissions.max, scores=scores
        )
    effect = await _save_effect(
        ctx,
        task,
        checked.definition,
        latest,
        changed,
        counting[0],
        read,
        rescores=counting[1],
        steps=rerun,
        scored_steps=_scored_again(checked) if scores else (),
        checked_first=_checked_first(checked),
        programs=_programs_again(checked, rerun),
    )
    if latest is None and not _checked_first(checked):
        # The task's first live publication; one checked first goes live,
        # and starts this, when its check is taken over (`pipelines.take_over`).
        places.ahead_at(ctx, task)
    log.info(
        "publications.published",
        task=task,
        publication=publication,
        number=number,
        version=version,
        grading_changed=bool(changed),
        regraded=regraded,
        rescored=rescored,
        user_id=organiser.user.id,
    )
    return Published(
        publication,
        number,
        bool(changed),
        changed,
        notes,
        regraded,
        rescored,
        effect,
        checking,
        started,
    )


async def _scores_only(
    ctx: Context,
    task: TaskId,
    live: Publication,
    before: Snapshot,
    after: Snapshot,
    changed: tuple[str, ...],
) -> bool:
    """Whether the save scores submissions again instead of grading them:
    all it changes against the live publication is the values' programs,
    and that publication's own regrade is not still owed, so every
    submission it would score is graded as the live one grades."""
    if not scores_only(before, after, changed):
        return False
    return not (live.grading_changed and await gradings.behind(ctx, task, live.id))


def _regrades(changed: tuple[str, ...], checked: Checked) -> bool:
    """Whether the save grades the task's submissions again now: when what
    it grades changed, every step of each grading running again (#625); but
    not for a task whose plan holds steps done
    at the save, which grades them again once its save row
    lets it take over (`pipelines`).
    """
    return bool(changed) and not _checked_first(checked)

"""Each exec program's set of packages, and its own languages of that set.

A program is a workflow's own when it is only that workflow's files, and
uses the set the workflow asks for (`own_set`); any other, the entrant's
code among them, uses the task's set (`TASK_SET`). A program's
`environment` input holds its set's lock of only its own languages.
"""

import math
from collections.abc import Iterator, Mapping
from typing import Any

from forge.domain.environment import TASK_SET, Asked, Environment, EnvironmentLock, own_set
from forge.domain.grading import WALL_CEILING, Machine, wall_of
from forge.domain.plan_basics import StepLimits
from forge.domain.primitives import PROGRAMS, PrimitiveDeclaration, exec_declaration, exec_room_mb
from forge.domain.run_plan.models import PipelineStep, RunPlan, RunPlanCheck, RunStep
from forge.domain.run_plan.plan_helpers import _declared, _outcome_words
from forge.domain.run_plan.records import EXEC_USE, PIPELINE_WORDS
from forge.domain.run_task.models import EntrantInput
from forge.domain.yaml_models import Problem

ENVIRONMENT = "environment"
LANGUAGE = "language"
PACKAGES = "packages"
"""The start of the id of a step that makes a set's language ready at the
save, building its packages that have no wheel."""


def builds_packages(step: str) -> bool:
    """Whether `step` makes a set's language ready at the save; no run goes
    through it."""
    return step.startswith(f"{PACKAGES}-")


def programs_in(inputs: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Each exec program's inputs: the several-programs form's each, or the
    inputs themselves of a form with a language."""
    if PROGRAMS in inputs:
        yield from inputs[PROGRAMS].get(PROGRAMS, {}).values()
    elif LANGUAGE in inputs:
        yield inputs


def set_of(plan: RunPlan, program: Mapping[str, Any]) -> str:
    """The set a program uses: its workflow's own when it is only the files
    of one pinned workflow, else the task's."""
    given = program.get("program", {})
    items = given.get("items", [given])
    pins = {each.get("pin", 0) for each in items if "workflow" in each}
    if len(pins) == 1 and all("workflow" in each for each in items):
        return own_set(plan.pinned(pins.pop()).environment)
    return TASK_SET


def languages_in(
    plan: RunPlan, program: Mapping[str, Any], entrant: Mapping[str, EntrantInput]
) -> set[str]:
    """The languages a program may be: the one written in, the entrant's
    options, or the words the step that gives it lists."""
    found: set[str] = set()
    language = program.get(LANGUAGE, {})
    if "value" in language:
        found.add(language["value"])
    if "entrant" in language:
        entry = entrant.get(language["entrant"])
        if entry is not None:
            found.update(entry.offered)
    if "step" in language:
        found.update((plan.steps[language["step"]].words or {}).get(language["output"], ()))
    return {"python" if each == "ipynb" else each for each in found}


def language_inputs(plan: RunPlan) -> set[str]:
    """The entrant inputs that give a program's language."""
    return {
        program[LANGUAGE]["entrant"]
        for step in plan.steps.values()
        for inputs in _inputs_of(step)
        for program in programs_in(inputs)
        if "entrant" in program.get(LANGUAGE, {})
    }


def _inputs_of(step: RunStep) -> list[Mapping[str, Any]]:
    if step.inputs is not None:
        return [step.inputs]
    return [item.inputs for item in (step.items or {}).values()]


def sets_of(plan: RunPlan, entrant: Mapping[str, EntrantInput]) -> dict[str, set[str]]:
    """The languages of each set's programs, the task's always among them."""
    found: dict[str, set[str]] = {TASK_SET: set()}
    for step in plan.steps.values():
        for inputs in _inputs_of(step):
            for program in programs_in(inputs):
                key = set_of(plan, program)
                found.setdefault(key, set()).update(languages_in(plan, program, entrant))
    return found


def asked_of(
    plan: RunPlan, environment: Environment | None, entrant: Mapping[str, EntrantInput]
) -> Asked:
    """What each set asks for: the task's `environment`, or a workflow's own,
    covering its programs' languages."""
    own = {
        own_set(pinned.environment): pinned.environment
        for pinned in (plan.workflow, *plan.inner_workflows)
    }
    return {
        key: ((environment if key == TASK_SET else own[key]) or Environment()).covering(languages)
        for key, languages in sets_of(plan, entrant).items()
    }


def _locked(lock: EnvironmentLock, key: str, wanted: set[str]) -> dict[str, Any] | None:
    """The `environment` value of a program of `key`'s set of `wanted`
    languages: that set's lock of only them, none when it locks none."""
    platforms = {
        platform: {
            language: entry.model_dump()
            for language, entry in languages.items()
            if language in wanted
        }
        for platform, languages in lock.sets.get(key, {}).items()
    }
    if not any(platforms.values()):
        return None
    return {ENVIRONMENT: {"version": lock.version, "prefix": lock.prefix, "sets": {key: platforms}}}


def _given(
    plan: RunPlan,
    lock: EnvironmentLock,
    inputs: Mapping[str, Any],
    entrant: Mapping[str, EntrantInput],
) -> dict[str, Any]:
    def one(program: Mapping[str, Any]) -> dict[str, Any]:
        value = _locked(lock, set_of(plan, program), languages_in(plan, program, entrant))
        return {**program, ENVIRONMENT: value} if value is not None else dict(program)

    if PROGRAMS in inputs:
        given = inputs[PROGRAMS]
        named = {name: one(each) for name, each in given.get(PROGRAMS, {}).items()}
        return {**inputs, PROGRAMS: {**given, PROGRAMS: named}}
    if LANGUAGE in inputs:
        return one(inputs)
    return dict(inputs)


def with_environment(
    plan: RunPlan, lock: EnvironmentLock, entrant: Mapping[str, EntrantInput]
) -> RunPlan:
    """The plan with each program's lock, and a step at the save for each
    set's language whose packages have no wheel, which builds them."""
    amended = {}
    for name, run_step in plan.steps.items():
        amended[name] = run_step.model_copy(
            update={
                "inputs": _given(plan, lock, run_step.inputs, entrant)
                if run_step.inputs is not None
                else None,
                "items": {
                    run: item.model_copy(
                        update={"inputs": _given(plan, lock, item.inputs, entrant)}
                    )
                    for run, item in run_step.items.items()
                }
                if run_step.items is not None
                else None,
            }
        )
    pipelines = {
        kind: tuple(_build_room(plan, lock, entrant, step) for step in steps)
        for kind, steps in plan.pipelines.items()
    }
    built = _packages(lock)
    amended |= {name: step for name, (step, _) in built.items()}
    save = (*(held for _, held in built.values()), *pipelines.get("save", ()))
    if save:
        pipelines["save"] = save
    return plan.model_copy(update={"steps": amended, "pipelines": pipelines})


def _source_build_mb(lock: EnvironmentLock, key: str) -> int:
    """What a step holds for exec's box that builds `key`'s set's Python
    sources, beside exec's room, as exec declares that box: `c_memory_mb`
    when the set locks a C compiler for them, else `memory_mb`; 0 when
    the set has no source."""
    pythons = [
        python
        for languages in lock.sets.get(key, {}).values()
        if (python := languages.get("python")) is not None
    ]
    if any(python.compiler is not None for python in pythons):
        return exec_declaration().source_builds.c_memory_mb + exec_room_mb()
    if any(python.sdists for python in pythons):
        return exec_declaration().source_builds.memory_mb + exec_room_mb()
    return 0


def _source_build_ms(lock: EnvironmentLock, key: str) -> int:
    """The time a step gives exec to build `key`'s set's Python sources,
    one after another, on a machine's first use: exec's declared time for
    each source, on the platform whose lock holds the most."""
    most = max(
        (
            len(python.sdists)
            for languages in lock.sets.get(key, {}).values()
            if (python := languages.get("python")) is not None
        ),
        default=0,
    )
    return most * exec_declaration().source_builds.time_ms


def _build_room(
    plan: RunPlan, lock: EnvironmentLock, entrant: Mapping[str, EntrantInput], step: PipelineStep
) -> PipelineStep:
    """`step` with room for exec's box that builds a set's Python sources
    (`_source_build_mb`) when a program it runs may be Python of that set,
    since the first use on a machine builds them: for every option when
    the program is Python whatever the entrant picks; else for the Python
    options of the entrant input that picks its language, and for every
    option of the step's other entrant inputs, whose memory takes that
    input at its most and so may be the least a grading reserves. Its time
    takes each such set's builds (`_source_build_ms`), whatever is picked."""
    always = 0
    picking: dict[str, int] = {}
    built: set[str] = set()
    for inputs in _inputs_of(plan.steps[step.step]):
        for program in programs_in(inputs):
            key = set_of(plan, program)
            wanted = _source_build_mb(lock, key)
            if not wanted or "python" not in languages_in(plan, program, entrant):
                continue
            built.add(key)
            name = program.get(LANGUAGE, {}).get("entrant")
            if name in step.memory_by:
                picking[name] = max(picking.get(name, 0), wanted)
            else:
                always = max(always, wanted)
    if not always and not picking:
        return step

    def least(name: str, option: str) -> int:
        return max(
            always,
            *(
                wanted
                for picker, wanted in picking.items()
                if picker != name or option in ("python", "ipynb")
            ),
            0,
        )

    memory_by = {
        name: {option: max(mb, least(name, option)) for option, mb in by.items()}
        for name, by in step.memory_by.items()
    }
    most = max(always, *picking.values(), 0)
    limits = step.limits.model_copy(
        update={
            "memory_mb": max(step.limits.memory_mb, most),
            "time_ms": step.limits.time_ms + sum(_source_build_ms(lock, key) for key in built),
        }
    )
    return step.model_copy(update={"limits": limits, "memory_by": memory_by})


def fitted(
    plan: RunPlan,
    lock: EnvironmentLock,
    entrant: Mapping[str, EntrantInput],
    machine: Machine,
) -> RunPlanCheck:
    """`plan` with each program's lock (`with_environment`), or what refuses
    it: a pipeline past the run ceiling once its steps take the time to
    build their sources, or a step whose room for building them no machine
    this task may run on holds, refused at the entrant input whose options
    need it when only some do, as the planner refuses the rest of a step's
    memory before (`_Planner.fit`)."""
    built = with_environment(plan, lock, entrant)
    task_set = _source_build_mb(lock, TASK_SET) > machine.memory_mb
    problems: list[Problem] = []
    ceiling = WALL_CEILING.total_seconds()
    for kind, steps in built.pipelines.items():
        total = wall_of([held.limits.time_ms for held in steps])
        if total > ceiling:
            problems.append(
                Problem(
                    path=("environment",) if _source_build_ms(lock, TASK_SET) else ("workflow",),
                    message=f"{PIPELINE_WORDS[kind]} take {math.ceil(total / 60)} minutes with "
                    "building the packages with no wheel they may use, but a pipeline may take "
                    f"at most {int(ceiling // 60)}. Ask for packages that have a wheel.",
                )
            )
    told: set[str] = set()
    for steps in built.pipelines.values():
        for held in steps:
            if held.limits.memory_mb <= machine.memory_mb or held.step in told:
                continue
            told.add(held.step)
            problems.append(_unbuilt(held, machine, task_set))
    if problems:
        return RunPlanCheck(problems, None)
    return RunPlanCheck([], built)


def _unbuilt(held: PipelineStep, machine: Machine, task_set: bool) -> Problem:
    """Why `held` fits no machine once it holds the room to build its
    sources: at the entrant input whose options need more, at the task's
    `environment` when the task's set is too big to build, else at its
    workflow, whose own set is."""
    words = "to build the packages with no wheel it may use"
    for name, by in held.memory_by.items():
        over = [option for option, mb in by.items() if mb > machine.memory_mb]
        if over and len(over) < len(by):
            return Problem(
                path=("inputs", name),
                message=f"The step {held.step} needs {max(by[each] for each in over)} MB of "
                f"memory when {name} is {' or '.join(over)}, {words}, but no machine this task "
                f"may run on has more than {machine.memory_mb}. Offer only the options it holds.",
            )
    return Problem(
        path=("environment",) if task_set else ("workflow",),
        message=f"The step {held.step} needs {held.limits.memory_mb} MB of memory, {words}, "
        f"but no machine this task may run on has more than {machine.memory_mb}. Ask for "
        "packages that have a wheel.",
    )


def save_build(
    exec_: PrimitiveDeclaration, inputs: Mapping[str, Any], **more: Any
) -> tuple[PrimitiveDeclaration, RunStep]:
    """A step done once at the save with exec's build form for `inputs`,
    with `more` of the step's fields, and exec as it is stepped there."""
    stepped = exec_.for_step(tuple(inputs), EXEC_USE)
    assert isinstance(stepped, PrimitiveDeclaration) and stepped.limits is not None
    step = RunStep.model_validate(
        {
            "class": "save_once",
            "cache": stepped.cache,
            "boxes": 1,
            "outputs": _declared(stepped),
            "words": _outcome_words(stepped.outputs),
            "inputs": inputs,
            **more,
        }
    )
    return stepped, step


def _packages(lock: EnvironmentLock) -> dict[str, tuple[RunStep, PipelineStep]]:
    """A step at the save for each set's language that locks a package with
    no wheel, `packages-<set>-<language>`, a workflow's set by the start of
    its key, making it ready with exec's build form and no program, so a
    package that does not build refuses the publication."""
    found: dict[str, tuple[RunStep, PipelineStep]] = {}
    for key, platforms in sorted(lock.sets.items()):
        built = {
            language
            for languages in platforms.values()
            for language, entry in languages.items()
            if entry.sdists
        }
        for language in sorted(built):
            value = _locked(lock, key, {language})
            assert value is not None
            name = f"{PACKAGES}-{key[:12]}-{language}"
            inputs = {LANGUAGE: {"value": language}, ENVIRONMENT: value}
            stepped, step = save_build(exec_declaration(), inputs)
            assert stepped.limits is not None
            limits = stepped.item_limits({LANGUAGE: frozenset({language})})
            limits["time_ms"] += stepped.limits.once_time_ms or 0
            if language == "python":
                limits["memory_mb"] = max(limits["memory_mb"], _source_build_mb(lock, key))
                limits["time_ms"] += _source_build_ms(lock, key)
            found[name] = (step, PipelineStep(step=name, limits=StepLimits(**limits)))
    return found

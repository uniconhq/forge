"""A workflow version's two files (6.2): `main.yml`, a Forgejo reusable
workflow with one job per step, and the values file, which holds the
inputs as declared, the outputs' words and the description. Built from the
workflow request, and read back into it.

Every input of `main.yml` is a string holding one JSON text (Decision 22).
A step job lists each port's value in its own `PORT_<port>` variable: a
typed value as text (`"2"`), a pointer such as `{"workflow": "/diff/"}`,
or a whole expression for an input or a nested workflow's output. A file
or folder port given a list, one that takes several values, has a variable
per item, `PORT_<port>/<n>` from 0. A step
that calls a nested workflow is a call by commit, named by its `use:`.
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from forge.domain import exact_json
from forge.domain.ci_files.jobs import (
    JOB_KEY,
    PORT_ENV,
    PREFIX,
    TYPES_ENV,
    VALUE_MAX,
    VALUE_TOO_LARGE,
    Repo,
    StepJob,
    expression,
    job_keys,
    step_job,
)
from forge.domain.environment import TASK_SET, Environment, own_set
from forge.domain.errors import InvalidName
from forge.domain.port_values import scalar_to_text
from forge.domain.primitives import FILE_NAME, PROGRAM, PROGRAMS, exec_declaration
from forge.domain.run_plan.records import EXEC_USE
from forge.domain.types import FILES, Type
from forge.domain.workflow_definition import (
    FORGE_INPUTS,
    REPORT_NAME,
    VALUES_FILE,
    BadReference,
    Reference,
    link_pairs,
    linked_groups,
    parse_workflow_ref,
    run_order,
    step_reads,
    steps_of,
    typed_code,
    whole_reference,
)
from forge.domain.yaml_models import Problem, dump_yaml, load_yaml

MAIN_FILE = ".forgejo/workflows/main.yml"
CALL_INPUTS: dict[str, dict[str, Any]] = {
    "workflow_sha": {"type": "string", "required": True},
    "prefix": {"type": "string", "default": ""},
    "run": {"type": "string", "required": True},
}
"""The inputs every `main.yml` takes from its caller (6.2)."""
ENVIRONMENT = "environment"
"""The port forge gives a program's set of the task's lock, never the author."""
LOCK_FILE = "lock.json"
_INPUT = {"type": "string", "default": "null"}
_STEP_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_OUTPUT = re.compile(r"(?:needs|jobs)\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs\.(\S+)")
_FETCHED = (None, Type.FILE, Type.FOLDER)
REFERENCE_IN_LIST = (
    "A reference is a port's whole value, or an item of a port that takes several, never an "
    "entry of another list."
)


@dataclass(frozen=True, slots=True)
class PrimitiveUse:
    """What a primitive gives its job: the command it runs on the step
    folder, whether it takes the cache, whether it runs code in boxes, so on
    an exec machine, and each input port's type, a programs port's by each
    of its own inputs."""

    command: tuple[str, ...]
    cache: bool
    boxed: bool
    ports: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkflowUse:
    """A workflow version a step calls: its repo and the commit its tag names."""

    repo: str
    sha: str

    @property
    def workflow(self) -> str:
        """The id of the workflow whose repo it is."""
        return self.repo.removesuffix(REPO_SUFFIX)


REPO_SUFFIX = ".workflow"


def workflow_repo(workflow: str) -> str:
    """The repo a workflow's files are in, by the workflow's id."""
    return f"{workflow}{REPO_SUFFIX}"


Use = PrimitiveUse | WorkflowUse


@dataclass(frozen=True, slots=True)
class MainFacts:
    """What building `main.yml` needs beside the request: the workflow's own
    repo and what each `use:` resolved to. A use left out did not resolve,
    and its job is written as a primitive's with no command (a draft)."""

    repo: str
    uses: Mapping[str, Use] = field(default_factory=dict)


def lock_pointer(key: str) -> str:
    """The value of an `environment` port: the set `key` of the task's lock."""
    return exact_json.dumps({"task": f"/{LOCK_FILE}", "set": key})


def _reference(value: object) -> Reference | None:
    if not isinstance(value, str):
        return None
    try:
        return whole_reference(value)
    except BadReference:
        return None


def identifier_problems(request: Mapping[str, Any]) -> list[Problem]:
    """What `main.yml` can't hold even in a draft: an input, step id,
    `use`, port, file or output name, or what a reference names, not of its
    pattern; an input named as one of forge's own; any `${{` but a whole
    reference, and a reference inside a list but as an item of a port that
    takes several (`many`); and a value over `VALUE_MAX`."""
    problems = typed_code(request, references=True)
    inputs = request.get("inputs")
    for name in inputs if isinstance(inputs, dict) else {}:
        if not (isinstance(name, str) and REPORT_NAME.fullmatch(name)) or name in FORGE_INPUTS:
            problems.append(
                Problem(
                    path=("inputs", name),
                    message=(
                        "An input's name is lowercase letters, digits and _, from a letter, "
                        "and none Unicon passes to every workflow itself."
                    ),
                )
            )
    steps = request.get("steps")
    for index, raw in enumerate(steps if isinstance(steps, list) else []):
        if not isinstance(raw, dict):
            continue
        step = raw.get("id")
        if step is not None and not (isinstance(step, str) and _STEP_ID.fullmatch(step)):
            problems.append(
                Problem(
                    path=("steps", index, "id"),
                    message="A step's id is lowercase letters, digits, - and _, at most 40.",
                )
            )
        use = raw.get("use")
        if use is not None:
            try:
                parse_workflow_ref(use if isinstance(use, str) else "")
            except InvalidName:
                problems.append(
                    Problem(
                        path=("steps", index, "use"),
                        message="A step uses unicon/exec, or a workflow as owner/name@version.",
                    )
                )
        given = raw.get("with")
        for path, each in _leaves(given) if isinstance(given, dict) else ():
            if len(exact_json.dumps(_plain(each)).encode()) > VALUE_MAX:
                problems.append(
                    Problem(path=("steps", index, "with", *path), message=VALUE_TOO_LARGE)
                )
        problems += _key_problems(raw.get("with"), ("steps", index, "with"))
        many = _many_ports() if use == EXEC_USE else frozenset()
        problems += _reference_problems(raw.get("with"), ("steps", index, "with"), many)
    outputs = request.get("outputs")
    for name, each in (outputs if isinstance(outputs, dict) else {}).items():
        if not (isinstance(name, str) and REPORT_NAME.fullmatch(name)):
            problems.append(
                Problem(
                    path=("outputs", name),
                    message="An output's name is lowercase letters, digits and _, from a letter.",
                )
            )
        if isinstance(each, dict):
            problems += _reference_problems(each.get("from"), ("outputs", name, "from"))
        else:
            problems += _reference_problems(each, ("outputs", name))
    return problems


def _many_ports() -> frozenset[str]:
    """The names of exec's ports that take several values, in any form, a
    program's of its programs port among them."""
    found: set[str] = set()
    for form in exec_declaration().forms.values():
        for name, port in form.inputs.items():
            inner = port.inputs or {}
            found |= {key for key, each in inner.items() if each.many}
            if port.many:
                found.add(name)
    return frozenset(found)


def _reference_problems(
    given: object, at: tuple[Any, ...], many: frozenset[str] = frozenset()
) -> list[Problem]:
    """A step's output read by a reference whose step, program or output
    is not of its pattern, and a reference in a list but as an item of a
    port in `many`."""
    if isinstance(given, dict):
        return [
            found
            for key, each in given.items()
            for found in _reference_problems(each, (*at, key), many)
        ]
    if isinstance(given, list) and at[-1] in many:
        return [
            found
            for index, each in enumerate(given)
            for found in _reference_problems(each, (*at, index))
        ]
    if isinstance(given, list):
        return [Problem(path=path, message=REFERENCE_IN_LIST) for path in _held(given, at)]
    found = _reference(given)
    if (
        found is None
        or (found.kind == "inputs" and REPORT_NAME.fullmatch(found.name))
        or found.kind == "workflow"
    ):
        return []
    if found.kind == "inputs":
        return [Problem(path=at, message="A reference names an input by its name.")]
    if found.kind != "steps" or (
        _STEP_ID.fullmatch(found.name) and REPORT_NAME.fullmatch(found.output or "")
    ):
        return []
    return [
        Problem(
            path=at,
            message=(
                "A reference names a step by its id, and its output by lowercase letters, "
                "digits and _."
            ),
        )
    ]


def _held(given: object, at: tuple[Any, ...]) -> Iterator[tuple[Any, ...]]:
    """Where `given` holds a reference, at any depth."""
    if isinstance(given, dict):
        for key, each in given.items():
            yield from _held(each, (*at, key))
    elif isinstance(given, list):
        for index, each in enumerate(given):
            yield from _held(each, (*at, index))
    elif _reference(given) is not None:
        yield at


def _key_problems(given: object, at: tuple[Any, ...]) -> list[Problem]:
    if not isinstance(given, dict):
        return []
    problems: list[Problem] = []
    for key, each in given.items():
        if not (isinstance(key, str) and FILE_NAME.fullmatch(key)):
            problems.append(
                Problem(
                    path=(*at, key),
                    message="A port's or file's name is letters, digits, ., - and _.",
                )
            )
        problems += _key_problems(each, (*at, key))
    return problems


def version_problems(request: Mapping[str, Any], boxes: frozenset[str]) -> list[Problem]:
    """What a workflow version's `main.yml` can't hold: a step id that is
    not a job's, and a workflow file passed into a called workflow, which
    checks out only its own. `boxes` are the uses that are workflows."""
    problems: list[Problem] = []
    for index, (step, use, given) in enumerate(steps_of(request)):
        if not JOB_KEY.fullmatch(step):
            problems.append(
                Problem(
                    path=("steps", index, "id"),
                    message="A step's id starts with a letter or _, as a job's does.",
                )
            )
        if use not in boxes:
            continue
        for name, value in given.items():
            at: tuple[Any, ...] = ("steps", index, "with", name)
            items = (
                {(*at, place): item for place, item in enumerate(value)}
                if isinstance(value, list)
                else {at: value}
            )
            for path, item in items.items():
                found = _reference(item)
                if found is None or found.kind != "workflow":
                    continue
                problems.append(
                    Problem(
                        path=path,
                        message=(
                            "A called workflow checks out only its own files, so it can't be "
                            "given this workflow's. Pass them to a step of this workflow instead."
                        ),
                    )
                )
    return problems


def _leaves(
    given: Mapping[str, Any], types: Mapping[str, Any] | None = None, at: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Any]]:
    """Each port value in a step's `with`, by its path: a mapping is a
    port's keys, each its own value, and a list given a file or folder port
    by `types`, one that takes several, its items, each by its place."""
    for key, each in given.items():
        path = (*at, key)
        if isinstance(each, dict) and each:
            yield from _leaves(each, types, path)
        elif isinstance(each, list) and types is not None and _leaf_type(types, path) in FILES:
            for index, item in enumerate(each):
                yield (*path, str(index)), item
        else:
            yield path, each


def _leaf_type(types: Mapping[str, Any], path: Sequence[str]) -> Any:
    """The type of the value at `path`, as the primitive's ports give it:
    a programs port's by each program's own input; none when unknown."""
    found = types.get(path[0])
    if isinstance(found, dict):
        found = found.get(path[2]) if len(path) > 2 else None
    return Type.FILE if found == Type.NAMED_FILES else found


def _plain(value: Any, text: bool = True) -> Any:
    """`value` with each scalar in its one spelling as text, or as it is
    when not `text`. A reference inside is no value, so it is never written
    where Forgejo would read it."""
    if isinstance(value, dict):
        return {key: _plain(each, text) for key, each in value.items()}
    if isinstance(value, list):
        return [_plain(each, text) for each in value]
    if value is None or _reference(value) is not None:
        return None
    return scalar_to_text(value) if text else value


def _step_pointer(step: str, port: str | None) -> str:
    return exact_json.dumps({"step": PREFIX + step, "output": port})


@dataclass(frozen=True, slots=True)
class _Writer:
    """Writes a request's values into `main.yml`. `calls` is the job key of
    each step that calls a nested workflow, by its id: its outputs reach a
    later job through `needs`. `own` is the key of the workflow's own set,
    none for a draft whose `environment` is not valid."""

    facts: MainFacts
    calls: Mapping[str, str]
    own: str | None
    group_of: Mapping[str, str]

    def value(self, raw: Any, needs: list[str], text: bool = True) -> str:
        """`raw` as one JSON text, or a whole expression, adding to `needs`
        a nested workflow it reads. A value of no known type, a draft's, is
        not made text, so it reads back as it was."""
        found = _reference(raw)
        if found is None:
            return exact_json.dumps(_plain(raw, text))
        if found.kind == "inputs":
            return str(found)
        if found.kind == "steps":
            key = self.calls.get(found.name)
            if key is None:
                return self.pointer(found)
            needs.append(key)
            return f"${{{{ needs.{key}.outputs.{found.port} }}}}"
        return exact_json.dumps({"workflow": f"/{found.name}"})

    def step(
        self, step: str, use: str, given: Mapping[str, Any], needs: list[str]
    ) -> dict[str, Any]:
        resolved = self.facts.uses.get(use)
        primitive = resolved if isinstance(resolved, PrimitiveUse) else NO_USE
        ports: dict[str, str] = {}
        files: set[str] = set()
        for path, raw in _leaves(given, primitive.ports):
            value = self.value(raw, needs, _leaf_type(primitive.ports, path) is not None)
            ports["/".join(path)] = value
            read = expression(value)
            if read is not None and _leaf_type(primitive.ports, path) in _FETCHED:
                files.add(read)
        programs = given.get(PROGRAMS)
        inner = primitive.ports.get(PROGRAMS)
        locks: dict[str, str | None] = {}
        if isinstance(programs, dict) and isinstance(inner, dict) and ENVIRONMENT in inner:
            for name, each in programs.items():
                program = each.get(PROGRAM) if isinstance(each, dict) else None
                locks[f"{PROGRAMS}/{name}/{ENVIRONMENT}"] = self.lock(program)
        elif ENVIRONMENT in primitive.ports:
            locks[ENVIRONMENT] = self.lock(given.get(PROGRAM))
        ports |= {path: lock for path, lock in locks.items() if lock is not None}
        repos = {0: Repo("workflow", self.facts.repo, "${{ inputs.workflow_sha }}")}
        return step_job(
            StepJob(
                step=step,
                use=use,
                needs=tuple(dict.fromkeys(needs)),
                boxed=primitive.boxed,
                cache=primitive.cache,
                command=primitive.command,
                types=primitive.ports,
                ports=ports,
                files=frozenset(files),
                repos=repos,
            )
        )

    def call(
        self, step: str, use: str, to: WorkflowUse, given: Mapping[str, Any], needs: list[str]
    ) -> dict[str, Any]:
        inputs = {name: self.value(raw, needs) for name, raw in given.items()}
        return {
            "name": use,
            **({"needs": list(dict.fromkeys(needs))} if needs else {}),
            "uses": f"{to.repo}/{MAIN_FILE}@{to.sha}",
            "with": {
                "workflow_sha": to.sha,
                "prefix": f"{PREFIX}{step}.",
                "run": "${{ inputs.run }}",
                **inputs,
            },
        }

    def lock(self, program: object) -> str | None:
        """The `environment` of a program: its workflow's own set when it is
        only the workflow's files, else the task's; none for a draft's own."""
        items = program if isinstance(program, list) else [program]
        own = all(
            isinstance(each, str)
            and (found := _reference(each)) is not None
            and found.kind == "workflow"
            for each in items
        )
        if not own:
            return lock_pointer(TASK_SET)
        return lock_pointer(self.own) if self.own is not None else None

    def pointer(self, found: Reference) -> str:
        """A step's output, a linked step's read from its group's job."""
        group = self.group_of.get(found.name)
        if group is None:
            return _step_pointer(found.name, found.port)
        return _step_pointer(group, f"{found.name}.{found.output}")

    def output(self, found: Reference) -> str:
        if found.kind == "inputs":
            return str(found)
        key = self.calls.get(found.name)
        if key is None:
            return self.pointer(found)
        return f"${{{{ jobs.{key}.outputs.{found.port} }}}}"


NO_USE = PrimitiveUse((), False, False)
"""What a `use:` that did not resolve gives its job: a draft's."""


def _wired(each: object) -> tuple[Reference | None, Any]:
    """An output's reference, when it reads an input or a step, and its
    words; else none and the output as it was given."""
    found = _reference(each.get("from") if isinstance(each, dict) else each)
    if found is None or found.kind == "workflow":
        return None, each
    words = (
        {key: value for key, value in each.items() if key != "from"}
        if isinstance(each, dict)
        else {}
    )
    return found, words


def _own_set(request: Mapping[str, Any]) -> str | None:
    try:
        return own_set(Environment.model_validate(request.get("environment") or {}))
    except ValidationError:
        return None


def _grouped(
    request: Mapping[str, Any],
) -> tuple[list[tuple[str, str, dict[str, Any]]], dict[str, str]]:
    """The request's steps in the order they run, each linked group made
    one step of exec's programs form, its id the steps' ids joined by `+`,
    and the group of each linked step. A draft whose step ids are not each
    written once stays as written."""
    steps = steps_of(request)
    ids = [step for step, _, _ in steps]
    if len(set(ids)) < len(ids):
        return steps, {}
    pairs = link_pairs(request.get("links"), {step: use for step, use, _ in steps})
    group_of: dict[str, str] = {}
    for linked in linked_groups(pairs):
        ordered = [step for step in ids if step in linked]
        group_of |= dict.fromkeys(ordered, "+".join(ordered))
    by_id = {step: (use, given) for step, use, given in steps}
    reads = [(step, [read for _, read in step_reads(given)]) for step, _, given in steps]
    found: list[tuple[str, str, dict[str, Any]]] = []
    for key in run_order(reads, group_of):
        if key not in by_id:
            members = key.split("+")
            programs = {each: by_id[each][1] for each in members}
            links = [f"{first} -> {second}" for first, second in pairs if first in members]
            found.append((key, by_id[members[0]][0], {PROGRAMS: programs, "links": links}))
        else:
            found.append((key, *by_id[key]))
    return found, group_of


def build_main(request: Mapping[str, Any], facts: MainFacts) -> bytes:
    """`main.yml` for the workflow request, as far as it goes: a half-done
    request builds too (Open question 31). A linked group is one job."""
    steps, group_of = _grouped(request)
    keys = job_keys([step for step, _, _ in steps])
    calls: dict[str, str] = {}
    for (step, use, _), key in zip(steps, keys, strict=True):
        if isinstance(facts.uses.get(use), WorkflowUse):
            calls.setdefault(step, key)
    writer = _Writer(facts, calls, _own_set(request), group_of)
    jobs: dict[str, Any] = {}
    for index, ((step, use, given), key) in enumerate(zip(steps, keys, strict=True)):
        needs = [keys[index - 1]] if index else []
        resolved = facts.uses.get(use)
        jobs[key] = (
            writer.call(step, use, resolved, given, needs)
            if isinstance(resolved, WorkflowUse)
            else writer.step(step, use, given, needs)
        )
    inputs = request.get("inputs")
    call: dict[str, Any] = {
        "inputs": {
            **CALL_INPUTS,
            **{name: dict(_INPUT) for name in (inputs if isinstance(inputs, dict) else {})},
        }
    }
    outputs = request.get("outputs")
    wired = {
        name: {"value": writer.output(found)}
        for name, each in (outputs if isinstance(outputs, dict) else {}).items()
        if (found := _wired(each)[0]) is not None
    }
    if wired:
        call["outputs"] = wired
    return dump_yaml({"on": {"workflow_call": call}, "jobs": jobs})


KEPT = ("description", "environment", "inputs", "links")
"""What the values file holds of the request as it was given."""
ORDER = "order"
"""The steps' ids as written, kept where linked steps run in another order."""


def build_values(request: Mapping[str, Any]) -> bytes:
    """The version's values file: its description, its packages, its inputs
    as declared, and each output's words, or the output as given where it reads no input
    or step, in order."""
    kept: dict[str, Any] = {key: request[key] for key in KEPT if key in request}
    written = [step for step, _, _ in steps_of(request)]
    ran = [each for step, _, _ in _grouped(request)[0] for each in step.split("+")]
    if ran != written:
        kept[ORDER] = written
    outputs = request.get("outputs")
    if "outputs" in request:
        kept["outputs"] = {
            name: _wired(each)[1]
            for name, each in (outputs if isinstance(outputs, dict) else {}).items()
        }
    return dump_yaml(kept)


def called(main: bytes) -> list[str]:
    """The `use:` of each step of `main.yml` that calls a nested workflow,
    whose declared inputs reading it back needs."""
    try:
        jobs = _mapping(main)["jobs"]
        return [job["name"] for job in jobs.values() if "uses" in job]
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"the workflow's files are not of forge's shape: {error}") from None


def read_request(
    main: bytes, values: bytes, inputs: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """The request a version's `main.yml` and values file were built from.
    `inputs` is each called workflow's input types by its `use:`, so a value
    typed into a call reads back as its type; a primitive's ports' types are
    in its job. `ValueError` for files not of forge's shape."""
    try:
        document = _mapping(main)
        kept = _mapping(values)
        request: dict[str, Any] = {key: kept[key] for key in KEPT if key in kept}
        jobs: dict[str, Any] = document["jobs"]
        ids = {key: _job_id(job) for key, job in jobs.items()}
        steps: list[dict[str, Any]] = []
        for key, job in jobs.items():
            if "uses" in job:
                use = job["name"]
                types = (inputs or {}).get(use, {})
                given = {
                    name: _read(value, ids, types.get(name))
                    for name, value in job["with"].items()
                    if name not in CALL_INPUTS
                }
            else:
                use, given = _ports(job, ids)
            if "+" in ids[key]:
                steps.extend(
                    {"id": name, "use": use, "with": each} for name, each in given[PROGRAMS].items()
                )
                continue
            step: dict[str, Any] = {"id": ids[key]} if ids[key] else {}
            if use:
                step["use"] = use
            steps.append({**step, "with": given})
        if ORDER in kept:
            steps.sort(key=lambda step: kept[ORDER].index(step.get("id", "")))
        request["steps"] = steps
        if "outputs" in kept:
            wired = document["on"]["workflow_call"].get("outputs", {})
            request["outputs"] = {
                name: _output(wired.get(name), words, ids)
                for name, words in kept["outputs"].items()
            }
    except (KeyError, TypeError, AttributeError, IndexError) as error:
        raise ValueError(f"the workflow's files are not of forge's shape: {error}") from None
    return request


def _job_id(job: Mapping[str, Any]) -> str:
    if "uses" in job:
        found: str = job["with"]["prefix"]
        return found.removeprefix(PREFIX).removesuffix(".")
    name: str = job["name"]
    return name.removeprefix(PREFIX)


def _ports(job: Mapping[str, Any], ids: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
    """A step job's `use:` and its `with`, from its `PORT_` variables."""
    primitive = next(step for step in job["steps"] if TYPES_ENV in step.get("env", {}))
    env: dict[str, str] = primitive["env"]
    types = exact_json.loads(env[TYPES_ENV])
    given: dict[str, Any] = {}
    for name, value in env.items():
        path = name.removeprefix(PORT_ENV).split("/")
        if not name.startswith(PORT_ENV) or _locked(path):
            continue
        held = given
        for key in path[:-1]:
            held = held.setdefault(key, {})
        held[path[-1]] = _read(value, ids, _leaf_type(types, path))
    use = primitive.get("name", "")
    _listed(given, types, _many_ports() if use == EXEC_USE else frozenset())
    return use, given


def _locked(path: list[str]) -> bool:
    """Whether `path` is an `environment` port forge writes: the step's, or a program's."""
    return path == [ENVIRONMENT] or (
        len(path) == 3 and path[0] == PROGRAMS and path[2] == ENVIRONMENT
    )


def _listed(
    given: dict[str, Any],
    types: Mapping[str, Any],
    many: frozenset[str],
    at: tuple[str, ...] = (),
) -> None:
    """Turn each port in `many` read back as its items, keyed by their
    places, into the list it was written from."""
    for key, each in given.items():
        path = (*at, key)
        if not isinstance(each, dict) or not each:
            continue
        if key in many and _leaf_type(types, path) in FILES:
            given[key] = [each[name] for name in sorted(each, key=int)]
        else:
            _listed(each, types, many, path)


def _step_reference(step: str, port: str) -> str:
    """A step's output; a linked group's is its program's step's."""
    if "+" in step:
        program, _, output = port.partition(".")
        return str(Reference("steps", program, output))
    return str(Reference("steps", step, port))


def _read(text: str, ids: Mapping[str, str], typed: Any) -> Any:
    """The request's value `text` was written from, a typed value read as
    `typed`."""
    read = expression(text)
    if read is not None:
        found = _OUTPUT.fullmatch(read)
        if found is not None:
            return _step_reference(ids[found[1]], found[2])
        return f"${{{{ {read} }}}}"
    value = exact_json.loads(text)
    if isinstance(value, dict) and "step" in value:
        return _step_reference(value["step"].removeprefix(PREFIX), value["output"])
    if isinstance(value, dict) and "workflow" in value:
        return str(Reference("workflow", value["workflow"].removeprefix("/")))
    return typed_value(value, typed)


def typed_value(value: Any, typed: Any) -> Any:
    """A value read from its text, as its declared type `typed` reads it."""
    if isinstance(value, list):
        return [typed_value(each, typed) for each in value]
    if isinstance(value, dict):
        return {key: typed_value(each, None) for key, each in value.items()}
    if not isinstance(value, str):
        return value
    if typed == Type.BOOLEAN and value in ("true", "false"):
        return value == "true"
    if typed == Type.NUMBER:
        try:
            number = exact_json.loads(value)
        except ValueError:
            return value
        if isinstance(number, int | Decimal) and not isinstance(number, bool):
            return number
    return value


def _output(wired: Any, words: Any, ids: Mapping[str, str]) -> Any:
    if wired is None:
        return words
    read = _read(wired["value"], ids, None)
    return {"from": read, **words} if words else read


def _mapping(content: bytes) -> dict[str, Any]:
    document = load_yaml(content)
    if not isinstance(document, dict):
        raise ValueError("the file is not a mapping")
    return document


def workflow_files(request: Mapping[str, Any], facts: MainFacts) -> dict[str, bytes]:
    """A version's `main.yml` and values file, at their paths in its repo."""
    return {MAIN_FILE: build_main(request, facts), VALUES_FILE: build_values(request)}

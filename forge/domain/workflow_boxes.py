"""A run workflow that uses another as a step, expanded into one flat list of
primitive steps (SIMPLER-CORE.md 7.4).

A box's `use:` names a run workflow at a version. `flatten` walks every box
depth first and writes one `RunWorkflow` whose steps are the primitive
steps, each named by its path (`build/compile`). Steps one workflow links
become one step of exec's programs form, named by their ids joined with
`+` (`entrant+judge`), placed after every step they read. A workflow with
no box and no link is left as it was written. The checker then reads that
flat workflow, and `placed` maps a problem back onto the written file: one
inside a box lands on the outermost box, with `step` holding the path, and
one in a linked group on the step it is about.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from forge.domain.primitives import Port
from forge.domain.run_workflow import RunWorkflowCheck
from forge.domain.workflow_definition import (
    EXEC,
    MAX_USES,
    BadReference,
    Reference,
    RunInput,
    RunOutput,
    RunStep,
    RunWorkflow,
    linked_groups,
    needs,
    run_order,
    step_reads,
    step_reference,
    whole_reference,
)
from forge.domain.yaml_models import Path, Problem

_DROP = object()


@dataclass(frozen=True, slots=True)
class BoxGiven:
    """One box as the checker reads its `with:`: its path, the written step
    it hangs from, the flat index of its first primitive step, its inner
    inputs as ports, and the `with:` rewritten into the flat workflow.
    """

    path: str
    place: int
    first: int
    use: str
    inputs: dict[str, Port]
    given: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class FlatWorkflow:
    """A run workflow expanded into primitive steps. `places` maps each flat
    step's path to the index of the outermost written step it comes from.
    `pins` is the `use:` of pins 1 onwards, in the order each version was
    first met. `linked` holds each linked group's steps by its id, in the
    order its programs run.
    """

    workflow: RunWorkflow
    places: dict[str, int]
    boxes: tuple[BoxGiven, ...]
    pins: tuple[str, ...]
    linked: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def rewritten(self) -> bool:
        """Whether the flat workflow differs from the written one."""
        return bool(self.boxes or self.linked)


def port_of(given: RunInput) -> Port:
    """The port a box's input is checked as: its type, options and whether
    it may be left out. Who gives it is the task's, and is not part of this."""
    return Port(type=given.type, options=given.options, optional=given.optional)


class _Rewrite:
    """Rewrites one workflow's references into the flat workflow's names."""

    def __init__(
        self,
        workflow: RunWorkflow,
        prefix: str,
        pin: int,
        given: Mapping[str, object] | None,
        inners: Mapping[str, RunWorkflow],
        pins: Mapping[str, int],
        stack: tuple[str, ...] = (),
    ) -> None:
        self.workflow = workflow
        self.prefix = prefix
        self.pin = pin
        self.given = given
        self.inners = inners
        self.pins = pins
        self.stack = stack
        self.problems: list[Problem] = []

    def step_path(self, step_id: str) -> str:
        return f"{self.prefix}/{step_id}" if self.prefix else step_id

    def value(self, raw: object) -> object:
        if isinstance(raw, str):
            return self.text(raw)
        if isinstance(raw, dict):
            kept = {}
            for key, item in raw.items():
                rewritten = self.value(item)
                if rewritten is not _DROP:
                    kept[key] = rewritten
            return kept
        if isinstance(raw, list):
            return [item for item in (self.value(each) for each in raw) if item is not _DROP]
        return raw

    def text(self, raw: str) -> object:
        try:
            whole = whole_reference(raw)
        except BadReference as bad:
            self._bad(str(bad))
            return raw
        return raw if whole is None else self.whole(whole, raw)

    def whole(self, reference: Reference, raw: str) -> object:
        if reference.kind == "inputs":
            return self._input(reference.name, raw)
        if reference.kind == "steps":
            return self._step(reference, raw)
        if reference.kind == "workflow" and self.pin:
            return str(replace(reference, pin=self.pin))
        return raw

    def _input(self, name: str, raw: str) -> object:
        if self.given is None:
            return raw
        return self.given.get(name, _DROP)

    def _step(self, reference: Reference, raw: str) -> object:
        step_id = reference.name
        use = self._use(step_id)
        if use is not None and use in self.inners:
            named = _from(self.inners[use].outputs.get(reference.output or ""))
            if named is None:
                listed = ", ".join(sorted(self.inners[use].outputs)) or "none"
                self._bad(f"{self.step_path(step_id)} gives only the outputs of {use}: {listed}.")
                return raw
            return self._output(use, self.step_path(step_id), named)
        path = self.step_path(step_id)
        if path == step_id:
            return raw
        return str(replace(reference, name=path))

    def _output(self, use: str, box_path: str, named: str) -> str:
        if box_path in self.stack:
            self._bad(f"{box_path}'s outputs refer to themselves.")
            return named
        nested = _Rewrite(
            self.inners[use],
            box_path,
            self.pins[use],
            None,
            self.inners,
            self.pins,
            (*self.stack, box_path),
        )
        rewritten = nested.text(named)
        self.problems.extend(nested.problems)
        return rewritten if isinstance(rewritten, str) else named

    def _use(self, step_id: str) -> str | None:
        for step in self.workflow.steps:
            if step.id == step_id:
                return str(step.use)
        return None

    def _bad(self, message: str) -> None:
        self.problems.append(Problem(path=(), message=message))


def flatten(
    outer: RunWorkflow,
    inners: Mapping[str, RunWorkflow],
    pins: Mapping[str, int],
) -> FlatWorkflow | list[Problem]:
    """The flat workflow of `outer`, or the problems that refuse it. `inners`
    maps a box's `use:` to the run workflow it names, and `pins` maps that
    `use:` to its pin, from 1 in the order the versions were first met. A
    workflow with no box and no link is returned as it was written.
    """
    places: dict[str, int]
    if not outer.links and not any(str(step.use) in inners for step in outer.steps):
        places = {step.id: index for index, step in enumerate(outer.steps)}
        return FlatWorkflow(outer, places, (), ())

    problems: list[Problem] = []
    steps: list[RunStep] = []
    places = dict[str, int]()
    boxes: list[BoxGiven] = []
    pairs: list[tuple[str, str]] = []

    def walk(
        workflow: RunWorkflow,
        prefix: str,
        pin: int,
        given: Mapping[str, object] | None,
        place: int,
        *,
        own: bool,
    ) -> None:
        pairs.extend(
            (f"{prefix}/{first}", f"{prefix}/{second}") if prefix else (first, second)
            for first, second in workflow.link_pairs()
        )
        for index, step in enumerate(workflow.steps):
            written = index if own else place
            use = str(step.use)
            path = f"{prefix}/{step.id}" if prefix else step.id
            at: Path = ("steps", written, "with")
            if use in inners:
                refused, raw_given = _box_with(step, inners[use], use, path, written)
                problems.extend(refused)
                if refused:
                    continue
                parent = _Rewrite(workflow, prefix, pin, given, inners, pins)
                prepared: dict[str, object] = {}
                missed = False
                for key, value in raw_given.items():
                    rewritten = parent.value(value)
                    if rewritten is _DROP:
                        if not inners[use].inputs[key].optional:
                            problems.append(
                                Problem(
                                    path=("steps", written, "with", key),
                                    message=f"{path} gives no value for {key}, which {use} needs.",
                                )
                            )
                            missed = True
                        continue
                    prepared[key] = rewritten
                problems.extend(_located(parent.problems, at))
                if parent.problems or missed:
                    continue
                boxes.append(
                    BoxGiven(
                        path,
                        written,
                        len(steps),
                        use,
                        {name: port_of(port) for name, port in inners[use].inputs.items()},
                        prepared,
                    )
                )
                walk(inners[use], path, pins[use], prepared, written, own=False)
                continue
            writer = _Rewrite(workflow, prefix, pin, given, inners, pins)
            copied = writer.value(step.with_)
            problems.extend(_located(writer.problems, at))
            if not isinstance(copied, dict):
                continue
            places[path] = written
            if path == step.id and copied == step.with_:
                steps.append(step)
            else:
                steps.append(RunStep.model_construct(id=path, use=step.use, with_=copied))

    walk(outer, "", 0, None, 0, own=True)
    output_writer = _Rewrite(outer, "", 0, None, inners, pins)
    outputs = _outputs(outer, output_writer)
    problems.extend(output_writer.problems)
    if problems:
        return problems
    groups = _Groups(linked_groups(pairs), pairs, steps, places, boxes)
    problems = groups.problems()
    if problems:
        return problems
    flat = RunWorkflow.model_construct(
        environment=outer.environment,
        inputs=outer.inputs,
        steps=groups.steps(),
        outputs={name: groups.relinked(entry) for name, entry in outputs.items()},
    )
    order = tuple(use for use, _pin in sorted(pins.items(), key=lambda item: item[1]))
    return FlatWorkflow(flat, places, groups.boxes(boxes), order, groups.members)


class _Groups:
    """The flat steps with each linked group made one step of exec's
    programs form, and every reference to one of its steps rewritten to
    that step's program in it."""

    def __init__(
        self,
        groups: list[tuple[str, ...]],
        pairs: list[tuple[str, str]],
        steps: list[RunStep],
        places: Mapping[str, int],
        boxes: list[BoxGiven],
    ) -> None:
        self.flat = steps
        self.pairs = pairs
        self.places = places
        self.given = boxes
        self.by_id = {step.id: step for step in steps}
        index = {step.id: at for at, step in enumerate(steps)}
        self.members: dict[str, tuple[str, ...]] = {}
        self.of: dict[str, tuple[str, str]] = {}
        """Each linked step's group and its program's name there."""
        for group in groups:
            ordered = tuple(sorted(group, key=index.__getitem__))
            prefix, _, _ = ordered[0].rpartition("/")
            names = [each.rpartition("/")[2] for each in ordered]
            group_id = (f"{prefix}/" if prefix else "") + "+".join(names)
            self.members[group_id] = ordered
            self.of |= {path: (group_id, name) for path, name in zip(ordered, names, strict=True)}
        self.group_of = {path: group_id for path, (group_id, _) in self.of.items()}
        self.reads = [(step.id, [read for _, read in step_reads(step.with_, ())]) for step in steps]
        # A box's `with:` is checked at its first step, so that step waits for it.
        for box in boxes:
            self.reads[box.first][1].extend(read for _, read in step_reads(box.given, ()))
        self.order = run_order(self.reads, self.group_of)

    def problems(self) -> list[Problem]:
        """A linked step reading a step it is linked with, and a step reading
        a linked step whose group waits for it."""
        needed = needs(self.reads, self.group_of)
        readers: list[tuple[str, int, str, object]] = [
            (step.id, self.places[step.id], step.id, step.with_) for step in self.flat
        ]
        readers += [(box.path, box.place, self.flat[box.first].id, box.given) for box in self.given]
        found: list[Problem] = []
        for step, at, first, raw in readers:
            own = self.group_of.get(first, first)
            for keys, read in step_reads(raw, ()):
                group = self.group_of.get(read)
                if group is None:
                    continue
                if group == own:
                    message = (
                        f"{step} reads {read}, a step it is linked with, and linked steps "
                        "run at the same time. Read it in a later step, or through the pipe."
                    )
                elif _waits(needed, group, own):
                    others = ", ".join(each for each in self.members[group] if each != read)
                    message = (
                        f"{step} reads {read}, which runs together with {others}, and they "
                        f"wait for {step} or a step written after it, so no order runs them. "
                        f"Read {read} after them, or through the pipe."
                    )
                else:
                    continue
                found.append(_problem(step, at, keys, message))
        return found

    def steps(self) -> tuple[RunStep, ...]:
        found: list[RunStep] = []
        for key in self.order:
            members = self.members.get(key)
            if members is None:
                step = self.by_id[key]
                relinked = self.relinked(step.with_)
                if relinked != step.with_:
                    step = RunStep.model_construct(id=step.id, use=step.use, with_=relinked)
                found.append(step)
                continue
            by_name = {self.of[each][1]: each for each in members}
            links = [
                f"{self.of[first][1]} -> {self.of[second][1]}"
                for first, second in self.pairs
                if first in members
            ]
            given = {
                "programs": {
                    name: self.relinked(self.by_id[path].with_) for name, path in by_name.items()
                },
                "links": links,
            }
            found.append(RunStep.model_construct(id=key, use=EXEC, with_=given))
        return tuple(found)

    def relinked(self, raw: Any) -> Any:
        """`raw` with each reference to a linked step read from its group."""
        if isinstance(raw, dict):
            return {key: self.relinked(each) for key, each in raw.items()}
        if isinstance(raw, list):
            return [self.relinked(each) for each in raw]
        if isinstance(raw, RunOutput):
            relinked = self.relinked(raw.from_)
            return raw if relinked == raw.from_ else raw.model_copy(update={"from_": relinked})
        found = step_reference(raw)
        if found is None or found.name not in self.of or found.output is None:
            return raw
        group_id, name = self.of[found.name]
        return str(Reference("steps", group_id, found.output, name))

    def boxes(self, boxes: list[BoxGiven]) -> tuple[BoxGiven, ...]:
        """Each box with its first step's index in the steps kept, and its
        `with:` read from the groups."""
        position = {key: at for at, key in enumerate(self.order)}
        kept = [position[self.group_of.get(step.id, step.id)] for step in self.flat]
        return tuple(
            replace(
                box,
                first=kept[box.first],
                given=self.relinked(dict(box.given)),
            )
            for box in boxes
        )


def _problem(step: str, at: int, keys: Path, message: str) -> Problem:
    if "/" in step:
        return Problem(path=("steps", at), message=f"In `{step}`: {message}", step=step)
    return Problem(path=("steps", at, "with", *keys), message=message, step=step)


def _waits(needed: Mapping[str, tuple[int, set[str]]], start: str, goal: str) -> bool:
    """Whether `start` waits, step by step, for `goal`."""
    seen: set[str] = set()
    left = [start]
    while left:
        key = left.pop()
        if key == goal:
            return True
        if key not in seen and key in needed:
            seen.add(key)
            left.extend(needed[key][1])
    return False


def _box_with(
    step: RunStep, inner: RunWorkflow, use: str, path: str, place: int
) -> tuple[list[Problem], dict[str, object]]:
    """The keys of the box's `with:` against the inner inputs. The values
    are still as the box wrote them; the caller rewrites them."""
    problems: list[Problem] = []
    names = set(inner.inputs)
    for key in step.with_:
        if key not in names:
            listed = ", ".join(sorted(names)) or "none"
            problems.append(
                Problem(
                    path=("steps", place, "with", key),
                    message=f"{key} is not an input of {use}, whose inputs are {listed}.",
                )
            )
    given: dict[str, object] = {}
    for name, port in inner.inputs.items():
        if name not in step.with_:
            if not port.optional:
                problems.append(
                    Problem(
                        path=("steps", place, "with", name),
                        message=f"{path} gives no value for {name}, which {use} needs.",
                    )
                )
            continue
        given[name] = step.with_[name]
    return problems, given


def _from(value: object) -> str | None:
    """The step output an entry names, or none when it is not one."""
    if isinstance(value, str):
        return value
    if isinstance(value, RunOutput):
        return value.from_
    return None


def _outputs(outer: RunWorkflow, writer: _Rewrite) -> dict[str, str | RunOutput]:
    outputs: dict[str, str | RunOutput] = {}
    for name, entry in outer.outputs.items():
        raw = entry if isinstance(entry, str) else entry.from_
        start = len(writer.problems)
        rewritten = writer.text(raw)
        _stamp(writer.problems, start, ("outputs", name))
        if not isinstance(rewritten, str):
            continue
        if isinstance(entry, str):
            outputs[name] = entry if rewritten == raw else rewritten
        elif rewritten == entry.from_:
            outputs[name] = entry
        else:
            outputs[name] = entry.model_copy(update={"from_": rewritten})
    return outputs


def _stamp(problems: list[Problem], start: int, path: Path) -> None:
    for problem in problems[start:]:
        if not problem["path"]:
            problem["path"] = path


def _located(problems: list[Problem], path: Path) -> list[Problem]:
    return [
        Problem(path=problem["path"] or path, message=problem["message"]) for problem in problems
    ]


def _step_of(path: Path) -> int | None:
    """The flat step's index a path under `steps` names, or none."""
    if len(path) >= 2 and path[0] == "steps" and isinstance(path[1], int):
        return path[1]
    return None


def place(flat: FlatWorkflow, path: Path) -> Path:
    """The written file's path for a path into the flat workflow. One under
    a step inside a box is the outermost box's step and nothing after it,
    since the box has no `with` of that inner key. A box's own `with:` keeps
    its key. Inputs, reports and `steps` as a whole are unchanged.
    """
    index = _step_of(path)
    if index is None:
        return path
    rest = path[2:]
    kept = _box_input(flat, index, rest)
    if kept is not None:
        return kept
    if index >= len(flat.workflow.steps):
        return path
    step_id = flat.workflow.steps[index].id
    if step_id in flat.linked:
        member, rest = _member(flat, step_id, rest)
        if member is None:
            first = flat.linked[step_id][0]
            return ("links",) if "/" not in first else ("steps", flat.places[first])
        step_id = member
    written = flat.places.get(step_id, index)
    if "/" not in step_id:
        return ("steps", written, *rest)
    return ("steps", written)


def _member(flat: FlatWorkflow, group: str, rest: Path) -> tuple[str | None, Path]:
    """The linked step a path into its group's step is about, and the path
    in that step; none for the group's links. A path about the group as a
    whole lands on its last step."""
    members = flat.linked[group]
    if rest[:2] == ("with", "links"):
        return None, ()
    if rest[:2] == ("with", "programs") and len(rest) > 2:
        named = [each for each in members if each.rpartition("/")[2] == rest[2]]
        if named:
            return named[0], ("with", *rest[3:])
    return members[-1], ()


def _box_input(flat: FlatWorkflow, index: int, rest: Path) -> Path | None:
    """The written path of a box's own `with:` key, checked at its first
    flat step. None when `rest` is a key of the step inside the box.
    """
    if len(rest) < 2 or rest[0] != "with":
        return None
    for box in flat.boxes:
        if box.first == index and rest[1] in box.inputs:
            return ("steps", box.place, *rest)
    return None


def placed(check: RunWorkflowCheck, flat: FlatWorkflow) -> RunWorkflowCheck:
    """`check` with every path mapped back onto the written file. A problem
    at a step inside a box names that step, and its words start with the path.
    """
    return RunWorkflowCheck(
        [_placed_problem(flat, problem) for problem in check.problems],
        check.steps,
        check.reports,
        {
            name: [replace(use, path=place(flat, use.path)) for use in uses]
            for name, uses in check.uses.items()
        },
        [replace(item, path=place(flat, item.path)) for item in check.deferred],
        [replace(item, path=place(flat, item.path)) for item in check.time_limits],
        check.outputs,
    )


def _placed_problem(flat: FlatWorkflow, problem: Problem) -> Problem:
    index = _step_of(problem["path"])
    if index is None:
        return problem
    if _box_input(flat, index, problem["path"][2:]) is not None:
        return Problem(path=place(flat, problem["path"]), message=problem["message"])
    if index >= len(flat.workflow.steps):
        return problem
    step_id = flat.workflow.steps[index].id
    if step_id in flat.linked:
        member, _ = _member(flat, step_id, problem["path"][2:])
        step_id = member or step_id
    if "/" not in step_id:
        return Problem(path=place(flat, problem["path"]), message=problem["message"], step=step_id)
    return Problem(
        path=place(flat, problem["path"]),
        message=f"In `{step_id}`: {problem['message']}",
        step=step_id,
    )


def over_cap(count: int) -> Problem | None:
    """The expansion's cap, 32 distinct `use:` references at every level
    together. None when `count` is within it.
    """
    if count <= MAX_USES:
        return None
    return Problem(
        path=("steps",),
        message=(
            f"Expanded, this workflow uses {count} different workflow versions and "
            f"primitives, and at most {MAX_USES} are allowed. Use fewer."
        ),
    )

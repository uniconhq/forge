from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any

from forge.domain.blocks.catalogue import ALL, EXEC, EXEC_MEMORY_LIMIT, SHOWN_FACTS
from forge.domain.blocks.check import ValuesCheck, check_names, check_values
from forge.domain.blocks.evaluate import blocks_in
from forge.domain.content import has_path
from forge.domain.definitions import (
    DEFAULT_MAX_SIZE,
    ENTRANT,
    Form,
    Part,
    TaskDefinition,
    form_problems,
)
from forge.domain.grading import Machine
from forge.domain.port_values import scalar_to_text, type_in_words
from forge.domain.primitives import PROGRAMS, Port
from forge.domain.program_manifest import EXEC_OWN_NAMES, PROGRAM_FILE, parse_program
from forge.domain.run_task.models import EntrantInput, ProgramValue, Run, RunsFile
from forge.domain.run_task.records import MOST_RUNS
from forge.domain.run_task.show_rules import (
    ShowNames,
    _compiled_later,
    canonical,
    holds,
    run_id_of,
    show_problems,
)
from forge.domain.run_task.task_helpers import (
    _described,
    _entrant_form,
    _read_manifest,
    _value_problem,
)
from forge.domain.run_workflow import (
    COLUMN_TYPES,
    InputManifest,
    Program,
    ResolvedReport,
    ResolvedStep,
    RunWorkflowCheck,
    TimeLimitOrder,
    WallLimit,
    value_ports,
)
from forge.domain.types import Type
from forge.domain.workflow_definition import (
    BadReference,
    RunInput,
    RunWorkflow,
    whole_reference,
)
from forge.domain.yaml_models import InvalidDefinition, Path, Problem, is_number, path_text


def manifest_inputs(checked: RunWorkflowCheck) -> set[str]:
    """Every workflow input wired into a manifest port, whose `program.yaml`
    the task's save reads.
    """
    return {
        program.manifest.input
        for step in checked.steps.values()
        for program in (step.program, *step.programs.values())
        if isinstance(program.manifest, InputManifest)
    }


class _Binder:
    def __init__(
        self,
        definition: TaskDefinition,
        workflow: RunWorkflow,
        checked: RunWorkflowCheck,
        paths: Collection[str],
        machine: Machine,
    ) -> None:
        self.task = definition
        self.workflow = workflow
        self.checked = checked
        self.paths = paths
        self.machine = machine
        self.problems: list[Problem] = []
        self.settings: dict[str, object] = {}
        self.entrant: dict[str, EntrantInput] = {}
        self.where: dict[str, Path] = {}
        """Where in the request each workflow input is filled."""
        self.repeated: dict[str, list[object]] = {}
        """Each input set for each run, with its values in the runs' order."""
        self.ids: dict[str, str] = {}

    def refuse(self, at: Path, message: str) -> None:
        self.problems.append(Problem(path=at, message=message))

    # 8.1: inputs

    def bind(self) -> None:
        declared = self.workflow.inputs
        for name, given in self.task.inputs.items():
            at: Path = ("inputs", name)
            wanted = declared.get(name)
            if wanted is None:
                self.refuse(
                    at, f"The workflow {self.task.workflow} has no input called {name}. Remove it."
                )
                continue
            self.where[name] = at
            form = _entrant_form(given)
            if isinstance(form, dict):
                self._entrant(at, name, wanted, form)
                continue
            if form is not None:
                self.refuse(
                    (*at, ENTRANT),
                    "Give the form details as settings, such as {entrant: {label: Your "
                    "solution}}, or write entrant alone.",
                )
                continue
            problem = _value_problem(wanted, given, self.paths)
            if problem is not None:
                self.refuse(at, problem)
            else:
                self.settings[name] = given
        self._per_run()
        for name, wanted in declared.items():
            if name not in self.where and not wanted.optional:
                self.refuse(
                    ("inputs", name),
                    f"Give this input {_described(wanted.type)}, make it the entrant's with "
                    f"{name}: entrant, or give it in each run.",
                )
        if not self.entrant and not self.problems:
            self.refuse(
                ("inputs",),
                "No input is the entrant's, so there is nothing to submit. Make one the "
                "entrant's, such as code: entrant.",
            )

    def _entrant(
        self,
        at: Path,
        name: str,
        wanted: RunInput,
        form: Mapping[str, Any],
    ) -> None:
        problems = form_problems(form, wanted.type.value, wanted.options)
        for path, message in problems:
            self.refuse((*at, ENTRANT, *path), message)
        details = Form() if problems else Form.model_validate(form)
        parts = details.parts or []
        # A form refused still counts its parts, so the runs are checked against them.
        given = form.get("parts")
        count = len(given) if problems and isinstance(given, list) else len(parts)
        self.entrant[name] = EntrantInput(
            name,
            wanted.type,
            wanted.options,
            details,
            count or None,
            _part_details(details) if parts else None,
        )

    def _per_run(self) -> None:
        """Each input set for each run: a task's value per run, checked as
        `inputs` checks it, or the number of the entrant's part it runs."""
        declared = self.workflow.inputs
        rows = self.task.runs
        for name in self.task.columns:
            first = next(index for index, row in enumerate(rows) if name in row)
            at: Path = ("runs", first, name)
            wanted = declared.get(name)
            if wanted is None:
                self.refuse(at, f"The workflow {self.task.workflow} has no input called {name}.")
                continue
            entrant = self.entrant.get(name)
            if entrant is not None:
                self._parts_run(name, entrant)
                continue
            if name in self.where:
                self.refuse(
                    at,
                    f"{name} is already filled at {path_text(self.where[name])}, and each "
                    "input is filled once: in inputs, or in each run.",
                )
                continue
            self.where[name] = at
            values = [row.get(name) for row in rows]
            for index, value in enumerate(values):
                problem = _value_problem(wanted, value, self.paths)
                if problem is not None:
                    self.refuse(("runs", index, name), problem)
            self.repeated[name] = values
        for name, entrant in self.entrant.items():
            if entrant.parts and name not in self.task.columns:
                self.refuse(
                    ("inputs", name, ENTRANT, "parts"),
                    f"No run takes a part of {name}. Give each run the part it takes, such as "
                    f"{name}: 1.",
                )

    def _parts_run(self, name: str, entrant: EntrantInput) -> None:
        """Each run's part of the entrant input `name`, a number from 1,
        and every part taken by some run."""
        if not entrant.parts:
            first = next(index for index, row in enumerate(self.task.runs) if name in row)
            self.refuse(
                ("runs", first, name),
                f"{name} is the entrant's and given once, so no run names it. List its parts "
                "under its form to give it in parts.",
            )
            return
        run: set[int] = set()
        refused = False
        for index, row in enumerate(self.task.runs):
            value = row.get(name)
            if _part_number(value, entrant.parts):
                assert isinstance(value, int)
                run.add(value)
            else:
                refused = True
                self.refuse(
                    ("runs", index, name),
                    f"Give the number of one of {name}'s parts, 1 to {entrant.parts}.",
                )
        for number in range(1, entrant.parts + 1):
            if number not in run and not refused:
                self.refuse(
                    ("inputs", name, ENTRANT, "parts", number - 1),
                    f"No run takes part {number} of {name}. Give it a run, or remove it.",
                )

    # 8.2: the runs

    def make_runs(self) -> list[Run]:
        """One run per entry of `runs`, in their order, or one run of an empty
        key for a task that lists none, each with its id, a hash of its key;
        none while an entry is refused."""
        if self.problems:
            return []
        rows = self.task.runs
        if len(rows) > MOST_RUNS:
            self.refuse(
                ("runs",),
                f"These are {len(rows)} runs, and a task can have at most {MOST_RUNS}. Give "
                "fewer runs.",
            )
            return []
        # In the workflow's order, as the request reads back from grade.yml.
        columns = [name for name in self.workflow.inputs if name in self.task.columns]
        seen: dict[str, int] = {}
        runs: list[Run] = []
        for index, row in enumerate(rows or [{}]):
            key = {name: Part(row[name]) if name in self.entrant else row[name] for name in columns}
            text = canonical(key)
            if text in seen:
                self.refuse(
                    ("runs", index),
                    f"This run is the same as run {seen[text] + 1}, so the two would share a "
                    "key. List each run once.",
                )
            seen.setdefault(text, index)
            runs.append(Run(run_id_of(text), key, False))
        if self.problems:
            return []
        self.ids = {run.canonical: run.id for run in runs}
        return runs

    # 9.1: groups

    def groups(self, runs: Sequence[Run]) -> dict[str, tuple[str, ...]]:
        found: dict[str, tuple[str, ...]] = {ALL: tuple(run.id for run in runs)}
        scoring = self.task.scoring
        for name, picks in scoring.groups.items():
            at: Path = ("scoring", "groups", name)
            if not picks:
                self.refuse(
                    at,
                    "Pick the group's runs by at least one input set for each run, such as "
                    "input: [1.in].",
                )
                continue
            wanted: dict[str, list[object]] = {}
            for key, given in picks.items():
                values = given if isinstance(given, list) else [given]
                problem = self._pick_problem(key, values)
                if problem is not None:
                    self.refuse((*at, key), problem)
                    continue
                wanted[key] = values
            if len(wanted) != len(picks):
                continue
            held = tuple(run.id for run in runs if holds(wanted, run.key))
            if not held and runs:
                self.refuse(at, "This group holds no run: no run has all of these values.")
            found[name] = held
        return found

    def _pick_problem(self, key: str, values: list[object]) -> str | None:
        entrant = self.entrant.get(key)
        if entrant is not None:
            if not entrant.parts:
                return f"{key} is the entrant's and given once, so it picks no runs."
            if not values or not all(_part_number(each, entrant.parts) for each in values):
                return f"Pick by the number of one of {key}'s parts, 1 to {entrant.parts}."
            return None
        if key not in self.repeated:
            if key in self.workflow.inputs:
                return (
                    f"{key} is not set for each run, so every run has the same {key}, and "
                    "it picks nothing. Pick by an input set for each run."
                )
            return f"No run gives an input called {key}."
        if not values:
            return "Give at least one value."
        for value in values:
            if value is None or isinstance(value, list | dict):
                return "Give each value as text, a number or true or false."
        return None

    # 9.2 and 9.5: names and values

    def scoring(self, runs: Sequence[Run], manifests: Mapping[str, bytes]) -> ValuesCheck:
        scoring = self.task.scoring
        for path, message in check_names(scoring.groups, scoring.values):
            self.refuse(("scoring", *path), message)
        columns, texts, words = self._columns(manifests)
        found = check_values(
            scoring.values,
            groups=[*scoring.groups],
            columns=columns,
            keys=self.repeated,
            texts=texts,
            words=words,
        )
        for path, message in found.problems:
            self.refuse(("scoring", *path), message)
        return found

    def _columns(
        self, manifests: Mapping[str, bytes]
    ) -> tuple[dict[str, str | None], set[str], dict[str, tuple[str, ...]]]:
        """Each column of a run, none for a number a fold may read and the
        reason for any other; the columns that are text a formula may read:
        the text of an input set for each run, and an outcome, read as its
        word; and each outcome column's words. A step's text output is shown
        with the run and is not among them.
        """
        columns: dict[str, str | None] = {}
        texts: set[str] = set()
        words: dict[str, tuple[str, ...]] = {}
        for name in [*self.repeated, *(name for name, each in self.entrant.items() if each.parts)]:
            kind = self.workflow.inputs[name].type
            if kind is Type.NUMBER:
                columns[name] = None
            elif kind is Type.TEXT:
                columns[name] = f"{name} is text, and this reads a number."
                texts.add(name)
            else:
                columns[name] = f"{name} is {type_in_words(kind)}, and blocks read numbers only."
        for name, report in self.checked.reports.items():
            port = report.port or self._deferred_port(report, manifests)
            if port is not None and port.type not in COLUMN_TYPES:
                continue
            if port is None or port.type is Type.NUMBER:
                columns[name] = None
            elif port.type is Type.OUTCOME:
                columns[name] = f"{name} is an outcome, a word, and this reads a number."
                texts.add(name)
                words[name] = tuple(port.outcomes or ())
            else:
                columns[name] = (
                    f"{name} is text, shown with its run, and a formula reads only the text "
                    "of an input set for each run, or an outcome's word."
                )
        return columns, texts, words

    def _deferred_port(self, report: ResolvedReport, manifests: Mapping[str, bytes]) -> Port | None:
        """The type a value of a manifest the task gives has, in the first
        file the task fills it with that reads and declares it; two files that
        disagree are refused at `manifest_types`.
        """
        program = report.made_by
        if program is None or not isinstance(program.manifest, InputManifest):
            return None
        found: dict[str, tuple[str, Port]] = {}
        for path in self._filled_with(program.manifest.input):
            read = _read_manifest(path, manifests, program)
            if read is not None and report.output in read.values:
                value = read.values[report.output]
                port = Port.model_validate({"type": value.type, "outcomes": value.outcomes})
                found.setdefault(value.type, (path, port))
        if not found:
            return None
        return min(found.values(), key=lambda each: each[0])[1]

    def programs(
        self,
        groups: Mapping[str, tuple[str, ...]],
        manifests: Mapping[str, bytes],
        values: ValuesCheck,
    ) -> dict[str, ProgramValue]:
        """Each value's `exec` program, its blocks checked (`values`): its
        folder one of the task's, holding a `program.yaml` that declares
        one value, a number that is never left out, with which way is
        better; and its group holding runs. A value whose blocks were
        refused is left out, so each mistake is said once.
        """
        scoring = self.task.scoring
        refused = {path[1] for path, _ in values.problems if len(path) > 1 and path[0] == "values"}
        found: dict[str, ProgramValue] = {}
        for name, tree in scoring.values.items():
            nodes = blocks_in(tree, EXEC)
            if name in refused or len(nodes) != 1:
                continue
            node = nodes[0]
            at: Path = ("scoring", "values", name)
            folder, language, over = node.get("program"), node.get("language"), node.get("over")
            group = over.get("runs") if isinstance(over, dict) else None
            if not (
                isinstance(folder, str) and isinstance(language, str) and isinstance(group, str)
            ):
                continue
            if not groups.get(group):
                self.refuse(
                    (*at, "over"),
                    f"{group} holds no runs, so the program would have none to read.",
                )
                continue
            if not has_path(self.paths, folder):
                self.refuse((*at, "program"), f"{folder} is not a folder of the task.")
                continue
            path = f"{folder}{PROGRAM_FILE}"
            text = manifests.get(path)
            if text is None:
                self.refuse(
                    (*at, "program"),
                    f"{folder} holds no {PROGRAM_FILE}, which declares the one number the "
                    "program writes.",
                )
                continue
            try:
                read = parse_program(text, path, own_names=EXEC_OWN_NAMES)
            except InvalidDefinition as invalid:
                self.refuse((*at, "program"), f"{path} does not read: {invalid.detail}")
                continue
            if len(read.values) != 1:
                self.refuse(
                    (*at, "program"),
                    f"{path} declares {len(read.values)} values, and a value's program "
                    "writes one number, the value's.",
                )
                continue
            [(report, declared)] = read.values.items()
            if declared.type != "number" or declared.optional or declared.better is None:
                self.refuse(
                    (*at, "program"),
                    f"{path} declares {report} as {declared.type}"
                    f"{', optional' if declared.optional else ''}"
                    f"{'' if declared.better is not None else ', with no better'}. A value's "
                    "program writes one number, never left out, saying which way is better.",
                )
                continue
            time_limit, memory_limit = node.get("time_limit"), node.get("memory_limit")
            if not is_number(time_limit):
                time_limit = None
            if not is_number(memory_limit):
                memory_limit = EXEC_MEMORY_LIMIT
            assert isinstance(time_limit, int | Decimal | None)
            assert isinstance(memory_limit, int | Decimal)
            found[name] = ProgramValue(
                name, folder, language, group, time_limit, memory_limit, report, declared.better
            )
        return found

    # 9.4: show

    def show(self, manifests: Mapping[str, bytes]) -> None:
        scoring = self.task.scoring
        for at, message in show_problems(scoring.show, self.show_names(manifests)):
            self.refuse(("scoring", "show", *at), message)
        for moment, shown in scoring.show.moments().items():
            for index, name in enumerate(shown.outputs):
                if name in SHOWN_FACTS:
                    problem = _compiled_later(moment, scoring, self.repeated)
                    if problem is not None:
                        self.refuse(("scoring", "show", moment, "outputs", index), problem)

    def show_names(self, manifests: Mapping[str, bytes]) -> ShowNames:
        """What the task's `show` may name, as the task binds its workflow."""
        outputs: dict[str, bool | None] = {}
        for name, report in self.checked.reports.items():
            port = report.port or self._deferred_port(report, manifests)
            outputs[name] = None if port is None else port.type in COLUMN_TYPES
        scoring = self.task.scoring
        return ShowNames(
            values=frozenset(scoring.values),
            groups=frozenset(scoring.groups),
            settings=frozenset(self.settings),
            entrant=frozenset(self.entrant),
            columns=frozenset(self.repeated),
            outputs=outputs,
        )

    # 8.1, kept: limits, manifests

    def limits(self, runs: Sequence[Run]) -> None:
        for name, uses in self.checked.uses.items():
            at = self.where.get(name)
            if at is None:
                continue
            if name in self.entrant and any(use.raises_limit for use in uses):
                self.refuse(
                    at, "This value raises a limit, so the task must give it, not the entrant."
                )
        if self.problems:
            return
        for order in self.checked.time_limits:
            self._time_order(order, runs)
        for step in self.workflow.steps:
            resolved = self.checked.steps.get(step.id)
            if resolved is not None:
                self._fit(resolved, step.with_, runs)

    def _time_order(self, order: TimeLimitOrder, runs: Sequence[Run]) -> None:
        for run in runs:
            first, second = (
                self._wall(order.longer_limit, run),
                self._wall(order.shorter_limit, run),
            )
            if first is None or second is None or first[0] > second[0]:
                continue
            blamed = next((origin for origin in (first[1], second[1]) if origin is not None), None)
            at = self.where.get(blamed, ("inputs",)) if blamed is not None else ("inputs",)
            self.refuse(
                at,
                f"{order.longer} is given a manifest, so it judges, and needs a longer wall "
                f"time limit than {order.shorter}: {scalar_to_text(first[0])} seconds is not "
                "more than "
                f"{scalar_to_text(second[0])}. A wall time limit left out is twice the CPU "
                f"limit and a second, and {order.shorter}'s should run out first.",
            )
            return

    def _wall(self, limit: WallLimit, run: Run) -> tuple[int | Decimal, str | None] | None:
        """The wall time limit `limit` is in `run`, and the input it comes
        from.
        """
        if isinstance(limit.limit, str):
            found = self._input_number(limit.limit, run)
        else:
            found = limit.limit, None
        return None if found is None else (limit.seconds(found[0]), found[1])

    def _number(self, raw: object, run: Run) -> tuple[int | Decimal, str | None] | None:
        """A number a port is given in `run`, and the input it comes from;
        none when it is not a number known at the save.
        """
        if is_number(raw):
            assert isinstance(raw, int | Decimal)
            return raw, None
        if not isinstance(raw, str):
            return None
        try:
            found = whole_reference(raw)
        except BadReference:
            return None
        if found is None or found.kind != "inputs":
            return None
        return self._input_number(found.name, run)

    def _input_number(self, name: str, run: Run) -> tuple[int | Decimal, str | None] | None:
        value = run.key.get(name, self.settings.get(name))
        if not is_number(value):
            return None
        assert isinstance(value, int | Decimal)
        return value, name

    def _fit(self, step: ResolvedStep, given: Mapping[str, Any], runs: Sequence[Run]) -> None:
        declaration = step.declaration
        told: set[str] = set()
        for run in runs:
            numbers: dict[str, int | Decimal] = {}
            origins: list[tuple[str, int | Decimal]] = []
            for port, raw in given.items():
                found = self._number(raw, run) if port != PROGRAMS else None
                if found is not None:
                    numbers[port] = found[0]
                    if found[1] is not None:
                        origins.append((found[1], found[0]))
            programs: dict[str, dict[str, int | Decimal]] = {}
            inner = given.get(PROGRAMS)
            if isinstance(inner, dict):
                for name, values in inner.items():
                    if not isinstance(values, dict):
                        continue
                    for port, raw in values.items():
                        found = self._number(raw, run)
                        if found is not None:
                            programs.setdefault(str(name), {})[port] = found[0]
                            if found[1] is not None:
                                origins.append((found[1], found[0]))
            limits = declaration.item_limits(numbers, programs)
            for limit, most, unit in (
                ("memory_mb", self.machine.memory_mb, "MB of memory"),
                ("gpus", self.machine.gpus, "GPUs"),
            ):
                wanted = limits[limit]
                if wanted <= most or limit in told:
                    continue
                told.add(limit)
                said = (
                    f"the step {step.id} needs {wanted} {unit}, but no machine this task may "
                    f"run on has more than {most}."
                )
                if origins:
                    name, value = max(origins, key=lambda origin: origin[1])
                    self.refuse(self.where[name], f"With {name} at {scalar_to_text(value)}, {said}")
                else:
                    self.refuse(("workflow",), f"As {self.task.workflow} sets it, {said}")

    def manifests(self, runs: Sequence[Run], manifests: Mapping[str, bytes]) -> None:
        """A manifest the task gives: never the entrant's, each file there
        and reading, and each value the workflow reads of it declared, of
        a type its port takes.
        """
        entrant = sorted(manifest_inputs(self.checked) & set(self.entrant))
        for name in entrant:
            self.refuse(
                self.where[name],
                f"{name} is a program's manifest, which the save reads to check what reads "
                "its values, so the task must give it, not the entrant.",
            )
        if entrant:
            return
        for deferred in self.checked.deferred:
            step = self.checked.steps.get(deferred.step)
            if step is None:
                continue
            program = step.programs.get(deferred.program) if deferred.program else step.program
            if program is None or not isinstance(program.manifest, InputManifest):
                continue
            name = program.manifest.input
            for path in self._filled_with(name):
                read = _read_manifest(path, manifests, program)
                at = self.where.get(name, ("inputs", name))
                if read is None:
                    self._unread(at, path, manifests, program)
                    continue
                value = read.values.get(deferred.value)
                if value is None:
                    self.refuse(
                        at,
                        f"{path} declares no {deferred.value}, which the workflow reads at "
                        f"{path_text(deferred.path)}.",
                    )
                    continue
                optional = value.optional or deferred.program is not None
                if deferred.port is None:
                    if deferred.unit and value.type != "number":
                        self.refuse(
                            at,
                            f"{path} declares {deferred.value} as "
                            f"{type_in_words(Type(value.type))}, and the workflow gives it a "
                            f"unit at {path_text(deferred.path)}, which only a number takes.",
                        )
                    continue
                wanted = deferred.port.type
                options = deferred.port.options or ()
                extra = sorted(set(value.outcomes or ()) - set(options))
                if wanted is Type.ENUM and value.type != "outcome":
                    self.refuse(
                        at,
                        f"{path} declares {deferred.value} as {type_in_words(Type(value.type))}, "
                        f"and the workflow gives it at {path_text(deferred.path)} to a port "
                        f"that takes one of {', '.join(options)}, which only an outcome can be.",
                    )
                elif wanted is Type.ENUM and extra:
                    self.refuse(
                        at,
                        f"{path} lets {deferred.value} be {', '.join(extra)}, and the workflow "
                        f"gives it at {path_text(deferred.path)} to a port that takes one of "
                        f"{', '.join(options)}.",
                    )
                elif wanted is not Type.ENUM and (
                    value.type == "outcome" or (wanted is Type.NUMBER and value.type != "number")
                ):
                    self.refuse(
                        at,
                        f"{path} declares {deferred.value} as {type_in_words(Type(value.type))}, "
                        f"and the workflow gives it at {path_text(deferred.path)} to a port "
                        f"that takes {type_in_words(wanted)}.",
                    )
                elif optional and not deferred.port.optional:
                    self.refuse(
                        at,
                        f"{path} declares {deferred.value} as optional, so it may be missing, "
                        f"and the workflow gives it at {path_text(deferred.path)} to a port that "
                        "must have it.",
                    )

    def manifest_types(self, manifests: Mapping[str, bytes]) -> None:
        """Every value of the files the task fills one manifest with has one
        type in all of them, whether or not the workflow reads it: the step
        declares each value once, as one output of every run.
        """
        for step in self.checked.steps.values():
            for program in [step.program, *step.programs.values()]:
                if not isinstance(program.manifest, InputManifest):
                    continue
                name = program.manifest.input
                writer = program.name or step.id
                types: dict[str, dict[str, str]] = {}
                bounds: dict[str, dict[tuple[str | None, object, object], str]] = {}
                words: dict[str, dict[tuple[tuple[str, str], ...], str]] = {}
                for path in self._filled_with(name):
                    read = _read_manifest(path, manifests, program)
                    for value, each in (read.values if read is not None else {}).items():
                        types.setdefault(value, {}).setdefault(each.type, path)
                        if each.type == "number":
                            bound = (each.better, each.at_least, each.at_most)
                            bounds.setdefault(value, {}).setdefault(bound, path)
                        if each.outcomes is not None:
                            listed = tuple(each.outcomes.items())
                            words.setdefault(value, {}).setdefault(listed, path)
                for value, seen in sorted(types.items()):
                    if len(seen) < 2:
                        continue
                    (one, first), (other, second) = sorted(seen.items(), key=lambda x: x[1])[:2]
                    self.refuse(
                        self.where.get(name, ("inputs", name)),
                        f"{first} declares {value} as {type_in_words(Type(one))} and {second} as "
                        f"{type_in_words(Type(other))}, but step {writer} writes {value} as one "
                        "output of every run. Give it one type in every file.",
                    )
                for value, seen_words in sorted(words.items()):
                    if len(seen_words) < 2:
                        continue
                    first, second = sorted(seen_words.values())[:2]
                    self.refuse(
                        self.where.get(name, ("inputs", name)),
                        f"{first} and {second} list other words or colours for {value}, but "
                        f"step {writer} writes {value} as one output of every run. Give it "
                        "the same outcomes in every file.",
                    )
                for value, seen_bounds in sorted(bounds.items()):
                    if len(seen_bounds) < 2:
                        continue
                    (one_bound, first), (other_bound, second) = sorted(
                        seen_bounds.items(), key=lambda entry: entry[1]
                    )[:2]

                    def in_words(bound: tuple[str | None, object, object]) -> str:
                        labels = ("better", "at least", "at most")
                        return (
                            ", ".join(
                                f"{label} {each}"
                                for label, each in zip(labels, bound, strict=True)
                                if each is not None
                            )
                            or "no bounds"
                        )

                    self.refuse(
                        self.where.get(name, ("inputs", name)),
                        f"{first} gives {value} the bounds {in_words(one_bound)}, and {second} "
                        f"gives it {in_words(other_bound)}, but step {writer} writes {value} as "
                        "one output of every run. Give it the same bounds in every file.",
                    )

    def manifest_outputs(self, manifests: Mapping[str, bytes]) -> dict[str, dict[str, Port]]:
        """Each step's outputs that a manifest the task gives declares, keyed
        as the step writes them, `<program>.<value>` for one of its
        programs: every value of every file the task fills the manifest
        with, of the one type `manifest_types` holds them to. A value is
        optional where the file says so or one of those files leaves it
        out, and every value of one of the step's programs, read however
        the program ended, as a manifest of the workflow's
        makes them (`run_workflow._outputs`); the step's own program's are
        not.
        """
        found: dict[str, dict[str, Port]] = {}
        for step in self.checked.steps.values():
            for name, program in [(None, step.program), *step.programs.items()]:
                if not isinstance(program.manifest, InputManifest):
                    continue
                read = [
                    _read_manifest(path, manifests, program)
                    for path in self._filled_with(program.manifest.input)
                ]
                files = [each for each in read if each is not None]
                for each in files:
                    ports = value_ports(each, every_optional=name is not None)
                    for value, port in ports.items():
                        if not all(value in other.values for other in files):
                            port = port.model_copy(update={"optional": True})
                        key = f"{name}.{value}" if name is not None else value
                        found.setdefault(step.id, {}).setdefault(key, port)
        return found

    def _unread(
        self, at: Path, path: str, manifests: Mapping[str, bytes], program: Program
    ) -> None:
        text = manifests.get(path)
        if text is None:
            self.refuse(at, f"{path} is not a file of the task, so its manifest cannot be read.")
            return
        assert program.manifest is not None
        try:
            parse_program(text, path, own_names=program.manifest.own_names)
        except InvalidDefinition as invalid:
            for problem in invalid.errors:
                where = f", at {path_text(problem['path'])}" if problem["path"] else ""
                self.refuse(at, f"{path}{where}: {problem['message']}")

    def _filled_with(self, name: str) -> list[str]:
        """The task files an input is filled with, once or in each run."""
        value = self.settings.get(name)
        if isinstance(value, str):
            return [value]
        return sorted({each for each in self.repeated.get(name, []) if isinstance(each, str)})

    # #504: what the entrant could set

    def self_reported(self) -> dict[str, frozenset[str]]:
        """Each column the entrant could set, with the entrant inputs that
        let them."""
        entrant = frozenset(self.entrant)
        marks: dict[str, frozenset[str]] = {}
        for name, report in self.checked.reports.items():
            if reached := report.self_reported_by & entrant:
                marks[name] = reached
        for name, each in self.entrant.items():
            # A number given in parts is a column of its own, which the
            # entrant sets outright.
            if each.parts and each.type is Type.NUMBER:
                marks[name] = frozenset({name})
        return marks

    def shared_box(self) -> bool:
        """Whether the entrant's code runs in the same box as a program
        given the organiser's manifest, such as a harness."""
        entrant = frozenset(self.entrant)
        return any(
            program.manifest is not None and bool(program.controlled_by & entrant)
            for step in self.checked.steps.values()
            for program in (step.program, *step.programs.values())
        )

    # 8.1, kept: the entrant's inputs once anyone has submitted

    def entrant_kept(self, previous: RunsFile) -> None:
        now = {name: (each.type, each.parts) for name, each in self.entrant.items()}
        for name in sorted(previous.entrant.keys() | now.keys()):
            then, given = previous.entrant.get(name), now.get(name)
            if then == given:
                continue
            at = self.where.get(name, ("inputs",))
            if then is None:
                said = f"{name} was not the entrant's"
            elif given is None:
                said = f"{name} was the entrant's"
            elif then[0] != given[0]:
                said = f"{name} was {type_in_words(then[0])}"
            else:
                said = (
                    f"{name} was given once"
                    if then[1] is None
                    else f"{name} was given in {then[1]} parts"
                )
                if given[1] is not None and then[1] is not None:
                    continue  # more or fewer parts keeps each part's layout
            self.refuse(
                at,
                f"{said}, and entrants have submitted, so which inputs are theirs, and of what "
                "type, cannot change.",
            )


def _part_details(form: Form) -> tuple[tuple[str | None, int], ...] | None:
    """Each part's title and largest size, the input's own when the part
    gives none, or none when no part gives either."""
    parts = form.parts or []
    if all(part.title is None and part.max_size is None for part in parts):
        return None
    default = form.max_size if form.max_size is not None else DEFAULT_MAX_SIZE
    return tuple(
        (part.title, part.max_size if part.max_size is not None else default) for part in parts
    )


def _part_number(value: object, parts: int) -> bool:
    """Whether `value` is the number of one of `parts` parts."""
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= parts

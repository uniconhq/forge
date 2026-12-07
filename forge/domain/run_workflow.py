"""A run workflow checked against the primitives its steps use, as making a
version of it checks it (SIMPLER-CORE.md 7, TASK-FORMAT.md 1.3's typing),
and what the check learns that a task's save and the planner read after it.

Every step uses a contract 6 primitive. Each port is given a value of its
type under the two widenings, and the ports of these shapes take their own:

- a port that takes several values (`many`), a list of one or more;
- a `named_files` port, a mapping of names to files or folders, each name a
  file name (no leading `.`, no `/`);
- a `programs` port, a mapping of one to eight program names to each
  program's ports, typed against what the port declares;
- a `links` port, a list of `"<from> -> <to>"` between programs given, none
  to itself and none twice.

`${{ workflow.<path> }}` is a file of the workflow at the commit the version
names, or a folder when it ends in `/`; it must be there, and be what the
port takes. A step whose primitive has `outputs_from: manifest` gives the
values of the `program.yaml` on its `manifest` port as outputs too, and
under `outputs_from: programs` each program's outputs and values are
`<name>.<output>`; a program's values there may be missing, since they
are read however it ended. A step's `outcome` is forge's own, how it reads
the step's ending, so neither a later step nor a workflow output reads it:
they read `ended`. A manifest that is a file of the workflow is read here,
with the names the primitive keeps for itself refused; one from an input is
known only once a task fills that input with one of its files, so what
reads it is recorded (`Deferred`) for the task's save; one from a step is
never known at a save, and is refused.

What a number means comes from the declaration or the manifest that made
it, so a report gives it on unchanged (`ResolvedReport.meaning`). Which
inputs are the entrant's is the task's, so for each program a step runs, the
check records which workflow inputs reach its `runs: true` ports, directly
or through any port of an earlier step (`Program.controlled_by`), program by
program inside a programs port, so the entrant's code reaching one program
does not mark another's reports. A task's save marks a report
self-reported when an entrant input is among them. It
also compares what this check could not: a manifest program's wall time
limit against each program's given no manifest, when one is an input
(`TimeLimitOrder`), and every input that raises a limit (`InputUse`).
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from forge.domain.content import has_path
from forge.domain.meanings import ReportMeaning
from forge.domain.port_values import (
    Kind,
    Refused,
    check_value_fits_port,
    literal_or_reference,
    scalar_to_text,
    type_in_words,
)
from forge.domain.primitives import (
    FILE_NAME,
    LINK,
    MANIFEST,
    MAX_LINKS,
    MAX_PROGRAMS,
    PROGRAM_NAME,
    PROGRAMS,
    WALL_CLOCK,
    DefaultFrom,
    FromInput,
    FromMax,
    FromSum,
    Port,
    PrimitiveDeclaration,
)
from forge.domain.program_manifest import (
    EXEC_OWN_NAMES,
    PROGRAMS_OWN_NAMES,
    TOO_LARGE,
    ProgramManifest,
    parse_program,
)
from forge.domain.types import Type
from forge.domain.workflow_definition import (
    BadReference,
    Reference,
    RunOutput,
    RunWorkflow,
    whole_reference,
)
from forge.domain.yaml_models import (
    InvalidDefinition,
    Path,
    Problem,
    already_listed,
    is_number,
    path_text,
)

WALL_TIME_LIMIT = "wall_time_limit"
OUTCOME = "outcome"
"""The output whose word forge reads as how an item ended."""
WALL_LEFT_OUT = "a wall time limit left out is twice the CPU limit and a second"
MANIFEST_FROM_STEP = (
    "A manifest must be known when the workflow or the task is saved, and a step's output "
    "is known only when it runs. Give a file of the workflow, such as "
    "${{ workflow.checker/program.yaml }}, or an input the task fills with one of its files."
)


@dataclass(frozen=True, slots=True)
class WorkflowFiles:
    """The files of a workflow at the commit a version names: every path,
    and the content of each one wired into a manifest port
    (`manifest_paths`), but those over `MAX_MANIFEST`, which are `oversized`
    and never read; the size in bytes of each the forge gave one for,
    an upload's its pointer's; and each one's git blob id.
    """

    paths: frozenset[str]
    manifests: Mapping[str, bytes] = field(default_factory=dict)
    oversized: frozenset[str] = frozenset()
    sizes: Mapping[str, int] = field(default_factory=dict)
    tokens: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkflowManifest:
    """A `program.yaml` on a manifest port that is a file of the workflow,
    at `path`, which the check reads: `program`, none when it does not read.
    `own_names` are what no value of it may be called: the primitive's own
    outputs.
    """

    path: str
    program: ProgramManifest | None
    own_names: frozenset[str]

    @property
    def source(self) -> str:
        return self.path


@dataclass(frozen=True, slots=True)
class InputManifest:
    """A `program.yaml` on a manifest port given by the workflow input
    `input`, which the task's save reads once the task fills it with one of
    its files. `own_names` as for a `WorkflowManifest`.
    """

    input: str
    own_names: frozenset[str]

    @property
    def source(self) -> str:
        return self.input


Manifest = WorkflowManifest | InputManifest


@dataclass(frozen=True, slots=True)
class Program:
    """What a step runs: the step's own program, `name` none, or one
    program of its programs port. `controlled_by` holds the workflow inputs
    that reach its `runs: true` ports, directly or through earlier steps;
    and `manifest` is its `program.yaml`, if it is given one.
    """

    name: str | None
    controlled_by: frozenset[str]
    manifest: Manifest | None


@dataclass(frozen=True, slots=True)
class ResolvedStep:
    """A step as the check resolved it: its declaration, every output a
    later step or a report may read, a manifest's values among them once
    read, keyed as a reference names them (`<program>.<output>` for one
    program), its own program and each program of its programs port.
    """

    id: str
    use: str
    declaration: PrimitiveDeclaration
    outputs: Mapping[str, Port]
    program: Program
    programs: Mapping[str, Program]


@dataclass(frozen=True, slots=True)
class ResolvedOutput:
    """An output of a workflow, resolved as the step and output it reads, the
    program when it is one program's output, the port, none while that output
    is a value of a manifest the task gives, and the title and unit the
    workflow gave it. A file is an output a box may give and is not a column.
    """

    name: str
    step: str
    program: str | None
    output: str
    port: Port | None
    title: str | None = None
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedReport:
    """A report as the check resolved it: the step and output it reads, with
    the program it is one program's output of, the output's port, none
    while it is a value of a manifest the task gives, the report's title
    and unit, and `made_by`, the program whose manifest declares it, none
    for an output the primitive measured.
    """

    name: str
    step: str
    program: str | None
    output: str
    port: Port | None
    title: str | None
    unit: str | None
    made_by: Program | None

    @property
    def self_reported_by(self) -> frozenset[str]:
        """The workflow inputs whose being the entrant's makes the report
        self-reported (#504): those that reach the program that wrote it.
        """
        return self.made_by.controlled_by if self.made_by is not None else frozenset()

    def meaning(self, use: str) -> ReportMeaning | None:
        """What the report means, the number's better and bounds from the
        file that made it, `use` the step's primitive; none while it is not
        known.
        """
        if self.port is None:
            return None
        manifest = self.made_by.manifest if self.made_by is not None else None
        made_by = manifest.source if manifest is not None else None
        return ReportMeaning(
            self.name,
            made_by or use,
            self.title,
            self.unit if self.port.type is Type.NUMBER else None,
            self.port.better,
            self.port.at_least,
            self.port.at_most,
        )


@dataclass(frozen=True, slots=True)
class Deferred:
    """A reference to a value of a manifest the task gives, which only the
    task's save can check: where it is, the step and program, the value's
    name, the port it feeds, none for a report of the workflow's, and
    whether that report gives a unit.
    """

    path: Path
    step: str
    program: str | None
    value: str
    port: Port | None
    unit: bool = False


@dataclass(frozen=True, slots=True)
class InputUse:
    """One place a workflow input is given: its path, and whether the port
    raises a limit. A task's save reads these to refuse an entrant input
    that raises a limit.
    """

    path: Path
    raises_limit: bool


@dataclass(frozen=True, slots=True)
class WallLimit:
    """A program's wall time limit: `limit`, a number or the id of the
    input that gives it, and with `rule` the input the wall port's
    `default_from` reads, the wall limit following from it.
    """

    limit: int | Decimal | str
    rule: DefaultFrom | None

    def seconds(self, limit: int | Decimal) -> int | Decimal:
        """The wall time limit when `limit` is the number."""
        return limit if self.rule is None else limit * self.rule.scale + self.rule.add


@dataclass(frozen=True, slots=True)
class TimeLimitOrder:
    """A program given a manifest, `longer`, must have a longer wall time
    limit than `shorter`, another program of its step, so the other's wall
    clock runs out first when they wait on each other. Recorded where one
    of the two is an input, for the task's save to compare.
    """

    path: Path
    step: str
    longer: str
    longer_limit: WallLimit
    shorter: str
    shorter_limit: WallLimit


@dataclass(frozen=True, slots=True)
class RunWorkflowCheck:
    """Every problem a version of a run workflow is refused for, each at its
    path in the workflow request, and what a task's save and the planner read of
    it: each step and report resolved, every place an input is given, and
    what only a task can settle.
    """

    problems: list[Problem]
    steps: dict[str, ResolvedStep]
    reports: dict[str, ResolvedReport]
    uses: dict[str, list[InputUse]]
    deferred: list[Deferred]
    time_limits: list[TimeLimitOrder]
    outputs: dict[str, ResolvedOutput]


def manifest_paths(workflow: RunWorkflow) -> set[str]:
    """Every file of the workflow wired into a manifest port, a step's own
    or a program's, which the check reads.
    """
    found: set[str] = set()
    for step in workflow.steps:
        given = [step.with_.get(MANIFEST)]
        programs = step.with_.get(PROGRAMS)
        if isinstance(programs, dict):
            given.extend(each.get(MANIFEST) for each in programs.values() if isinstance(each, dict))
        for raw in given:
            try:
                reference = whole_reference(raw) if isinstance(raw, str) else None
            except BadReference:
                continue
            if reference is not None and reference.kind == "workflow":
                found.add(reference.name)
    return found


class _Box(Protocol):
    """A box's rewritten `with:`, structurally what a `BoxGiven` holds, so
    this module does not import the one that flattens a workflow. The
    attributes are read-only, as a frozen box's are."""

    @property
    def first(self) -> int: ...

    @property
    def inputs(self) -> Mapping[str, Port]: ...

    @property
    def given(self) -> Mapping[str, object]: ...


def check_run_workflow(
    workflow: RunWorkflow,
    primitives: Mapping[str, PrimitiveDeclaration],
    files: WorkflowFiles | None,
    *,
    inner_files: Mapping[int, WorkflowFiles] | None = None,
    boxes: Sequence[_Box] = (),
    flat: bool = False,
) -> RunWorkflowCheck:
    """What making a version of `workflow` finds, `primitives` holding the
    declaration of every `use:` that is a primitive, by the reference as
    text, and `files` the workflow's own at the version's commit. Without
    `files`, as a check of a text alone, a workflow's path is checked only
    for its form and its manifests are left unread.

    A workflow expanded into primitive steps passes `flat`, so a step id
    may be a path and `workflow@<k>` reads pin k from `inner_files`. `boxes`
    are checked against their inner inputs just before each one's first
    flat step. With none of these, the check is of the workflow as written.
    """
    checker = _Checker(workflow, primitives, files, inner_files or {}, flat)
    pending: dict[int, list[_Box]] = {}
    for box in boxes:
        pending.setdefault(box.first, []).append(box)
    for index, step in enumerate(workflow.steps):
        for held in pending.get(index, ()):
            checker.box(held)
        checker.step(("steps", index), step.id, str(step.use), step.with_)
    for name, entry in workflow.outputs.items():
        checker.output(name, entry)
    return RunWorkflowCheck(
        checker.problems,
        checker.steps,
        checker.reports,
        checker.uses,
        checker.deferred,
        checker.time_limits,
        checker.outputs,
    )


@dataclass(frozen=True, slots=True)
class _Pending:
    """An output that is a value of a manifest not read yet."""

    step: str
    program: str | None
    value: str


class _Checker:
    def __init__(
        self,
        workflow: RunWorkflow,
        primitives: Mapping[str, PrimitiveDeclaration],
        files: WorkflowFiles | None,
        inner_files: Mapping[int, WorkflowFiles],
        flat: bool,
    ) -> None:
        self.workflow = workflow
        self.primitives = primitives
        self.files = files
        self.inner_files = inner_files
        self.flat = flat
        self.problems: list[Problem] = []
        self.steps: dict[str, ResolvedStep] = {}
        self.reports: dict[str, ResolvedReport] = {}
        self.outputs: dict[str, ResolvedOutput] = {}
        self.uses: dict[str, list[InputUse]] = {}
        self.deferred: list[Deferred] = []
        self.time_limits: list[TimeLimitOrder] = []
        self.reached: dict[str, frozenset[str]] = {}
        """The workflow inputs that reach each step, through any port."""
        self.refused: set[str] = set()
        """The steps whose `use:` was refused, so a reference to one is
        not refused again.
        """

    def refuse(self, at: Path, message: str) -> None:
        if not message:
            return  # a reference to a step already refused at its `use:`
        self.problems.append(Problem(path=at, message=message))

    # Steps

    def box(self, box: _Box) -> None:
        """The box's `with:` against its inner inputs, each value as a step's
        port is checked. A key the inner workflow does not take, and a
        required one it was not given, were refused while flattening, so
        only the values it was given are read here.
        """
        at = ("steps", box.first, "with")
        for name, port in box.inputs.items():
            if name not in box.given:
                continue
            self._value((*at, name), box.given[name], port, False)

    def step(self, where: Path, step_id: str, use: str, given: Mapping[str, Any]) -> None:
        declaration = self.primitives.get(use)
        if declaration is None:
            self.refused.add(step_id)
            self.refuse(
                (*where, "use"),
                f"{use} is not a primitive Unicon knows. Check its owner, name and version.",
            )
            return
        resolved = declaration.for_step(tuple(given), use)
        if isinstance(resolved, str):
            self.refused.add(step_id)
            self.refuse((*where, "use"), resolved)
            return
        declaration = resolved
        at = (*where, "with")
        self._ports(at, use, declaration.inputs, given)
        raised = {
            source.input
            for sources in declaration.limits_from.values()
            for source in sources
            if isinstance(source, FromInput) and source.values is None
        }
        own_manifest: Manifest | None = None
        manifests: dict[str, Manifest | None] = {}
        given_programs: dict[str, Mapping[str, Any]] = {}
        links: tuple[Path, object] | None = None
        for name, raw in given.items():
            port = declaration.inputs.get(name)
            if port is None:
                continue
            if port.type is Type.PROGRAMS:
                over = {
                    source.program_input
                    for sources in declaration.limits_from.values()
                    for source in sources
                    if isinstance(source, FromSum | FromMax) and source.values is None
                }
                given_programs = self._programs((*at, name), use, port, raw, over, manifests)
            elif port.type is Type.LINKS:
                links = ((*at, name), raw)
            elif name == MANIFEST and declaration.outputs_from == "manifest":
                own_names = EXEC_OWN_NAMES | set(declaration.outputs)
                own_manifest = self._manifest((*at, name), raw, port, own_names)
            else:
                self._value((*at, name), raw, port, name in raised)
        programs_port = declaration.inputs.get(PROGRAMS)
        if links is not None:
            names = set(given_programs) if given_programs or PROGRAMS not in given else None
            self._links(*links, names)
        if programs_port is not None:
            self._time_limits((*at, PROGRAMS), step_id, programs_port, given_programs)
        self.reached[step_id] = frozenset(self._inputs_in(given.values()))
        runs = [raw for name, raw in given.items() if _runs(declaration.inputs.get(name))]
        program = Program(None, frozenset(self._inputs_in(runs)), own_manifest)
        programs: dict[str, Program] = {}
        for name, values in given_programs.items():
            inner = (programs_port.inputs or {}) if programs_port is not None else {}
            runs = [raw for key, raw in values.items() if _runs(inner.get(key))]
            programs[name] = Program(name, frozenset(self._inputs_in(runs)), manifests.get(name))
        self.steps[step_id] = ResolvedStep(
            step_id,
            use,
            declaration,
            self._outputs(declaration, program, programs),
            program,
            programs,
        )

    def _ports(
        self, at: Path, use: str, ports: Mapping[str, Port], given: Mapping[str, Any]
    ) -> None:
        from forge.domain.run_plan.records import EXEC_IMPLICIT

        # A program's settings are read as YAML wrote them, so a key may be a
        # number or nothing, which is no input's name and sorts with no text.
        for name in given:
            if name in EXEC_IMPLICIT:
                self.refuse((*at, name), "The task's lock supplies this input; leave it unwired.")
            if not isinstance(name, str):
                self.refuse((*at, str(name)), f"{name!r} is not an input's name. Remove it.")
        unknown = {name for name in given if isinstance(name, str)} - set(ports)
        for name in sorted(unknown):
            self.refuse((*at, name), f"{use} has no input called {name}. Remove it.")
        for name, port in ports.items():
            if name in EXEC_IMPLICIT:
                continue
            if not port.optional and name not in given:
                self.refuse((*at, name), f"{use} needs a value for its input {name}.")

    def _outputs(
        self, declaration: PrimitiveDeclaration, program: Program, programs: Mapping[str, Program]
    ) -> dict[str, Port]:
        outputs = dict(declaration.outputs)
        manifest = program.manifest
        if isinstance(manifest, WorkflowManifest) and manifest.program is not None:
            outputs.update(value_ports(manifest.program, every_optional=False))
        held = declaration.inputs.get(PROGRAMS)
        for name, each in programs.items():
            for output, port in ((held.outputs or {}) if held is not None else {}).items():
                outputs[f"{name}.{output}"] = port
            read = each.manifest.program if isinstance(each.manifest, WorkflowManifest) else None
            if read is not None:
                for value, port in value_ports(read, every_optional=True).items():
                    outputs[f"{name}.{value}"] = port
        return outputs

    def _value(self, at: Path, raw: object, port: Port, raises_limit: bool) -> None:
        if port.many:
            if not isinstance(raw, list) or not raw:
                self.refuse(
                    at,
                    "This takes several values, so give a list of one or more, such as "
                    '["${{ inputs.code }}"].',
                )
                return
            for index, each in enumerate(raw):
                self._one((*at, index), each, port, raises_limit)
            return
        self._one(at, raw, port, raises_limit)

    def _one(self, at: Path, raw: object, port: Port, raises_limit: bool) -> None:
        try:
            if port.type is Type.NAMED_FILES:
                self._named_files(at, raw, port)
            else:
                self._plain(at, raw, port, raises_limit)
        except Refused as refused:
            self.refuse(at, str(refused))

    def _plain(self, at: Path, raw: object, port: Port, raises_limit: bool) -> None:
        kind, given = self._raw_kind(raw)
        if isinstance(kind, _Pending):
            if raises_limit:
                raise Refused(
                    "This value raises a limit, so it must be known when the task is saved."
                )
            if port.type not in (Type.TEXT, Type.NUMBER, Type.ENUM):
                raise Refused(
                    f"This takes {type_in_words(port.type)}, and a manifest's value is a number, "
                    "text or an outcome."
                )
            self.deferred.append(Deferred(at, kind.step, kind.program, kind.value, port))
            return
        if raises_limit and kind.source == "step":
            raise Refused("This value raises a limit, so it must be known when the task is saved.")
        if kind.optional and not port.optional:
            if kind.source == "step":
                raise Refused(
                    "That output may be missing, so it can be given only to an optional port."
                )
            raise Refused("That input is optional, so it can be given only to an optional port.")
        check_value_fits_port(kind, port, raw)
        if given is not None:
            self.uses.setdefault(given, []).append(InputUse(at, raises_limit))

    def _raw_kind(self, raw: object) -> tuple[Kind | _Pending, str | None]:
        """What `raw` is, and the input it gives, if any."""
        read = literal_or_reference(raw, flat=self.flat)
        if isinstance(read, Kind):
            return read, None
        if read is None:
            return Kind(Type.TEXT), None
        return self._kind(read), read.name if read.kind == "inputs" else None

    def _kind(self, found: Reference) -> Kind | _Pending:
        match found.kind:
            case "inputs":
                declared = self.workflow.inputs.get(found.name)
                if declared is None:
                    raise Refused(f"The workflow has no input called {found.name}.")
                options = frozenset(declared.options) if declared.options else None
                return Kind(declared.type, options, "input", declared.optional)
            case "workflow":
                return self._workflow_file(found.name, found.pin)
        assert found.output is not None
        step, port, _ = self._output(found)
        if port is None:
            return _Pending(step.id, found.program, found.output)
        words = frozenset(port.outcomes) if port.outcomes else None
        return Kind(port.type, words, "step", port.optional)

    def _held(self, pin: int) -> WorkflowFiles | None:
        """The files of pin 0, the workflow being checked, or of pin k."""
        if pin == 0:
            return self.files
        return self.inner_files.get(pin)

    def _workflow_file(self, path: str, pin: int = 0) -> Kind:
        folder = path.endswith("/")
        files = self._held(pin)
        if pin != 0 and files is None:
            raise Refused(f"The workflow has no {'folder' if folder else 'file'} {path}.")
        if files is not None:
            if folder and not has_path(files.paths, path):
                raise Refused(f"The workflow has no folder {path}.")
            if not folder and path not in files.paths:
                if has_path(files.paths, f"{path}/"):
                    shown = f"workflow@{pin}.{path}/" if pin else f"workflow.{path}/"
                    raise Refused(
                        f"{path} is a folder of the workflow, not a file. A folder is written "
                        f"with a / at its end, ${{{{ {shown} }}}}, and given only "
                        "where a folder is taken."
                    )
                raise Refused(f"The workflow has no file {path}.")
        return Kind(Type.FOLDER if folder else Type.FILE, source="workflow")

    def _output(self, found: Reference) -> tuple[ResolvedStep, Port | None, Program | None]:
        """The step and the port of the output `found` reads, none for a
        value of a manifest not read yet, and the program whose manifest
        declares it, if any.
        """
        step_id, name, value, output = found.name, found.program, found.output, found.port
        assert value is not None and output is not None
        step = self.steps.get(step_id)
        if step_id in self.refused:
            raise Refused("")
        if step is None:
            raise Refused(f"There is no step called {step_id} before this one.")
        if name is None and output == OUTCOME:
            raise Refused(
                f"How {step_id} ended is read as ${{{{ steps.{step_id}.ended }}}}; its outcome "
                "is the platform's own."
            )
        if name is not None and not (step.programs or PROGRAMS in step.declaration.inputs):
            raise Refused(f"The step {step_id} has no output called {output}.")
        program = step.programs.get(name) if name is not None else step.program
        if name is not None and program is None:
            raise Refused(f"The step {step_id} runs no program called {name}.")
        port = step.outputs.get(output)
        manifest = program.manifest if program is not None else None
        read = manifest.program if isinstance(manifest, WorkflowManifest) else None
        if port is not None:
            declared = (
                read is not None and value in read.values and output not in step.declaration.outputs
            )
            return step, port, program if declared else None
        if manifest is not None and read is None and value not in manifest.own_names:
            return step, None, program
        if isinstance(manifest, WorkflowManifest):
            raise Refused(
                f"The step {step_id} has no output called {output}: neither {step.use} gives "
                f"it nor {manifest.path} declares it."
            )
        if name is not None:
            raise Refused(
                f"The step {step_id} has no output called {output}: {step.use} gives no "
                f"{value} of a program, and {name} is given no manifest that declares one."
            )
        raise Refused(f"The step {step_id} has no output called {output}.")

    # The ports only contract 6 has

    def _named_files(self, at: Path, raw: object, port: Port) -> None:
        if not isinstance(raw, dict):
            raise Refused(
                "Give the files as a mapping of the names the program sees them under to files "
                "or folders, such as input: ${{ inputs.input }}."
            )
        for name, value in raw.items():
            where = (*at, str(name))
            if not isinstance(name, str) or not FILE_NAME.fullmatch(name):
                self.refuse(
                    where,
                    f"{name!r} cannot be a file's name. Use at most 255 letters, digits, _, . "
                    "and -, not starting with a ., so never a path.",
                )
                continue
            try:
                self._named_file(where, value, port)
            except Refused as refused:
                self.refuse(where, str(refused))

    def _named_file(self, at: Path, value: object, port: Port) -> None:
        try:
            found = whole_reference(value, flat=self.flat) if isinstance(value, str) else None
        except BadReference as bad:
            raise Refused(str(bad)) from None
        if found is None:
            raise Refused(
                "Give each file or folder as a reference, such as ${{ inputs.input }}, "
                "${{ steps.<id>.<output> }} or ${{ workflow.<path> }}."
            )
        kind = self._kind(found)
        if isinstance(kind, _Pending):
            raise Refused(
                "A manifest's value is a number, text or an outcome, and a named file is a "
                "file or a folder."
            )
        if kind.type not in (Type.FILE, Type.FOLDER):
            raise Refused(f"A named file is a file or a folder, not {type_in_words(kind.type)}.")
        if kind.optional:
            raise Refused("That may be missing, and a named file must be there.")
        if found.kind == "inputs":
            self.uses.setdefault(found.name, []).append(InputUse(at, False))

    def _programs(
        self,
        at: Path,
        use: str,
        port: Port,
        raw: object,
        raised: set[str],
        manifests: dict[str, Manifest | None],
    ) -> dict[str, Mapping[str, Any]]:
        """Check a programs value; the programs that read, with their
        ports' values, each one's manifest put in `manifests`.
        """
        if not isinstance(raw, dict) or not raw:
            self.refuse(
                at,
                f"Give the programs as a mapping of names to each one's settings, one to "
                f"{MAX_PROGRAMS}, such as entrant: {{program: ${{{{ inputs.code }}}}}}.",
            )
            return {}
        if len(raw) > MAX_PROGRAMS:
            self.refuse(at, f"A step runs at most {MAX_PROGRAMS} programs. Run fewer.")
        inner = port.inputs or {}
        found: dict[str, Mapping[str, Any]] = {}
        for name, given in raw.items():
            where = (*at, str(name))
            if not isinstance(name, str) or not PROGRAM_NAME.fullmatch(name):
                self.refuse(
                    where,
                    f"{name!r} cannot be a program's name. Use at most 64 lower case letters, "
                    "digits and underscores (_), starting with a letter.",
                )
                continue
            if name == WALL_CLOCK:
                self.refuse(
                    where,
                    f"{WALL_CLOCK} is what Unicon says stopped a program that ran out of time "
                    "waiting. Call this program something else.",
                )
                continue
            if not isinstance(given, dict):
                self.refuse(
                    where,
                    f"Give the program's settings, such as program: "
                    f"${{{{ inputs.code }}}}. {use} takes {', '.join(inner)}.",
                )
                continue
            self._ports(where, use, inner, given)
            for key, value in given.items():
                inner_port = inner.get(key)
                if inner_port is None:
                    continue
                if key == MANIFEST:
                    own_names = PROGRAMS_OWN_NAMES | set(port.outputs or {})
                    manifests[name] = self._manifest((*where, key), value, inner_port, own_names)
                else:
                    self._value((*where, key), value, inner_port, key in raised)
            found[name] = given
        return found

    def _links(self, at: Path, raw: object, names: set[str] | None) -> list[tuple[str, str]]:
        """Check a links value against the programs given, `names`, or
        against nothing when the programs value did not read; the links
        that read, in order.
        """
        if not isinstance(raw, list):
            self.refuse(
                at, 'Give the links as a list, each "<from> -> <to>", such as "entrant -> judge".'
            )
            return []
        if len(raw) > MAX_LINKS:
            self.refuse(at, f"A step has at most {MAX_LINKS} links. Use fewer.")
        found: list[tuple[str, str]] = []
        for index, text in enumerate(raw):
            where = (*at, index)
            matched = LINK.fullmatch(text) if isinstance(text, str) else None
            if matched is None:
                self.refuse(
                    where,
                    'Write each link as "<from> -> <to>", two program names, such as '
                    '"entrant -> judge".',
                )
                continue
            writer, reader = matched.group(1), matched.group(2)
            missing = [name for name in (writer, reader) if names is not None and name not in names]
            if missing:
                self.refuse(where, f"{missing[0]} is not one of the step's programs.")
                continue
            if writer == reader:
                self.refuse(where, f"{writer} cannot be linked to itself.")
                continue
            if (writer, reader) in found:
                self.refuse(where, already_listed(text))
                continue
            found.append((writer, reader))
        return found

    def _manifest(
        self, at: Path, raw: object, port: Port, own_names: Iterable[str]
    ) -> Manifest | None:
        """Check what a manifest port is given, and read the manifest when it
        is a file of the workflow.
        """
        try:
            found = whole_reference(raw, flat=self.flat) if isinstance(raw, str) else None
        except BadReference:
            found = None
        if found is not None and found.kind == "steps":
            self.refuse(at, MANIFEST_FROM_STEP)
            return None
        before = len(self.problems)
        self._value(at, raw, port, False)
        if found is None or found.kind not in ("inputs", "workflow"):
            return None
        names = frozenset(own_names)
        if found.kind == "inputs":
            return InputManifest(found.name, names)
        if len(self.problems) > before:
            # One that is refused is left unread, so what reads its values
            # is not refused again for it.
            return WorkflowManifest(found.name, None, names)
        held = self._held(found.pin)
        if held is not None and found.name in held.oversized:
            self.refuse(at, f"{found.name}: {TOO_LARGE}")
            return WorkflowManifest(found.name, None, names)
        text = held.manifests.get(found.name) if held is not None else None
        if text is None:
            return WorkflowManifest(found.name, None, names)
        try:
            read = parse_program(text, found.name, own_names=names)
        except InvalidDefinition as invalid:
            for problem in invalid.errors:
                where = f", at {path_text(problem['path'])}" if problem["path"] else ""
                self.refuse(at, f"{found.name}{where}: {problem['message']}")
            return WorkflowManifest(found.name, None, names)
        return WorkflowManifest(found.name, read, names)

    def _time_limits(
        self, at: Path, step_id: str, port: Port, programs: Mapping[str, Mapping[str, Any]]
    ) -> None:
        """A program given a manifest needs a longer wall time limit than
        each program given none, refused where both are numbers and recorded
        where one is an input. Two programs given manifests are not
        compared, since neither can be the longer of the two.
        """
        inputs = port.inputs or {}
        wall = inputs.get(WALL_TIME_LIMIT)
        if wall is None or wall.default_from is None:
            return
        rule = wall.default_from
        default = inputs[rule.input].default
        for longer, given in programs.items():
            if MANIFEST not in given:
                continue
            for shorter, other in programs.items():
                if MANIFEST in other:
                    continue
                first, second = self._wall(given, rule, default), self._wall(other, rule, default)
                if first is None or second is None:
                    continue
                key = rule.input if first.rule is not None else WALL_TIME_LIMIT
                where = (*at, longer, key) if key in given else (*at, longer)
                if first == second and isinstance(first.limit, str):
                    self.refuse(
                        where,
                        f"{longer} is given a manifest, so it judges, and needs a longer wall "
                        f"time limit than {shorter}, which this gives the same input, "
                        f"{first.limit}: {WALL_LEFT_OUT}, and {shorter}'s should run out first.",
                    )
                elif isinstance(first.limit, str) or isinstance(second.limit, str):
                    self.time_limits.append(
                        TimeLimitOrder(where, step_id, longer, first, shorter, second)
                    )
                elif first.seconds(first.limit) <= second.seconds(second.limit):
                    self.refuse(
                        where,
                        f"{longer} is given a manifest, so it judges, and needs a longer wall "
                        f"time limit than {shorter}'s "
                        f"{scalar_to_text(second.seconds(second.limit))} seconds: "
                        f"{WALL_LEFT_OUT}, and {shorter}'s should run out first.",
                    )

    def _wall(
        self, given: Mapping[str, Any], rule: DefaultFrom, default: int | Decimal | None
    ) -> WallLimit | None:
        """A program's wall time limit, none when not known at the save:
        given, or following by `rule` from the input it reads, that input's
        `default` when it too is left out."""
        if WALL_TIME_LIMIT in given:
            wall = _limit(given[WALL_TIME_LIMIT], flat=self.flat)
            return None if wall is None else WallLimit(wall, None)
        base = _limit(given[rule.input], flat=self.flat) if rule.input in given else default
        return None if base is None else WallLimit(base, rule)

    def _inputs_in(self, values: Iterable[object]) -> set[str]:
        """The workflow inputs that reach `values`: each input they name,
        and each that reaches a step they read.
        """
        found: set[str] = set()
        for found_reference in _references_in(values, flat=self.flat):
            if found_reference.kind == "inputs":
                found.add(found_reference.name)
            elif found_reference.kind == "steps":
                found |= self.reached.get(found_reference.name, frozenset())
        return found

    # Outputs

    def output(self, name: str, entry: str | RunOutput) -> None:
        """One output, at `outputs.<name>`. A number or text is also a column
        of the run (`reports`); a file is only an output a box may give.
        """
        at = ("outputs", name)
        raw = entry if isinstance(entry, str) else entry.from_
        title = entry.title if isinstance(entry, RunOutput) else None
        unit = entry.unit if isinstance(entry, RunOutput) else None
        try:
            found = whole_reference(raw, flat=self.flat)
        except BadReference as bad:
            self.refuse(at, str(bad))
            return
        if found is None or found.kind != "steps" or found.output is None:
            self.refuse(at, _OUTPUT)
            return
        try:
            step, port, made_by = self._output(found)
        except Refused as refused:
            self.refuse(at, str(refused))
            return
        program, report = found.program, found.output
        if port is None:
            self.deferred.append(Deferred(at, step.id, program, report, None, unit is not None))
            pending = step.programs.get(program) if program is not None else step.program
            self.reports[name] = ResolvedReport(
                name, step.id, program, report, None, title, unit, pending
            )
            self.outputs[name] = ResolvedOutput(name, step.id, program, report, None, title, unit)
            return
        if unit is not None and port.type is not Type.NUMBER:
            self.refuse(
                (*at, "unit"),
                f"Only a number takes a unit, and {name} is {type_in_words(port.type)}. "
                "Remove the unit.",
            )
        if port.type in COLUMN_TYPES:
            self.reports[name] = ResolvedReport(
                name, step.id, program, report, port, title, unit, made_by
            )
        self.outputs[name] = ResolvedOutput(name, step.id, program, report, port, title, unit)


_OUTPUT = "An output names a step output of this workflow, such as ${{ steps.<id>.<output> }}."
COLUMN_TYPES = (Type.NUMBER, Type.TEXT, Type.OUTCOME)
"""The types of an output that is also a column of the run."""


def value_ports(manifest: ProgramManifest, *, every_optional: bool) -> dict[str, Port]:
    """Each value of `manifest` as the output it becomes; every one
    optional where it is read however the program ended.
    """
    return {
        name: Port.model_validate(
            {
                "type": value.type,
                "outcomes": value.outcomes,
                "optional": value.optional or every_optional,
                "better": value.better,
                "at_least": value.at_least,
                "at_most": value.at_most,
            }
        )
        for name, value in manifest.values.items()
    }


def _runs(port: Port | None) -> bool:
    return port is not None and port.runs is True


def _limit(raw: object, *, flat: bool = False) -> int | Decimal | str | None:
    """A time limit as a number, or as the id of the input that gives it."""
    if is_number(raw):
        assert isinstance(raw, int | Decimal)
        return raw
    try:
        found = whole_reference(raw, flat=flat) if isinstance(raw, str) else None
    except BadReference:
        return None
    return found.name if found is not None and found.kind == "inputs" else None


def _references_in(values: Iterable[object], *, flat: bool = False) -> list[Reference]:
    """Every reference that reads in `values`, inside mappings and lists
    too.
    """
    found: list[Reference] = []
    for value in values:
        if isinstance(value, str):
            try:
                whole = whole_reference(value, flat=flat)
            except BadReference:
                continue
            if whole is not None:
                found.append(whole)
        elif isinstance(value, dict):
            found.extend(_references_in(value.values(), flat=flat))
        elif isinstance(value, list):
            found.extend(_references_in(value, flat=flat))
    return found


__all__ = [
    "COLUMN_TYPES",
    "Deferred",
    "InputManifest",
    "InputUse",
    "Manifest",
    "Program",
    "ResolvedOutput",
    "ResolvedReport",
    "ResolvedStep",
    "RunWorkflowCheck",
    "TimeLimitOrder",
    "WallLimit",
    "WorkflowFiles",
    "WorkflowManifest",
    "check_run_workflow",
    "manifest_paths",
    "value_ports",
]

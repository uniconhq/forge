"""Working a task's values out (SIMPLER-CORE.md 9.2, 9.3 and 14, #511):
`evaluate` gives each value its `Outcome`, a number, missing or waiting,
with what it read, every number an exact fraction.

- A test is true when it isn't 0; the comparisons, `and`, `or` and `not`
  give 1 or 0; `if` reads only the branch it takes.
- Missing in, missing out, and dividing by zero is missing. `and` and `or`
  read every input, so a missing one makes them missing too. `otherwise`
  is the way round: it gives its second input when its first is missing,
  reading the second only then, and a first that waits waits (stage 5
  section 6, item 128).
- A fold reads a group's runs, its `of` and `where` once for each run
  through `{run: [<group>, <column>]}`. `weights` gives a run a weight by
  the value of one input set for each run, 1 when it names none; `sum` adds each run's
  `of` times its weight, and `count` adds the weights.
- A report is missing when its run has no number for it, as when its step
  didn't run. In a fold it counts as the fold's
  `missing` says when it says: `skip` leaves the run out, and a number
  counts as that number. Otherwise it counts as the column's worst bound:
  `at_least` when higher is better, `at_most` when lower is; a column with
  no bound on its worse side makes the fold missing. A key's number is
  never missing.
- A fold left with no runs is missing, but `count`, which is 0.
- **Waiting:** a run whose state is `system_error` waits for staff, and
  makes every fold over a group holding it waiting; a fact still to come,
  `compiled` before its compile has run, waits too. Waiting spreads
  through everything that reads it, ahead of missing, but an `if` branch
  not taken.

- **An entered mark** is the one entered for the value, missing until
  one is, or when it is outside the bounds the version gives.
- **A program's number** (`exec`) is the one the value's program reported
  from its group's runs, which it read. It waits while the program waits,
  for its grading to run it or for staff once it faulted, and when a run
  of its group waits; it is missing when no grading of it ran it.

- **A number past `MOST_BITS`,** in its numerator or its denominator, is
  missing, as dividing by zero is: values that square each other a few
  times would otherwise build numbers of millions of digits on every read.

What a value read is the ids of the runs its folds read, and the names of
the values and the facts, through the values it read too, and along the
branches it took only: not their contents.

The work is bounded as well as the trees (`check.MOST_NODES`) and their
number (`check.MOST_VALUES`). Each value is worked out once, in an order
found in one pass over what each reads (`in_order`); each block that
reads no run of the fold around it, a fold among them, since a fold reads
only its own runs, is worked out once per call and kept, so folds nested
in folds don't multiply. What is left is a block reading a run, worked
out once for each run. A tree is walked without recursion: each block is
a generator, driven from one stack, so a deep tree costs no Python
frames. A node the catalogue doesn't have, or a fact that is not a
number, raises, since the save refuses the one and the caller gives the
other, so it is never skipped or guessed.
"""

import math
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction

from forge.domain.blocks.catalogue import CATALOGUE, ENTERED, EXEC, LEAVES, SKIP, Form
from forge.domain.blocks.check import form_of, same_value
from forge.domain.blocks.numbers import Better, exact
from forge.domain.blocks.tree_reads import leaves, reached

SYSTEM_ERROR = "system_error"
"""The state of a run that waits for staff (9.3), as a step faulted or gave
nothing for it."""
MOST_BITS = 4096
"""The most bits a number's numerator or denominator holds."""


def past_most_bits(number: Fraction) -> bool:
    """Whether `number`'s numerator or denominator is past `MOST_BITS`."""
    return number.numerator.bit_length() > MOST_BITS or number.denominator.bit_length() > MOST_BITS


@dataclass(frozen=True, slots=True)
class RunResult:
    """One run as a fold reads it: its id, its state, none for a run its
    steps graded, its key's values and its number and outcome reports, the
    reports of steps done once among them.
    """

    id: str
    state: str | None = None
    key: Mapping[str, object] = field(default_factory=dict)
    reports: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Column:
    """A report column as the plan gives it: which way is better, `higher`
    or `lower`, and its bounds; or, for an outcome, its words and their
    colours, read as text.
    """

    better: Better | None = None
    at_least: Fraction | None = None
    at_most: Fraction | None = None
    outcomes: Mapping[str, str] | None = None

    @property
    def worst(self) -> Fraction | None:
        """What a missing report counts as: `at_least` when higher is
        better, `at_most` when lower is, none when there is no such bound.
        """
        if self.better is Better.HIGHER:
            return self.at_least
        if self.better is Better.LOWER:
            return self.at_most
        return None


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a value worked out to: its number, none when it is missing,
    waiting or text; its text, none when it is a number, missing or
    waiting; whether it waits for staff; and the ids of the runs, the
    values and the facts it read.
    """

    number: Fraction | None
    waiting: bool = False
    runs: frozenset[str] = frozenset()
    values: frozenset[str] = frozenset()
    facts: frozenset[str] = frozenset()
    text: str | None = None

    @property
    def missing(self) -> bool:
        return self.number is None and self.text is None and not self.waiting


def evaluate(
    values: Mapping[str, object],
    runs: Mapping[str, Sequence[RunResult]],
    facts: Mapping[str, int | Fraction],
    columns: Mapping[str, Column],
    *,
    entered: Mapping[str, Fraction] | None = None,
    programs: Mapping[str, Fraction] | None = None,
    programs_waiting: Collection[str] = (),
    facts_waiting: Collection[str] = (),
) -> dict[str, Outcome]:
    """Each of a task's values worked out, as checked at the save: `runs`
    each group's runs in order, `all` among them; `facts` the submission's
    facts, each a number; `columns` each report a run may give, by name;
    `entered` the mark entered for each value, `programs` the number each
    value's `exec` program reported, and `programs_waiting` the values
    whose program waits, each by the value's name; `facts_waiting` the
    facts still to come, which `facts` leaves out. A run's other columns
    are its key's.
    """
    walk = _Walk(runs, facts, columns, _reading_runs(values.values()))
    walk.entered = entered or {}
    walk.programs = programs or {}
    walk.programs_waiting = frozenset(programs_waiting)
    walk.facts_waiting = frozenset(facts_waiting)
    for name in _in_order(values):
        walk.current = name
        got = walk.tree(values[name])
        walk.done[name] = Outcome(
            got.number, got.waiting, got.runs, got.values, got.facts, got.text
        )
    return {name: walk.done[name] for name in values}


@dataclass(frozen=True, slots=True)
class _Got:
    """What a node gave: as an `Outcome`, and `skip` for a missing report a
    fold's `missing: skip` leaves its run out for."""

    number: Fraction | None
    waiting: bool = False
    skip: bool = False
    runs: frozenset[str] = frozenset()
    values: frozenset[str] = frozenset()
    facts: frozenset[str] = frozenset()
    text: str | None = None

    def reading(self, *others: _Got) -> _Got:
        """This, having read `others` too."""
        return _Got(
            self.number,
            self.waiting,
            self.skip,
            self.runs.union(*(other.runs for other in others)),
            self.values.union(*(other.values for other in others)),
            self.facts.union(*(other.facts for other in others)),
            self.text,
        )


_NONE = _Got(None)


@dataclass(frozen=True, slots=True)
class _Scope:
    """The run the innermost fold is reading, and that fold's `missing`."""

    run: RunResult | None = None
    missing: object = None


_Asks = Generator[tuple[object, _Scope], _Got, _Got]


def _kept(number: Fraction | None) -> Fraction | None:
    """`number`, or none past `MOST_BITS`."""
    if number is None:
        return None
    if past_most_bits(number):
        return None
    return number


class _Walk:
    def __init__(
        self,
        runs: Mapping[str, Sequence[RunResult]],
        facts: Mapping[str, int | Fraction],
        columns: Mapping[str, Column],
        per_run: set[int],
    ) -> None:
        self.runs = runs
        self.facts = facts
        self.columns = columns
        self.per_run = per_run
        self.done: dict[str, Outcome] = {}
        self.kept: dict[int, _Got] = {}
        self.entered: Mapping[str, Fraction] = {}
        self.programs: Mapping[str, Fraction] = {}
        self.programs_waiting: frozenset[str] = frozenset()
        self.facts_waiting: frozenset[str] = frozenset()
        self.current = ""

    def tree(self, tree: object) -> _Got:
        """What a value's tree gives, its blocks driven from one stack, each
        with the node to keep its answer under, when it reads no run.
        """
        stack: list[tuple[_Asks, int | None]] = []
        got = self.start(tree, _Scope(), stack)
        while stack:
            asking, keep = stack[-1]
            try:
                node, scope = asking.send(got)  # type: ignore[arg-type]
            except StopIteration as stop:
                stack.pop()
                got = stop.value
                if keep is not None:
                    self.kept[keep] = stop.value
                continue
            got = self.start(node, scope, stack)
        assert got is not None
        return got

    def start(
        self, node: object, scope: _Scope, stack: list[tuple[_Asks, int | None]]
    ) -> _Got | None:
        """A leaf's number, or a block's kept answer, or none with the
        block put on the stack.
        """
        if not isinstance(node, dict | list):
            found = exact(node)
            if found is not None:
                return _Got(_kept(found))
        if not isinstance(node, dict):
            raise ValueError(f"{node!r} is not a node of a value's tree")
        if "block" in node:
            if id(node) in self.per_run:
                stack.append((self.block(node, scope), None))
                return None
            if id(node) in self.kept:
                return self.kept[id(node)]
            stack.append((self.block(node, scope), id(node)))
            return None
        if len(node) != 1 or next(iter(node)) not in LEAVES:
            raise ValueError(f"{node!r} is not a node of a value's tree")
        [(kind, named)] = node.items()
        match kind:
            case "text":
                if not isinstance(named, str):
                    raise ValueError(f"{node!r} gives no text")
                return _Got(None, text=named)
            case "value":
                done = self.done[named]
                return _Got(
                    done.number,
                    done.waiting,
                    runs=done.runs,
                    values=done.values | {named},
                    facts=done.facts,
                    text=done.text,
                )
            case "fact":
                if named in self.facts_waiting:
                    return _Got(None, waiting=True, facts=frozenset({named}))
                given = self.facts.get(named)
                if isinstance(given, bool) or not isinstance(given, int | Fraction):
                    raise ValueError(f"the fact {named} is {given!r}, not a number")
                return _Got(_kept(Fraction(given)), facts=frozenset({named}))
            case "run":
                source, column = named
                if isinstance(source, dict):
                    stack.append((self.picked(source, str(column), scope), None))
                    return None
                return self.column(str(column), scope)
        raise ValueError(f"{node!r} gives no number")

    def column(self, column: str, scope: _Scope) -> _Got:
        """A column of the run the innermost fold reads."""
        run = scope.run
        if run is None:
            raise ValueError(f"the column {column} is read outside a fold")
        if column in self.columns and self.columns[column].outcomes is not None:
            word = run.reports.get(column)
            if isinstance(word, str):
                return _Got(None, text=word)
            return _Got(None, skip=scope.missing == SKIP)
        if column in self.columns:
            number = exact(run.reports.get(column))
            if number is not None:
                return _Got(_kept(number))
            if scope.missing == SKIP:
                return _Got(None, skip=True)
            if scope.missing is not None:
                return _Got(exact(scope.missing))
            return _Got(self.columns[column].worst)
        raw = run.key.get(column)
        number = exact(raw)
        if number is None and isinstance(raw, str):
            return _Got(None, text=raw)
        if number is None:
            raise ValueError(f"the run {run.id} has no number for the column {column}")
        return _Got(_kept(number))

    def block(self, node: Mapping[str, object], scope: _Scope) -> _Asks:
        name = node["block"]
        block = CATALOGUE.get(name) if isinstance(name, str) else None
        if block is None:
            raise ValueError(f"{name!r} is not a block Unicon has")
        form = form_of(block, node)
        if form is None:
            raise ValueError(f"{node!r} fits no form of {block.name}")
        if form.fold:
            return (yield from self.fold(block.name, form, node))
        if block.name == ENTERED:
            return self.mark(node)
        if block.name == EXEC:
            return self.program(node)
        if block.name == "if":
            test = yield (node["test"], scope)
            if test.waiting or test.skip or test.number is None:
                return test
            branch = yield (node["then"] if test.number != 0 else node["else"], scope)
            return branch.reading(test)
        if block.name == "otherwise":
            given = node["of"]
            assert isinstance(given, list)
            first = yield (given[0], scope)
            if first.waiting or first.skip or first.number is not None or first.text is not None:
                return first
            instead = yield (given[1], scope)
            return instead.reading(first)
        given = node["of"]
        got: list[_Got] = []
        for each in given if isinstance(given, list) else [given]:
            got.append((yield (each, scope)))
        return _apply(block.name, got)

    def picked(self, pick: Mapping[str, object], column: str, scope: _Scope) -> _Asks:
        """The column of the run `pick` chooses, missing when it chooses none."""
        name = pick.get("block")
        source = pick.get("from")
        if not isinstance(name, str) or not isinstance(source, dict):
            raise ValueError(f"{pick!r} is not a run pick")
        group = source.get("runs")
        runs = list(self.runs[group]) if isinstance(group, str) and group in self.runs else []
        read = _Got(None, runs=frozenset(run.id for run in runs))
        if any(run.state == SYSTEM_ERROR for run in runs):
            return _Got(None, waiting=True).reading(read)
        chosen: RunResult | None = None
        best: Fraction | None = None
        waiting = False
        for run in runs:
            one = _Scope(run, scope.missing)
            if name in ("highest", "lowest"):
                got = yield (pick["by"], one)
                read = read.reading(got)
                if got.waiting:
                    waiting = True
                    continue
                if got.number is None:
                    continue
                better = chosen is None or (
                    (name == "highest" and best is not None and got.number > best)
                    or (name == "lowest" and best is not None and got.number < best)
                )
                if better:
                    chosen, best = run, got.number
            else:
                where = pick.get("where")
                if where is not None:
                    test = yield (where, one)
                    read = read.reading(test)
                    if test.waiting:
                        waiting = True
                        continue
                    if test.skip or test.number is None or test.number == 0:
                        continue
                chosen = run
                if name == "first":
                    break
        if chosen is None:
            return (_Got(None, waiting=True) if waiting else _Got(None)).reading(read)
        return self.column(column, _Scope(chosen)).reading(read)

    def fold(self, name: str, form: Form, node: Mapping[str, object]) -> _Asks:
        over = node["over"]
        assert isinstance(over, dict)
        runs = self.runs[over["runs"]]
        read = _Got(None, runs=frozenset(run.id for run in runs))
        if any(run.state == SYSTEM_ERROR for run in runs):
            return _Got(None, waiting=True).reading(read)
        missing = node.get("missing")
        taken: list[tuple[Fraction, Fraction]] = []
        blocked: _Got | None = None
        for run in runs:
            scope = _Scope(run, missing)
            if "where" in node:
                test = yield (node["where"], scope)
                read = read.reading(test)
                if test.skip:
                    continue
                if test.waiting or test.number is None:
                    blocked = test if test.waiting or blocked is None else blocked
                    continue
                if test.number == 0:
                    continue
            number = Fraction(1)
            if "of" in form.inputs:
                got = yield (node["of"], scope)
                read = read.reading(got)
                if got.skip:
                    continue
                if got.waiting or got.number is None:
                    blocked = got if got.waiting or blocked is None else blocked
                    continue
                number = got.number
            taken.append((self.weight(run, node.get("weights")), number))
        if blocked is not None:
            return _Got(None, blocked.waiting).reading(read)
        if name == "count":
            return _Got(_summed(weight for weight, _ in taken)).reading(read)
        if not taken:
            return read
        numbers = [number for _, number in taken]
        found: Fraction | None
        match name:
            case "sum":
                found = _summed(weight * number for weight, number in taken)
            case "min":
                found = min(numbers)
            case "max":
                found = max(numbers)
            case _:
                raise ValueError(f"{name} folds no runs")
        return _Got(_kept(found)).reading(read)

    def mark(self, node: Mapping[str, object]) -> _Got:
        """The mark entered for the value being worked out, missing when
        none is, or when the one entered is outside the bounds this
        version gives, as after a save that narrowed them.
        """
        mark = self.entered.get(self.current)
        least, most = exact(node["at_least"]), exact(node["at_most"])
        if mark is None or least is None or most is None or not least <= mark <= most:
            return _NONE
        return _Got(mark)

    def program(self, node: Mapping[str, object]) -> _Got:
        """The number the value's program reported from its group's runs:
        waiting while the program waits, or a run of the group waits for
        staff, as a fold over them does; missing when no grading of it ran
        the program.
        """
        over = node["over"]
        assert isinstance(over, dict)
        runs = self.runs[over["runs"]]
        read = _Got(None, runs=frozenset(run.id for run in runs))
        waiting = self.current in self.programs_waiting
        if waiting or any(run.state == SYSTEM_ERROR for run in runs):
            return _Got(None, waiting=True).reading(read)
        number = self.programs.get(self.current)
        if number is None:
            return read
        return _Got(_kept(number)).reading(read)

    def weight(self, run: RunResult, weights: object) -> Fraction:
        """A run's weight: the one `weights` gives its key's value, else 1."""
        if not isinstance(weights, dict):
            return Fraction(1)
        [(name, table)] = weights.items()
        for value, weight in table.items():
            if same_value(value, run.key.get(name)):
                found = exact(weight)
                assert found is not None
                return found
        return Fraction(1)


def _apply(name: str, got: Sequence[_Got]) -> _Got:
    """A block over numbers: waiting when an input waits, then missing when
    one is missing, else its number.
    """
    read = _NONE.reading(*got)
    for each in got:
        if each.waiting:
            return _Got(None, waiting=True).reading(read)
    for each in got:
        if each.skip:
            return _Got(None, skip=True).reading(read)
    if name in ("eq", "ne") and any(each.text is not None for each in got):
        if any(each.text is None or each.number is not None for each in got):
            return read
        same = got[0].text == got[1].text
        return _Got(_truth(same if name == "eq" else not same)).reading(read)
    numbers = [each.number for each in got]
    if any(number is None for number in numbers):
        return read
    given = [number for number in numbers if number is not None]
    return _Got(over_numbers(name, given)).reading(read)


def over_numbers(name: str, given: Sequence[Fraction]) -> Fraction | None:
    """The block `name` over numbers, every input a number: missing when
    it divides by zero or passes `MOST_BITS`. A leaderboard's blocks over numbers
    are worked out by it too."""
    first = given[0]
    found: Fraction | None
    match name:
        case "add":
            found = _summed(given)
        case "sub":
            found = first - given[1]
        case "mul":
            found = Fraction(1)
            for number in given:
                found = _kept(found * number)
                if found is None:
                    break
        case "div":
            found = None if given[1] == 0 else first / given[1]
        case "lt":
            found = _truth(first < given[1])
        case "le":
            found = _truth(first <= given[1])
        case "gt":
            found = _truth(first > given[1])
        case "ge":
            found = _truth(first >= given[1])
        case "eq":
            found = _truth(first == given[1])
        case "ne":
            found = _truth(first != given[1])
        case "and":
            found = _truth(all(number != 0 for number in given))
        case "or":
            found = _truth(any(number != 0 for number in given))
        case "not":
            found = _truth(first == 0)
        case "min":
            found = min(given)
        case "max":
            found = max(given)
        case "floor":
            found = Fraction(math.floor(first))
        case "ceil":
            found = Fraction(math.ceil(first))
        case _:
            raise ValueError(f"{name} is not a block over numbers")
    return _kept(found)


def _summed(numbers: Iterable[Fraction]) -> Fraction | None:
    """The sum of `numbers`, or none once it passes `MOST_BITS`."""
    total = Fraction(0)
    for number in numbers:
        kept = _kept(total + number)
        if kept is None:
            return None
        total = kept
    return total


def _reading_runs(trees: Iterable[object]) -> set[int]:
    """The nodes of `trees` that read a run of the fold around them: a
    `{run}` leaf, and a block given one, or given a node that reads one,
    but a fold, which reads its own runs only. Walked without recursion.
    """
    found: set[int] = set()
    waiting: list[tuple[object, bool]] = [(tree, False) for tree in trees]
    while waiting:
        node, seen = waiting.pop()
        if isinstance(node, list):
            waiting.extend((each, False) for each in node)
            continue
        if not isinstance(node, dict):
            continue
        if "block" not in node:
            if "run" in node:
                found.add(id(node))
                named = node.get("run")
                if isinstance(named, list) and named and isinstance(named[0], dict):
                    waiting.append((named[0], False))
            continue
        given = _given(node)
        if not seen:
            waiting.append((node, True))
            waiting.extend((each, False) for each in given)
        elif "over" not in node and any(id(each) in found for each in given):
            found.add(id(node))
    return found


def _given(node: Mapping[str, object]) -> list[object]:
    """The nodes a block is given, each list's items one by one."""
    given: list[object] = []
    for key, each in node.items():
        if key != "block":
            given.extend(each if isinstance(each, list) else [each])
    return given


def _truth(test: bool) -> Fraction:
    return Fraction(1 if test else 0)


def _in_order(values: Mapping[str, object]) -> list[str]:
    """The values, each after every value it reads, on any branch."""
    for name, tree in values.items():
        for unknown in sorted(_value_leaves(tree) - set(values)):
            raise ValueError(f"the value {name} reads {unknown}, which is no value")
    order = in_order(values)
    if len(order) < len(values):
        placed = set(order)
        waiting = [name for name in sorted(values) if name not in placed]
        raise ValueError(f"the values {', '.join(waiting)} read each other in a loop")
    return order


def in_order(values: Mapping[str, object]) -> list[str]:
    """The values, each after every one of `values` it reads, on any
    branch, a round at a time, each round's names sorted; a read of a name
    not in `values` is left to the caller, and values reading each other in
    a loop are left out. Each value and each read is looked at once, so a
    chain of values costs no more than its length.
    """
    reads = {name: _value_leaves(tree) & values.keys() for name, tree in values.items()}
    readers: dict[str, list[str]] = {name: [] for name in values}
    left = {name: len(read) for name, read in reads.items()}
    for name, read in reads.items():
        for each in read:
            readers[each].append(name)
    order: list[str] = []
    ready = sorted(name for name, count in left.items() if count == 0)
    while ready:
        order.extend(ready)
        following: list[str] = []
        for name in ready:
            for reader in readers[name]:
                left[reader] -= 1
                if left[reader] == 0:
                    following.append(reader)
        ready = sorted(following)
    return order


def blocks_in(tree: object, name: str) -> list[Mapping[str, object]]:
    """Every block called `name` in a value's tree, walked without
    recursion; a value holds one `entered` block at most.
    """
    found: list[Mapping[str, object]] = []
    waiting = [tree]
    while waiting:
        node = waiting.pop()
        if isinstance(node, list):
            waiting.extend(node)
        elif isinstance(node, dict) and "block" in node:
            if node["block"] == name:
                found.append(node)
            waiting.extend(given for key, given in node.items() if key != "block")
    return found


def using(values: Mapping[str, object], name: str) -> frozenset[str]:
    """The values that use the block `name`, directly or through the
    values they read."""
    readers: dict[str, set[str]] = {value: set() for value in values}
    for value, tree in values.items():
        for each in _value_leaves(tree) & values.keys():
            readers[each].add(value)
    found = {value for value, tree in values.items() if blocks_in(tree, name)}
    return frozenset(reached(found, readers))


def _value_leaves(tree: object) -> set[str]:
    """The values a tree reads directly, through `{value: <name>}`."""
    return {
        node["value"]
        for node in leaves(tree)
        if set(node) == {"value"} and isinstance(node["value"], str)
    }


__all__ = [
    "MOST_BITS",
    "SYSTEM_ERROR",
    "Column",
    "Outcome",
    "RunResult",
    "blocks_in",
    "evaluate",
    "in_order",
    "over_numbers",
    "past_most_bits",
    "using",
]

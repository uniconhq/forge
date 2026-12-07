"""The jobs every Forgejo file forge builds is made of (6.2). A step job
runs in the one image the runner's label names, exec with what the job's
own steps need. It fetches only what its step reads (Decision 22): the
task's, the submission's and the workflow's files its ports name, by
sparse checkouts, and each earlier step's output it reads, by name. The
task and the workflows are checked out with the job's own token, a
workflow's LFS files fetched after with none; the submission with the
grading's token in `run`, which reads its repo alone. Then exec, given
each port's value in a `PORT_<port>` variable and the grading's runs, a
check that it left no link, and one upload. A nested workflow is a call by
commit.

A port's value is one JSON text: a value as text (`"2"`), or a pointer,
such as `{"task": "/tests/1.in"}` or `{"step": "solution", "output":
"output"}`. A value forge knows is written as it is; one that comes from an
input or a nested workflow's output is a whole expression, and what the job
fetches for it is worked out by Forgejo from what it turns out to be. Every
value in a job is forge's: labels, step paths, repo names, shas and checked
names, never text a person typed outside a value's own field.
"""

import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from forge.domain import exact_json
from forge.domain.grading import EXEC_LABEL

CHECKOUT = "actions/checkout@main"
UPLOAD = "forgejo/upload-artifact@main"
DOWNLOAD = "forgejo/download-artifact@main"
BASE_LABEL = "unicon-base"
CACHE_VOLUME = "unicon-cache:/cache"
RUN = "fromJSON(inputs.run)"
PREFIX = "${{ inputs.prefix }}"
OUTPUTS = "step/outputs.json\nstep/out\nstep/skipped"
"""What a step job uploads, by path."""
PORT_ENV = "PORT_"
"""The start of each port's variable; `/` joins a port to a key inside it."""
TYPES_ENV = "TYPES"
"""The variable holding each port's type, as the primitive declares it."""
SEAL = "find step -path step/in -prune -o -type d -o -type f -links 1 -o -print -exec false {} +"
"""Fails the job on a link, a FIFO or a hard link under `step/` but `step/in`,
since the upload follows links."""
VALUE_MAX = 127 * 1024
"""The most bytes of one value: Linux passes a job at most 128 KiB in one
variable (`MAX_ARG_STRLEN`), its name included."""
VALUE_TOO_LARGE = "This value is over 127 KiB, more than a step can be given in one value."
FILES_TOO_LARGE = (
    "The task's files given to its workflow name over 127 KiB of paths together, more "
    "than one step can check out."
)
JOB_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
LFS_PULL = """\
cd {path}
git ls-files -z | while IFS= read -r -d '' file; do
  if [ -f "$file" ] && git lfs pointer --check --file "$file"; then
    git lfs smudge -- "$file" < "$file" > "$file.lfs" || exit 1
    mv "$file.lfs" "$file"
  fi
done"""
"""Each LFS file a sparse checkout put in `path`, fetched with no credential.
Not `git lfs pull`: it lists the whole tree with sizes, which needs blobs
the partial clone lacks and a credential to fetch them."""
_EXPRESSION = re.compile(r"\$\{\{ (\S+) \}\}")
_NEWLINE = "fromJSON('\"\\n\"')"


def expression(value: str) -> str | None:
    """What a value that is a whole expression reads, such as
    `inputs.code`, none for a value forge wrote out."""
    found = _EXPRESSION.fullmatch(value)
    return found[1] if found is not None else None


@dataclass(frozen=True, slots=True)
class Repo:
    """A checkout into `step/in/<into>`: of `repository` at `ref`, the task
    at the dispatched commit when both are none, with `token`, the job's
    own when none."""

    into: str
    repository: str | None = None
    ref: str | None = None
    token: str | None = None


@dataclass(frozen=True, slots=True)
class StepJob:
    """A job that runs one step's primitive, `use`, the name of the step
    that runs it. In a workflow's `main.yml`, `step` is the step's id, under
    the call's prefix; in a task's own file (`own`), its whole path. `ports`
    is each port's value by its variable's tail, `files` the inputs whose
    value may name files, and `repos` the checkouts its literal `workflow`
    pointers read, by pin."""

    step: str
    use: str
    needs: tuple[str, ...]
    boxed: bool
    cache: bool
    command: tuple[str, ...]
    types: Mapping[str, Any]
    ports: Mapping[str, str]
    files: frozenset[str] = frozenset()
    repos: Mapping[int, Repo] = field(default_factory=dict)
    own: bool = False


@dataclass
class _Fetches:
    task: list[str] = field(default_factory=list)
    task_when: list[str] = field(default_factory=list)
    task_named: bool = False
    submission: list[str] = field(default_factory=lambda: ["/submission.json"])
    submission_when: list[str] = field(default_factory=list)
    pins: dict[int, list[str]] = field(default_factory=dict)
    downloads: list[dict[str, Any]] = field(default_factory=list)

    def download(self, name: str, when: str | None = None) -> None:
        step: dict[str, Any] = {"uses": DOWNLOAD}
        if when is not None:
            step["if"] = when
        step["continue-on-error"] = True
        step["with"] = {"name": name, "path": f"step/in/art/{name}"}
        if step not in self.downloads:
            self.downloads.append(step)


def _lines(paths: object) -> list[str]:
    return [
        each for each in (paths if isinstance(paths, list) else [paths]) if isinstance(each, str)
    ]


def _fetches(job: StepJob) -> _Fetches:
    found = _Fetches()
    for value in job.ports.values():
        read = expression(value)
        if read is not None:
            given = f"fromJSON({read})"
            found.download(f"out-${{{{ {given}.step }}}}", f"{given}.step")
            found.submission_when.append(f"{given}.entrant")
            if read in job.files:
                found.task.append(f"${{{{ join({given}.task, {_NEWLINE}) }}}}")
                found.task_when.append(f"{given}.task")
                found.submission.append(
                    f"${{{{ {given}.entrant && format('/files/{{0}}/', {given}.entrant) || '' }}}}"
                )
            continue
        pointer = exact_json.loads(value)
        if not isinstance(pointer, dict):
            continue
        if "task" in pointer:
            named = _lines(pointer["task"])
            found.task += named
            found.task_named = found.task_named or bool(named)
        elif "workflow" in pointer:
            found.pins.setdefault(pointer.get("pin", 0), []).extend(_lines(pointer["workflow"]))
        elif "step" in pointer:
            found.download(f"out-{pointer['step']}")
        elif "runs" in pointer:
            found.download("out-fetch")
    return found


def _checkout(into: Repo, lines: Sequence[str], when: str | None = None) -> list[dict[str, Any]]:
    """The checkout, and for another repo read with the job token, which
    Forgejo refuses LFS files of any repo but its own, a pull of its LFS
    files with no credential, as a public repo serves them to anyone."""
    pull = into.repository is not None and into.token is None
    given: dict[str, Any] = {}
    if into.repository is not None:
        given["repository"] = into.repository
    if into.ref is not None:
        given["ref"] = into.ref
    if into.token is not None:
        given["token"] = into.token
    given |= {
        "path": f"step/in/{into.into}",
        "lfs": not pull,
        "persist-credentials": False,
        "sparse-checkout-cone-mode": False,
        "sparse-checkout": "\n".join(dict.fromkeys(lines)),
    }
    when_given = {} if when is None else {"if": when}
    steps = [{"uses": CHECKOUT, **when_given, "with": given}]
    if pull:
        steps.append({**when_given, "run": LFS_PULL.format(path=f"step/in/{into.into}")})
    return steps


def _either(conditions: Sequence[str]) -> str:
    return " || ".join(conditions)


def step_job(job: StepJob) -> dict[str, Any]:
    path = job.step if job.own else PREFIX + job.step
    key = f"'{job.step}'" if job.own else f"format('{{0}}{job.step}', inputs.prefix)"
    minutes = f"${{{{ {RUN}.minutes[{key}] }}}}"
    found: dict[str, Any] = {"name": path}
    if job.needs:
        found["needs"] = list(job.needs)
    # The prefix is written here, so `run` picks only the slot.
    slot = f"${{{{ {RUN}.exec_slot }}}}"
    found["runs-on"] = EXEC_LABEL.format(slot=slot) if job.boxed else BASE_LABEL
    found["timeout-minutes"] = minutes
    if job.cache:
        found["container"] = {"volumes": [CACHE_VOLUME]}
    fetches = _fetches(job)
    steps: list[dict[str, Any]] = []
    # An empty list would check the whole repo out, so a list that may come
    # out empty is checked out only when something names a task file.
    if fetches.task:
        when = None if fetches.task_named else _either(fetches.task_when)
        steps += _checkout(Repo("task"), fetches.task, when)
    if fetches.submission_when:
        submission = Repo(
            "submission",
            f"${{{{ {RUN}.submission_repo }}}}",
            f"${{{{ {RUN}.submission_commit }}}}",
            f"${{{{ {RUN}.submission_token }}}}",
        )
        steps += _checkout(submission, fetches.submission, _either(fetches.submission_when))
    for pin, lines in sorted(fetches.pins.items()):
        steps += _checkout(job.repos[pin], lines)
    steps += fetches.downloads
    env = {
        "RUNS": f"${{{{ toJSON({RUN}.runs) }}}}",
        "UNICON_STEP_MEMORY_MB": f"${{{{ {RUN}.memory[{key}] }}}}",
        TYPES_ENV: exact_json.dumps(dict(job.types)),
        **{PORT_ENV + name: value for name, value in job.ports.items()},
    }
    primitive: dict[str, Any] = {"name": job.use} if job.use else {}
    found["steps"] = [
        *steps,
        # A primitive that fails is still sealed and uploaded.
        {
            **primitive,
            "run": shlex.join((*job.command, "step")),
            "continue-on-error": True,
            "env": env,
        },
        {"run": SEAL},
        {
            "uses": UPLOAD,
            "with": {"name": f"out-{path}", "path": OUTPUTS, "if-no-files-found": "ignore"},
        },
    ]
    return found


def job_keys(ids: Sequence[str]) -> list[str]:
    """A job key for each step id: the id itself when it can be one and is
    not taken, else its place, so a half-done draft still has a key each."""
    keys: list[str] = []
    for index, each in enumerate(ids, start=1):
        keys.append(each if JOB_KEY.fullmatch(each) and each not in keys else f"_{index}")
    return keys

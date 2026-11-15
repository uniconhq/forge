"""What a test needs to run the package: a Postgres of its own, migrated, the
in-memory forge with two users, a clock a test can move, and a setup and a
context over them. Load it as a pytest plugin, with `-p forge.testing` in the
pytest configuration or `pytest_plugins = ["forge.testing"]` in a conftest.
`UNICON_TEST_DATABASE_URL` names a server the tests may create databases on;
without it every test that needs one is skipped.

A test calls an action with `ctx` to run it inside the test's unit of work,
or with `setup` to have it open and commit one of its own. The setup files
every org, contest and task a test names under its name, so the ids a test
writes down read as the names it made things with, `acme/spring/sum`; a
deployment files them under random keys. A test of the difference asks for
`setup_with_random_keys`, a setup over the same forge and database that
makes random keys as a deployment does, or `held_setup_with_random_keys`
for a dependant's. A dependant that
calls actions with neither, as the backend does, asks for `held_setup`, which
makes `setup` the one forge holds for the test and lets go of it afterwards.

A dependant imports `forge.api` and this module and nothing else of the
package, so this module also re-exports what a dependant's test needs to
arrange the fake: `FakeForge`, `Settings` for a settings override, and the
domain types a test builds, `OrgId`, `RunId` and `AsUser`, and `Setup`
to type the setup a fixture hands over. `logged` reads back the records a
test caused, in the shape they are written. `register_entrant` writes the
rows that put people in an entrant of a contest, for a test of what
registration decides; `name_places` gives the org,
contest and task ids a test made straight at the fake the names a route
finds them by, each its own last part; and `seed_classic` puts the
workflow `unicon/classic@v6`, a test's own, and the primitive it uses at
the fake, from `CLASSIC`, a copy of deploy's dev seed's
`devseed/workflows/judgekit/classic/v1`, and `PRIMITIVES`, a copy of the
primitive's `primitive.yaml`. The package's own tests check the copies
agree with their repos when those are checked out beside this one.
`classic_task` is a task on that workflow, and `start_classic` writes it
at a new task as its draft.
`RUN_WORKFLOWS` names the folder in deploy's checkout of each workflow its
dev seed makes, by the reference a test gives it, for a test that reads one
with its own files.
`machine_steps` gives what a machine does for the run of a grading the
fake CI started, for a dependant's test that plays the machine and uploads
the run's artifacts.
"""

import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest

from forge.adapters.fakes import FakeForge
from forge.db.migrations import upgrade_to_head
from forge.db.tables import Entrant, EntrantMember, Grading, Name, metadata
from forge.domain import exact_json
from forge.domain.ci_files.jobs import PORT_ENV
from forge.domain.ci_files.main_file import MAIN_FILE, MainFacts, Use, read_request
from forge.domain.ci_files.main_file import workflow_files as built_files
from forge.domain.ci_files.task_file import FORGE_PATHS, TaskFacts, build_task, read_task
from forge.domain.clock import FakeClock
from forge.domain.content import ConflictToken, Edit
from forge.domain.definitions import STARTER_STATEMENT, STATEMENT_FILE, TASK_FILE
from forge.domain.identity import PLATFORM, AsUser
from forge.domain.ids import ContestId, OrgId, RunId, TaskId, VersionId
from forge.domain.keys import key_from_name, random_key
from forge.domain.workflow_definition import VALUES_FILE
from forge.domain.yaml_models import dump_yaml, load_mapping
from forge.log import JsonFormatter
from forge.runtime.context import Context
from forge.runtime.held import hold, release
from forge.runtime.setup import Setup
from forge.settings import Settings

if TYPE_CHECKING:
    from forge.services.access import Organiser
    from forge.services.task_save.records import Draft, Preparing, Published

__all__ = [
    "APP_URL",
    "CALLBACK",
    "CALLBACK_PATH",
    "CLASSIC",
    "CLASSIC_REQUEST",
    "FORGE_URL",
    "PLACEHOLDER_DIGEST",
    "PRIMITIVES",
    "RUN_WORKFLOWS",
    "AsUser",
    "FakeClock",
    "FakeForge",
    "MachineStep",
    "OrgId",
    "RunId",
    "Settings",
    "Setup",
    "classic_task",
    "head_request",
    "logged",
    "machine_steps",
    "name_places",
    "prepared",
    "register_entrant",
    "request_in",
    "request_text",
    "save_task",
    "seed_classic",
    "seed_primitives",
    "start_classic",
    "workflow_files",
]

SERVER_URL_VARIABLE = "UNICON_TEST_DATABASE_URL"
APP_URL = "http://app.test"
FORGE_URL = "http://forge.test"
CALLBACK_PATH = "/api/v1/auth/callback"
CALLBACK = f"{APP_URL}{CALLBACK_PATH}"

_FORMATTER = JsonFormatter()

_TESTING_DATA = Path(__file__).parent / "testing_data"
_CLASSIC = _TESTING_DATA / "classic"
CLASSIC_REQUEST = load_mapping("the workflow", (_CLASSIC / "request.yaml").read_bytes())
"""`unicon/classic@v6`'s request, a copy of deploy's
`devseed/workflows/judgekit/classic/v1`."""


PLACEHOLDER_DIGEST = "sha256:" + "0" * 64
"""The digest the fake's primitives name. Bootstrap writes each primitive's
real digest from the release manifest; nothing in a test runs an image."""


def _declared(name: str) -> bytes:
    """A primitive's declaration under the platform's org, its image named by
    the placeholder digest on the first line, where bootstrap writes it.
    """
    image = f"image: ghcr.io/uniconhq/primitive-{name}@{PLACEHOLDER_DIGEST}\n".encode()
    return image + (_TESTING_DATA / f"{name}.yaml").read_bytes()


PRIMITIVES: dict[str, bytes] = {
    "unicon/exec@v4": _declared("exec"),
}
"""The declaration of the primitive the classic workflow uses, by its
reference: the primitive repo's own `primitive.yaml`, copied under
`forge/testing_data/`, with the `image` line deploy's bootstrap writes at
its top, carrying a placeholder digest in place of the image's own. The
package's own tests check the copy against its repo when that is checked
out beside this one."""


def workflow_files(request: bytes | str | dict[str, Any], **files: bytes) -> dict[str, bytes]:
    """A workflow's files for the fake: `main.yml` and the values file built
    from the request, given as YAML or values, with only `PRIMITIVES`
    resolved, beside `files` by their paths."""
    from forge.domain.primitives import parse_primitive
    from forge.services.workflow_boxes import primitive_use

    given = request if isinstance(request, dict) else load_mapping("the workflow", request)
    uses: dict[str, Use] = {
        use: primitive_use(parse_primitive(declaration)) for use, declaration in PRIMITIVES.items()
    }
    return {**built_files(given, MainFacts("", uses)), **files}


CLASSIC = workflow_files(
    CLASSIC_REQUEST,
    **{
        path.relative_to(_CLASSIC).as_posix(): path.read_bytes()
        for path in sorted(_CLASSIC.rglob("*"))
        if path.is_file() and path.name != "request.yaml" and "__pycache__" not in path.parts
    },
)
"""`unicon/classic@v6`'s files, by their paths in the workflow, its
`main.yml` and values file built from its request."""

RUN_WORKFLOWS = {
    "unicon/classic@v6": "devseed/workflows/judgekit/classic/v1",
    "unicon/interactive@v4": "devseed/workflows/judgekit/interactive/v1",
}
"""Where deploy's dev seed keeps each workflow a test reads, by the
reference it has at the fake: a folder holding its request and the files it
reads, under deploy's top, for a test that reads one from deploy's
checkout."""


async def seed_primitives(fake: FakeForge) -> None:
    """`unicon/exec@v4` at the fake, from `PRIMITIVES`, as bootstrap mirrors
    it into a real forge.
    """
    for reference, declaration in PRIMITIVES.items():
        name, version = reference.removeprefix("unicon/").split("@")
        fake.primitives.add(name, {version: declaration})


async def seed_classic(fake: FakeForge) -> None:
    """`unicon/classic@v6` public at the fake, and the primitive it uses,
    as bootstrap makes them at a real forge, so a task's first save finds a
    workflow its organiser can read and every step's image.
    """
    await seed_primitives(fake)
    workflow = await fake.workflows.create_workflow(PLATFORM, "unicon", "classic", CLASSIC)
    await fake.workflows.create_workflow_version(PLATFORM, workflow, "v6")


CLASSIC_TASK = """\
workflow: unicon/classic@v6
inputs:
  code: {entrant: {label: Your solution}}
  language: {entrant: {label: Language, options: [python]}}
  time_limit: 2
  memory_limit: 256
repeat:
  - inputs: [input, answer]
    tuples:
      - [1.in, 1.ans]
scoring:
  values:
    score:
      block: div
      of:
        - {block: sum, over: {runs: all}, of: {run: [all, passed]}}
        - {block: count, over: {runs: all}}
  show:
    always:
      values: [score]
      runs:
        - {of: all, fields: [verdict, passed]}
"""


def classic_task(name: str) -> tuple[dict[str, Any], dict[str, bytes]]:
    """A task titled `name` that runs the entrant's Python with
    `unicon/classic@v6` on one test, `1.in`, `1 2`, whose answer, `1.ans`,
    is `3`, scored by the share of its tests accepted and shown at once,
    each run with its verdict; and its files, those two and a placeholder
    statement, so its first save publishes."""
    request = load_mapping(TASK_FILE, f"name: {exact_json.dumps(name)}\n{CLASSIC_TASK}")
    files = {STATEMENT_FILE: STARTER_STATEMENT, "1.in": b"1 2\n", "1.ans": b"3\n"}
    return request, files


async def start_classic(fake: FakeForge, task: str, title: str) -> None:
    """The new task of id `task` made `classic_task(title)`, its files built
    as a draft save builds them, written at the fake as the platform. Its
    statement is the starter's already."""
    request, files = classic_task(title)
    built = build_task(request, TaskFacts())
    written = {
        **{path: content for path, content in files.items() if path != STATEMENT_FILE},
        **{path: content for path, content in built.items() if content is not None},
    }
    head = await fake.content.list_files(PLATFORM, TaskId(task))
    await fake.content.save_files(
        PLATFORM,
        TaskId(task),
        written,
        expected={path: head.tokens.get(path) for path in written},
        message="A classic task",
    )


def logged(caplog: pytest.LogCaptureFixture, event: str) -> list[dict[str, Any]]:
    """Every record named `event` that `caplog` holds, as the JSON object the
    package writes it as.
    """
    return [
        json.loads(_FORMATTER.format(record))
        for record in caplog.records
        if record.getMessage() == event
    ]


async def register_entrant(
    setup: Setup,
    contest: ContestId,
    *user_ids: int,
    name: str | None = None,
    status: str = "approved",
    time_extension: timedelta = timedelta(0),
) -> uuid.UUID:
    """Put the users in one new entrant of the contest, named `name`, with
    `status` and its time extension, committed at once, each come in by a
    sign-up that approves straight away; its id.
    """
    async with setup.unit_of_work() as ctx:
        entrant = Entrant(
            id=uuid.uuid4(),
            contest_id=contest,
            name=name,
            status=status,
            registered_at=ctx.now,
            registered_by_user_id=user_ids[0] if user_ids else None,
            time_extension_seconds=int(time_extension.total_seconds()),
        )
        ctx.db.add(entrant)
        for user_id in user_ids:
            ctx.db.add(
                EntrantMember(
                    entrant_id=entrant.id,
                    contest_id=contest,
                    user_id=user_id,
                    status="member",
                    joined_at=ctx.now,
                    way=0,
                    way_kind="signup",
                    approval="auto",
                )
            )
        return entrant.id


@dataclass(frozen=True, slots=True)
class MachineStep:
    """One step of a run: its id, the runs it does, none for a step done
    once, and whether it compiles the entrant's code."""

    step: str
    runs: tuple[str, ...] | None
    compiles: bool


async def machine_steps(setup: Setup, grading: uuid.UUID) -> list[MachineStep]:
    """The steps of the grading's run in the order they run, each with the
    runs it did not skip, as the plan at its publication lays them out."""
    from forge.services import gradings, run_read

    async with setup.unit_of_work() as ctx:
        row = await ctx.db.get(Grading, grading)
        assert row is not None
        plan, _ = await run_read.plan_of(ctx, row)
        skipped = await run_read.skipped_of(ctx, row, plan)
    expected = run_read.expected_steps(plan, gradings.kind_of(row), skipped)
    return [
        MachineStep(
            step, None if held.runs is None else tuple(sorted(held.runs)), bool(held.step.compiled)
        )
        for step, held in expected.items()
        if held.runs is None or held.runs
    ]


async def name_places(setup: Setup, *ids: str) -> None:
    """Name each org, contest or task id after its last part, committed at
    once, as a create would have when it filed the thing under its name.
    """
    kinds = {1: "org", 2: "contest", 3: "task"}
    async with setup.unit_of_work() as ctx:
        for place in ids:
            parent, _, name = place.rpartition("/")
            ctx.db.add(Name(id=place, kind=kinds[place.count("/") + 1], parent=parent, name=name))


def _server_url() -> str:
    url = os.environ.get(SERVER_URL_VARIABLE)
    if not url:
        pytest.skip(f"{SERVER_URL_VARIABLE} is not set")
    return url


PLAIN = "sslmode=disable&gssencmode=disable"
"""How the tests connect when the server URL says nothing of it: plainly,
without first asking for TLS and GSS, which a test server refuses at the
cost of a round each, a third of a connection's time. A test opens several
connections, so this is seconds a run."""


def _plain(url: str) -> str:
    return url if "?" in url else f"{url}?{PLAIN}"


def _connect(url: str) -> psycopg.Connection[tuple[object, ...]]:
    return psycopg.connect(
        _plain(url.replace("postgresql+psycopg://", "postgresql://")), autocommit=True
    )


@pytest.fixture
def database_url() -> Iterator[str]:
    """An empty database of its own, dropped when the test ends."""
    server_url = _server_url()
    name = _create(server_url)
    try:
        yield _database(server_url, name)
    finally:
        _drop(server_url, name)


@pytest.fixture(scope="session")
def migrated_template() -> str:
    """A database at the latest migration that this process's databases are
    copied from, since copying one takes a fraction of the time migrating
    one does. It is kept between runs under a name carrying a hash of the
    migrations, so it is built again only once a migration changes, and
    the ones a changed migration left behind are dropped. Each process of a
    parallel run has its own, so none waits on another's.
    """
    server_url = _server_url()
    prefix = f"unicon_template_{_worker()}_"
    name = prefix + _schema_mark()
    with _connect(server_url) as connection:
        # Another run on the same server, with the same process name, may be
        # building it: the second waits, then finds it built.
        connection.execute("SELECT pg_advisory_lock(hashtext(%s))", (prefix,))
        _drop_others(connection, prefix, keep=name)
        if _exists(connection, name):
            return name
        # Built under a name of its own and renamed once migrated, so a run
        # stopped halfway leaves nothing that looks finished.
        building = name + "_building"
        connection.execute(f'DROP DATABASE IF EXISTS "{building}" WITH (FORCE)')
        connection.execute(f'CREATE DATABASE "{building}"')
        upgrade_to_head(_database(server_url, building))
        # A database is renamed or copied only while nothing is connected.
        _disconnect(connection, building)
        connection.execute(f'ALTER DATABASE "{building}" RENAME TO "{name}"')
        connection.execute(f'ALTER DATABASE "{name}" WITH IS_TEMPLATE true')
    return name


@pytest.fixture(scope="session")
def process_database(migrated_template: str) -> Iterator[ProcessDatabase]:
    """This process's database at the latest migration, which every test
    that needs one shares, emptied before the first and after each, and the
    one connection that empties it, open for the run, since opening one
    costs more than the emptying does. Like the template it is kept between
    runs, since dropping a database on Windows waits for a checkpoint.
    """
    server_url = _server_url()
    prefix = f"unicon_shared_{_worker()}_"
    name = prefix + _schema_mark()
    with _connect(server_url) as connection:
        # Held for the run, so another run on the same server never empties
        # it under this one's tests; that run makes one of its own instead.
        taken = connection.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (prefix,))
        if taken.fetchone() != (True,):
            name = _create(server_url, template=migrated_template)
            try:
                with _connect(_database(server_url, name)) as cleaner:
                    yield ProcessDatabase(_database(server_url, name), cleaner)
            finally:
                _drop(server_url, name)
            return
        _drop_others(connection, prefix, keep=name)
        if not _exists(connection, name):
            connection.execute(f'CREATE DATABASE "{name}" TEMPLATE "{migrated_template}"')
        with _connect(_database(server_url, name)) as cleaner:
            shared = ProcessDatabase(_database(server_url, name), cleaner)
            shared.empty()
            yield shared


@dataclass(frozen=True)
class ProcessDatabase:
    url: str
    cleaner: psycopg.Connection[tuple[object, ...]]

    def empty(self) -> None:
        """Let go of whatever a test left connected, then delete every row
        of every table the package owns, those that point at others first.
        Deleting the few rows a test leaves touches no file, where a
        truncate makes every table's files again.
        """
        self.cleaner.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
        with self.cleaner.transaction():
            for table in reversed(metadata.sorted_tables):
                self.cleaner.execute(f'DELETE FROM "{table.name}"')


@pytest.fixture
def migrated_database_url(process_database: ProcessDatabase) -> Iterator[str]:
    """A database at the latest migration with nothing in it, the process's
    own, emptied again when the test ends. A test that moves the schema
    takes `private_migrated_database_url` instead.
    """
    yield process_database.url
    process_database.empty()


@pytest.fixture
def private_migrated_database_url(migrated_template: str) -> Iterator[str]:
    """A database of its own at the latest migration, copied from the
    template and dropped when the test ends, for a test that moves the
    schema, which the shared one must never be.
    """
    server_url = _server_url()
    name = _create(server_url, template=migrated_template)
    try:
        yield _database(server_url, name)
    finally:
        _drop(server_url, name)


def _create(server_url: str, *, template: str | None = None) -> str:
    name = f"unicon_test_{_worker()}_{uuid.uuid4().hex[:8]}"
    copied = f' TEMPLATE "{template}"' if template is not None else ""
    with _connect(server_url) as connection:
        connection.execute(f'CREATE DATABASE "{name}"{copied}')
    return name


def _drop(server_url: str, name: str) -> None:
    with _connect(server_url) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _disconnect(connection: psycopg.Connection[tuple[object, ...]], name: str) -> None:
    connection.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
        " WHERE datname = %s AND pid <> pg_backend_pid()",
        (name,),
    )


def _worker() -> str:
    return os.environ.get("PYTEST_XDIST_WORKER", "main")


def _schema_mark() -> str:
    """A short hash of every migration, which names the databases kept
    between runs.
    """
    alembic = Path(upgrade_to_head.__code__.co_filename).parent / "alembic"
    digest = hashlib.sha256()
    for path in sorted(alembic.rglob("*.py")):
        digest.update(path.relative_to(alembic).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def _exists(connection: psycopg.Connection[tuple[object, ...]], name: str) -> bool:
    found = connection.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
    return found.fetchone() is not None


def _drop_others(
    connection: psycopg.Connection[tuple[object, ...]], prefix: str, *, keep: str
) -> None:
    """Drop the databases under `prefix` but `keep`: ones a changed migration
    left behind, or a run stopped while building one.
    """
    found = connection.execute(
        "SELECT datname FROM pg_database WHERE starts_with(datname, %s)", (prefix,)
    )
    for (name,) in found.fetchall():
        if name != keep:
            connection.execute(f'ALTER DATABASE "{name}" WITH IS_TEMPLATE false')
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _database(server_url: str, name: str) -> str:
    base, _, query = server_url.partition("?")
    return _plain(base.rsplit("/", 1)[0] + "/" + name + (f"?{query}" if query else ""))


@pytest.fixture
def settings(migrated_database_url: str) -> Settings:
    return Settings.for_tests(
        database_url=migrated_database_url, public_url=APP_URL, forge_public_url=FORGE_URL
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def fake(clock: FakeClock) -> FakeForge:
    """The in-memory forge with two users, `ada` (7) signed in and `bob` (8)."""
    forge = FakeForge(public_url=FORGE_URL, sign_in_redirect_uri=CALLBACK, clock=clock)
    forge.add_user(7, "ada", name="Ada Lovelace", email="ada@example.test")
    forge.add_user(8, "bob")
    forge.signed_in_user_id = 7
    return forge


@pytest.fixture
async def setup(settings: Settings, fake: FakeForge, clock: FakeClock) -> AsyncIterator[Setup]:
    built = Setup.build(
        settings, callback_path=CALLBACK_PATH, forge=fake, clock=clock, keys=key_from_name
    )
    try:
        yield built
    finally:
        await built.stop()


@pytest.fixture
async def setup_with_random_keys(
    settings: Settings, fake: FakeForge, clock: FakeClock
) -> AsyncIterator[Setup]:
    """A setup that files what it names under random keys, as a deployment
    does, so a test can tell a name from the key it is filed under.
    """
    built = Setup.build(
        settings, callback_path=CALLBACK_PATH, forge=fake, clock=clock, keys=random_key
    )
    try:
        yield built
    finally:
        await built.stop()


@pytest.fixture
def held_setup(setup: Setup) -> Iterator[Setup]:
    """`setup`, held as the process's own for the test, so an action called
    with no setup uses it. Let go when the test ends, passed or failed.
    """
    hold(setup)
    try:
        yield setup
    finally:
        release()


@pytest.fixture
def held_setup_with_random_keys(setup_with_random_keys: Setup) -> Iterator[Setup]:
    """`setup_with_random_keys`, held as the process's own for the test, as
    `held_setup` holds `setup`.
    """
    hold(setup_with_random_keys)
    try:
        yield setup_with_random_keys
    finally:
        release()


@pytest.fixture
async def ctx(setup: Setup) -> AsyncIterator[Context]:
    """One unit of work, committed when the test ends."""
    async with setup.unit_of_work() as context:
        yield context


async def prepared(
    setup: Setup, organiser: Organiser, task: TaskId, result: Published | Draft | Preparing
) -> Published | Draft:
    """Finish a fixture's background preparation, preserving its exact save answer."""
    from pydantic import TypeAdapter

    from forge.services.task_save import preparing
    from forge.services.task_save.records import Preparing, Published

    if not isinstance(result, Preparing):
        return result
    await setup.settle()
    state = await preparing.read(setup, organiser, task)
    assert state.status == "ready", state.reason
    return TypeAdapter(Published).validate_python(state.result)


def request_of(files: Mapping[str, bytes]) -> dict[str, Any]:
    """The request a workflow's `main.yml` and values file were built from."""
    return read_request(files[MAIN_FILE], files[VALUES_FILE])


def request_text(request: Mapping[str, Any]) -> bytes:
    """A task request as YAML text, as a test edits one."""
    return dump_yaml(request)


def request_in(files: Mapping[str, bytes]) -> bytes:
    """The request a task's files were built from, as YAML text."""
    return request_text(read_task(files.get(TASK_FILE)).request)


async def head_request(setup: Setup, task: TaskId) -> bytes:
    """The task's request at its head, as YAML text."""
    head = await setup.forge.content.list_files(PLATFORM, task)
    files = {
        path: (await setup.forge.content.read_file(PLATFORM, task, path)).content
        for path in FORGE_PATHS
        if path in head.tokens
    }
    return request_in(files)


async def job_ports(
    setup: Setup, task: TaskId, path: str, step: str, at: VersionId | None = None
) -> dict[str, Any]:
    """Each port's value the task's own job for `step` is given in its file
    `path`, at `at` or the head."""
    content = (await setup.forge.content.read_file(PLATFORM, task, path, at=at)).content
    jobs = load_mapping(path, content)["jobs"]
    [job] = [job for job in jobs.values() if job.get("name") == step]
    [prep] = [each for each in job["steps"] if each.get("id") == "prep"]
    return {
        name.removeprefix(PORT_ENV): exact_json.loads(value)
        for name, value in prep["env"].items()
        if name.startswith(PORT_ENV)
    }


async def save_task(
    setup: Setup,
    organiser: Organiser,
    task: TaskId,
    changes: Mapping[str, Edit],
    **options: Any,
) -> Published | Draft | Preparing:
    """`task_save.save` as a test writes it: a `task.yaml` edit among
    `changes` is the whole task request as YAML text, saved as the request,
    with the head's token when the edit names that file's token at the head,
    else the token it names."""
    from forge.services import task_files, task_save
    from forge.services.task_save import RequestEdit

    rest = dict(changes)
    edit = rest.pop(TASK_FILE, None)
    if edit is not None:
        head = await setup.forge.content.list_files(PLATFORM, task)
        token = edit.token
        if token == head.tokens.get(TASK_FILE):
            token = task_files.request_token(head)
        assert isinstance(edit.content, bytes)
        request = load_mapping(TASK_FILE, edit.content)
        options["request"] = RequestEdit(request, token or ConflictToken(""))
    return await task_save.save(setup, organiser, task, rest, **options)

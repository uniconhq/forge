"""The migration brings an empty database to the schema the tables declare,
with exactly the tables the package owns, and every revision goes down and
up again one step at a time, back to nothing and an activation job and a
grading row made by a submit included. A grading row round-trips with its
result, its numbers exactly as written; the rows of states that are gone are
moved to the ones that stand for them; and the task format's revision keeps
one grading per submission and attempt, its result emptied, and gives
extensions their tasks; a submission staff cancelled before cancels
carried a sentence is given a stock one; and entrants take the place of
contestants and teams, the rows that named their workspaces gone with
them, an organiser's invite kept; and a run that reports once drops the
steps' tables, a row's run user and the org's CI state, and brings them
back empty; and the org accounts go, each org keeping a row of its own, and
come back empty.
"""

import base64
import json
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError

from forge.db.migrations import alembic_config, downgrade_to_base, upgrade_to_head
from forge.db.tables import Grading, Org, metadata
from forge.runtime.setup import Setup
from forge.settings import TEST_KEY, decode_key

STOCK_REASON = "The organisers cancelled this grading."
"""The sentence revision 0014 gives a submission staff cancelled before
revision 0013."""

TABLES = {
    "sessions",
    "entrants",
    "entrant_members",
    "gradings",
    "uploads",
    "orgs",
    "names",
    "invites",
    "marks",
    "regrades",
    "step_outputs",
    "releases",
    "entries",
    "hold_ends",
    "workflow_yanks",
    "part_uploads",
    "environment_preparations",
}


@pytest.fixture
def migrated_database_url(private_migrated_database_url: str) -> str:
    """These tests move the schema up and down, so each has a database of
    its own rather than the one the process's other tests share.
    """
    return private_migrated_database_url


def test_the_schema_has_exactly_the_tables_the_package_owns(migrated_database_url: str) -> None:
    engine = create_engine(migrated_database_url)
    names = set(inspect(engine).get_table_names()) - {"alembic_version"}
    engine.dispose()
    assert names == TABLES


def test_the_migration_matches_the_tables(migrated_database_url: str) -> None:
    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        differences = compare_metadata(context, metadata)
    engine.dispose()
    assert differences == []


def test_the_migration_rolls_back(migrated_database_url: str) -> None:
    downgrade_to_base(migrated_database_url)
    engine = create_engine(migrated_database_url)
    assert set(inspect(engine).get_table_names()) - {"alembic_version"} == set()
    engine.dispose()
    upgrade_to_head(migrated_database_url)


def test_the_migration_rolls_back_over_an_activation_and_a_submission_place_job(
    migrated_database_url: str,
) -> None:
    command.downgrade(alembic_config(migrated_database_url), "0006")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO provisioning (id, kind, target_id, last_step) "
                "VALUES (gen_random_uuid(), 'activation', 'acme/spring/sum', 'activate'), "
                "(gen_random_uuid(), 'submission_place', 'x/acme/spring/sum', NULL)"
            )
        )
    engine.dispose()

    command.downgrade(alembic_config(migrated_database_url), "0002")
    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        jobs = connection.execute(text("SELECT kind, last_step FROM provisioning")).all()
    engine.dispose()
    assert [tuple(job) for job in jobs] == [("registration", "register")]
    downgrade_to_base(migrated_database_url)
    upgrade_to_head(migrated_database_url)


async def test_a_grading_row_round_trips_with_its_result_exactly(setup: Setup) -> None:
    result = {
        "schema_version": 5,
        "stopped": None,
        "tests": [
            {
                "test": "main/1",
                "outcome": "accepted",
                "values": {"score": Decimal("1.0000000000000000001"), "time_ms": 12},
            }
        ],
        "values": {"fraction": Decimal("0.1"), "log": ""},
        "run_log": None,
        "error": None,
    }
    async with setup.unit_of_work() as ctx:
        row = Grading(
            task_id="acme/spring/sum",
            workspace_id="acme/spring/@u7",
            submission_id="acme/spring/@u7/sum#1",
            submission_number=1,
            submission_version="c" * 40,
            submitted_at=datetime.now(UTC),
            publication_id="acme/spring/sum#1",
            idempotency_key="key-12345678",
            status="done",
            result=result,
            run_id="12/3",
            finished_at=datetime.now(UTC),
        )
        ctx.db.add(row)
        await ctx.db.flush()
        row_id = row.id
    async with setup.unit_of_work() as ctx:
        found = await ctx.db.get(Grading, row_id)
        stored: str = (
            await ctx.db.execute(text("SELECT result #>> '{tests,0,values,score}' FROM gradings"))
        ).scalar_one()
    assert found is not None and found.result is not None
    assert found.result == result
    score = found.result["tests"][0]["values"]["score"]
    assert isinstance(score, Decimal) and score > 1
    assert str(found.result["values"]["fraction"]) == "0.1"
    assert stored == "1.0000000000000000001"
    assert found.run_id == "12/3"


async def test_an_org_carries_its_ciphertext(setup: Setup) -> None:
    async with setup.unit_of_work() as ctx:
        ctx.db.add(Org(id="acme", event_secret=b"\x02"))
    async with setup.unit_of_work() as ctx:
        org = (await ctx.db.execute(select(Org))).scalar_one()
    assert (org.id, org.event_secret) == ("acme", b"\x02")
    assert org.created_at is not None


async def test_a_time_reads_back_in_utc_whatever_zone_the_server_is_in(setup: Setup) -> None:
    async with setup.unit_of_work() as ctx:
        zone: str = (await ctx.db.execute(text("SHOW TimeZone"))).scalar_one()
        ctx.db.add(Org(id="acme", event_secret=b""))
    async with setup.unit_of_work() as ctx:
        org = (await ctx.db.execute(select(Org))).scalar_one()

    assert zone == "UTC"
    assert org.created_at.utcoffset() == timedelta(0)


def _grading(
    connection: Any,
    status: str,
    wait_reason: str | None,
    key: str | None,
    number: int = 0,
    *,
    stage: str | None = "default",
) -> None:
    """A grading row, with a `wait_reason` only on a schema from before
    revision 0007, which still has one, and a `stage` only on a schema from
    before revision 0012.
    """
    columns = ", wait_reason" if wait_reason is not None else ""
    values = ", :reason" if wait_reason is not None else ""
    if stage is not None:
        columns += ", stage"
        values += ", :stage"
    connection.execute(
        text(
            "INSERT INTO gradings (id, task_id, workspace_id, submission_id, submission_number, "
            f"submission_version, submitted_at, publication_id, status{columns}, "
            "idempotency_key) VALUES (gen_random_uuid(), 'acme/spring/sum', 'acme/spring/@u7', "
            "'acme/spring/@u7/sum#' || :number, :number, 'c', now(), 'acme/spring/sum#1', "
            f":status{values}, :key)"
        ),
        {
            "number": number or (1 if key else 2),
            "status": status,
            "reason": wait_reason,
            "key": key,
            "stage": stage,
        },
    )


def test_a_name_is_of_one_of_the_three_kinds(migrated_database_url: str) -> None:
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO names (id, kind, parent, name) VALUES ('k1', 'org', '', 'acme')")
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            text("INSERT INTO names (id, kind, parent, name) VALUES ('k2', 'contests', '', 'x')")
        )
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM names WHERE id = 'k1'"))
    engine.dispose()


def test_a_key_is_unique_for_a_workspace_and_task(migrated_database_url: str) -> None:
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "queued", None, "key-12345678", 1, stage=None)
    with pytest.raises(IntegrityError), engine.begin() as connection:
        _grading(connection, "queued", None, "key-12345678", 9, stage=None)
    engine.dispose()


def test_a_submission_has_one_grading_per_attempt(migrated_database_url: str) -> None:
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "done", None, None, 1, stage=None)
    with pytest.raises(IntegrityError), engine.begin() as connection:
        _grading(connection, "queued", None, None, 1, stage=None)
    engine.dispose()


def test_a_grading_row_is_a_submissions_and_only_a_save_has_none(
    migrated_database_url: str,
) -> None:
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "done", None, None, 1, stage=None)
        _row(connection, pipeline="'save'")
    for given in (
        {"pipeline": "'grading'", **SUBMISSION},
        {"pipeline": "'grading'"},
        {"pipeline": "'save'"},
        {"pipeline": "'save'", **SUBMISSION},
        {"pipeline": "'early'", **SUBMISSION, "submission_number": "2"},
        {"pipeline": "'late'", **SUBMISSION, "submission_number": "2"},
    ):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            _row(connection, **given)
    engine.dispose()


def test_going_back_from_pipelines_deletes_what_was_a_late_or_save_rows(
    migrated_database_url: str,
) -> None:
    early, save = "'00000000-0000-0000-0000-000000000001'", "'00000000-0000-0000-0000-000000000002'"
    made, kept = "'00000000-0000-0000-0000-0000000000a1'", "'00000000-0000-0000-0000-0000000000a2'"
    command.downgrade(alembic_config(migrated_database_url), "0035")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _row(connection, id=early, **SUBMISSION)
        _row(connection, id=save, pipeline="'save'")
        for grading in (early, save):
            connection.execute(
                text(
                    "INSERT INTO grading_steps (grading_id, step, pipeline, token_hash, "
                    f"expires_at) VALUES ({grading}, 'compile', 'early', '\\x00', now())"
                )
            )
        for output, grading, key in ((made, save, "k1"), (kept, early, "k2")):
            connection.execute(
                text(
                    "INSERT INTO step_outputs (id, org_id, key, pipeline, reusable, grading_id, "
                    "step, outputs, files, measured_at) VALUES "
                    f"({output}, 'acme', '{key}', 'early', true, {grading}, 'compile', '{{}}', "
                    "'{}', now())"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO grading_reuses (grading_id, key, output_id) "
                    f"VALUES ({early}, '{key}', {output})"
                )
            )
    engine.dispose()

    command.downgrade(alembic_config(migrated_database_url), "0023")

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        found: dict[str, list[str]] = {
            table: list(connection.execute(text(f"SELECT {column} FROM {table}")).scalars())
            for table, column in (
                ("gradings", "id::text"),
                ("grading_steps", "grading_id::text"),
                ("step_outputs", "id::text"),
                ("grading_reuses", "key"),
            )
        }
    engine.dispose()
    assert found == {
        "gradings": [early.strip("'")],
        "grading_steps": [early.strip("'")],
        "step_outputs": [kept.strip("'")],
        "grading_reuses": ["k2"],
    }
    upgrade_to_head(migrated_database_url)


SUBMISSION = {
    "workspace_id": "'acme/spring/@u7'",
    "submission_id": "'acme/spring/@u7/sum#1'",
    "submission_number": "1",
    "submission_version": "'c'",
    "submitted_at": "now()",
}


def _row(connection: Any, **given: str) -> None:
    """A grading row of acme/spring/sum, queued, with each column `given`
    as SQL."""
    values = {
        "id": "gen_random_uuid()",
        "task_id": "'acme/spring/sum'",
        "publication_id": "'acme/spring/sum#1'",
        "status": "'queued'",
        **given,
    }
    connection.execute(
        text(f"INSERT INTO gradings ({', '.join(values)}) VALUES ({', '.join(values.values())})")
    )


def test_going_back_from_submissions_keeps_the_rows_within_the_old_checks(
    migrated_database_url: str,
) -> None:
    command.downgrade(alembic_config(migrated_database_url), "0006")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "system_error", "The CI refused the start: no machine.", "k-1234567")
        _grading(connection, "queued", "ci_unavailable", None)
    engine.dispose()

    command.downgrade(alembic_config(migrated_database_url), "0003")
    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT submission_id, status, wait_reason FROM gradings ORDER BY submission_id")
        ).all()
        columns = {column["name"] for column in inspect(connection).get_columns("gradings")}
    engine.dispose()
    assert [tuple(row) for row in rows] == [
        ("acme/spring/@u7/sum#1", "failed", None),
        ("acme/spring/@u7/sum#2", "queued", "ci_unavailable"),
    ]
    assert not columns & {"task_id", "submission_number", "idempotency_key", "submitted_at"}

    command.upgrade(alembic_config(migrated_database_url), "0017")
    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        found = connection.execute(
            text(
                "SELECT task_id, submission_number, submission_version FROM gradings "
                "ORDER BY submission_number"
            )
        ).all()
    engine.dispose()
    assert [tuple(row) for row in found] == [
        ("acme/spring/sum", 1, ""),
        ("acme/spring/sum", 2, ""),
    ]


def test_a_grading_from_before_dispatch_entered_the_queue_when_it_was_made(
    migrated_database_url: str,
) -> None:
    command.downgrade(alembic_config(migrated_database_url), "0004")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "queued", None, "k-1234567")
    engine.dispose()

    command.upgrade(alembic_config(migrated_database_url), "0005")
    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        found = connection.execute(
            text(
                "SELECT queued_at = created_at, start_failures, retry_at, requeues, progress "
                "FROM gradings"
            )
        ).one()
    engine.dispose()
    assert tuple(found) == (True, 0, None, 0, None)

    command.downgrade(alembic_config(migrated_database_url), "0004")
    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        columns = {column["name"] for column in inspect(connection).get_columns("gradings")}
    engine.dispose()
    assert not columns & {"queued_at", "start_failures", "retry_at", "requeues", "progress"}


def test_names_and_keys_refuse_a_database_that_already_has_orgs(
    migrated_database_url: str,
) -> None:
    command.downgrade(alembic_config(migrated_database_url), "0005")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO org_accounts (id, org_name, username, forge_token, ci_token, "
                "event_secret) VALUES (gen_random_uuid(), 'acme', 'acme-account', "
                "'x', 'x', 'x')"
            )
        )
    engine.dispose()

    with pytest.raises(RuntimeError, match="Reset the database"):
        command.upgrade(alembic_config(migrated_database_url), "0006")

    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM org_accounts"))
    engine.dispose()
    upgrade_to_head(migrated_database_url)


def test_the_states_that_are_gone_become_the_ones_that_stand_for_them(
    migrated_database_url: str,
) -> None:
    command.downgrade(alembic_config(migrated_database_url), "0006")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "dispatching", "The CI did not answer.", "k-1234567", 1)
        _grading(connection, "failed", "The CI did not answer.", "k-7654321", 2)
        _grading(connection, "queued", "The CI did not answer.", "k-0000000", 3)
        connection.execute(
            text(
                "INSERT INTO uploads (id, owner_user_id, purpose, object_key, filename, "
                "declared_size, actual_size, digest, status, consumed_by, expires_at) "
                "VALUES (gen_random_uuid(), 8, 'submission', 'uploads/1', 'main.py', 3, 3, "
                "sha256('abc'), 'expired', NULL, now()), "
                "(gen_random_uuid(), 8, 'submission', 'uploads/2', 'used.py', 3, 3, "
                "sha256('def'), 'consumed', 'acme/spring/@u8/sum#1', now())"
            )
        )
    engine.dispose()

    command.upgrade(alembic_config(migrated_database_url), "0017")
    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        gradings = connection.execute(
            text("SELECT status, finished_at IS NOT NULL FROM gradings ORDER BY submission_number")
        ).all()
        uploads: list[str] = list(connection.execute(text("SELECT status FROM uploads")).scalars())
    engine.dispose()
    assert [tuple(row) for row in gradings] == [("system_error", True)] * 3
    # The one a submission took is the record of what was submitted and
    # stays; the one that only lapsed named bytes in a bucket nothing reads
    # after 0009, and 'consumed' is the word 0007 gave it, so it goes.
    assert uploads == ["consumed"]


def _revisions(database_url: str) -> list[str]:
    """Every revision, oldest first."""
    script = ScriptDirectory.from_config(alembic_config(database_url))
    return [revision.revision for revision in reversed(list(script.walk_revisions()))]


def test_every_revision_goes_down_and_up_again_one_step_at_a_time(
    migrated_database_url: str,
) -> None:
    config = alembic_config(migrated_database_url)
    revisions = _revisions(migrated_database_url)
    assert revisions[:12] == [f"{number:04}" for number in range(1, 13)]

    for revision in reversed(["base", *revisions[:-1]]):
        command.downgrade(config, revision)
    for revision in revisions:
        command.upgrade(config, revision)

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        differences = compare_metadata(context, metadata)
    engine.dispose()
    assert differences == []


def _columns(database_url: str, table: str) -> set[str]:
    engine = create_engine(database_url)
    with engine.connect() as connection:
        found = {column["name"] for column in inspect(connection).get_columns(table)}
    engine.dispose()
    return found


def test_the_task_format_keeps_one_grading_per_attempt_and_empties_its_result(
    migrated_database_url: str,
) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0011")
    assert "stage" in _columns(migrated_database_url, "gradings")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "done", None, "key-12345678", 1)
        _grading(connection, "done", None, None, 1, stage="final")
        connection.execute(text("""UPDATE gradings SET verdict = '{"outcome": "accepted"}'"""))
    engine.dispose()

    command.upgrade(config, "0012")

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT submission_number, idempotency_key, status, result FROM gradings")
        ).all()
    engine.dispose()
    assert [tuple(row) for row in rows] == [(1, "key-12345678", "done", None)]
    assert not {"stage", "verdict"} & _columns(migrated_database_url, "gradings")
    assert "extension_tasks" in _columns(migrated_database_url, "contestants")
    assert {"time_extension_seconds", "extension_tasks"} <= _columns(migrated_database_url, "teams")

    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(text("""UPDATE gradings SET result = '{"schema_version": 5}'"""))
    engine.dispose()
    command.downgrade(config, "0011")

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        back = connection.execute(text("SELECT stage, verdict FROM gradings")).all()
    engine.dispose()
    assert [tuple(row) for row in back] == [("default", None)]
    assert "result" not in _columns(migrated_database_url, "gradings")
    assert "extension_tasks" not in _columns(migrated_database_url, "contestants")
    assert not {"time_extension_seconds", "extension_tasks"} & _columns(
        migrated_database_url, "teams"
    )
    # The stage is back in the key, so another stage of the same attempt goes in.
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        _grading(connection, "queued", None, None, 1, stage="final")
    engine.dispose()
    upgrade_to_head(migrated_database_url)


def test_a_submission_staff_cancelled_before_reasons_is_given_the_stock_one(
    migrated_database_url: str,
) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0013")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        for number, attempt, status, reason in (
            (1, 1, "cancelled", None),
            (1, 2, "done", None),
            (2, 1, "cancelled", None),
            (3, 1, "cancelled", "The checker broke on this one."),
        ):
            connection.execute(
                text(
                    "INSERT INTO gradings (id, task_id, workspace_id, submission_id, "
                    "submission_number, submission_version, submitted_at, publication_id, "
                    "attempt, status, cancel_reason) VALUES (gen_random_uuid(), "
                    "'acme/spring/sum', 'acme/spring/@u7', 'acme/spring/@u7/sum#' || :number, "
                    ":number, 'c', now(), 'acme/spring/sum#1', :attempt, :status, :reason)"
                ),
                {"number": number, "attempt": attempt, "status": status, "reason": reason},
            )
    engine.dispose()

    def reasons() -> list[tuple[Any, ...]]:
        engine = create_engine(migrated_database_url)
        with engine.connect() as connection:
            found = connection.execute(
                text(
                    "SELECT submission_number, attempt, cancel_reason FROM gradings "
                    "ORDER BY submission_number, attempt"
                )
            ).all()
        engine.dispose()
        return [tuple(row) for row in found]

    command.upgrade(config, "0014")

    # The latest attempts staff cancelled have a sentence; one a later attempt replaced has none.
    assert reasons() == [
        (1, 1, None),
        (1, 2, None),
        (2, 1, STOCK_REASON),
        (3, 1, "The checker broke on this one."),
    ]
    command.downgrade(config, "0013")
    assert reasons() == [
        (1, 1, None),
        (1, 2, None),
        (2, 1, None),
        (3, 1, "The checker broke on this one."),
    ]
    upgrade_to_head(migrated_database_url)


def test_going_back_from_over_the_limit_cancels_saying_why(migrated_database_url: str) -> None:
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        for attempt, status, limit in ((1, "system_error", None), (2, "over_limit", 10)):
            connection.execute(
                text(
                    "INSERT INTO gradings (id, task_id, workspace_id, submission_id, "
                    "submission_number, submission_version, submitted_at, publication_id, "
                    "attempt, status, submission_limit) VALUES (gen_random_uuid(), "
                    "'acme/spring/sum', 'acme/spring/@u7', 'acme/spring/@u7/sum#1', 1, 'c', "
                    "now(), 'acme/spring/sum#1', :attempt, :status, :limit)"
                ),
                {"attempt": attempt, "status": status, "limit": limit},
            )
    engine.dispose()

    command.downgrade(alembic_config(migrated_database_url), "0019")

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        found = connection.execute(
            text("SELECT attempt, status, cancel_reason FROM gradings ORDER BY attempt")
        ).all()
    engine.dispose()
    # Void as it was: a cancel with a sentence its contestant reads.
    assert [tuple(row) for row in found] == [
        (1, "system_error", None),
        (2, "cancelled", "Not graded: you had reached the limit of 10 submissions for this task."),
    ]
    upgrade_to_head(migrated_database_url)


SIGNED_IN_AT = datetime(2026, 10, 1, 9, 30, tzinfo=UTC)


def _sealed(plaintext: bytes) -> bytes:
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(decode_key(SecretStr(TEST_KEY))).encrypt(nonce, plaintext, None)


def _opened(blob: bytes) -> bytes:
    return AESGCM(decode_key(SecretStr(TEST_KEY))).decrypt(blob[:12], blob[12:], None)


def _accounts_before_the_state(database_url: str, token: bytes) -> None:
    """Two org accounts as revision 0016 holds them: one signed in at the CI
    with `token` sealed under the test key, one not signed in yet.
    """
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO org_accounts (id, org_id, forge_user_id, username, forge_token, "
                "ci_token, ci_user_id, event_secret, ci_signed_in_at) VALUES "
                "(gen_random_uuid(), 'acme', 9, 'acme-account', :forge, :ci, 4, :secret, :at), "
                "(gen_random_uuid(), 'beta', NULL, 'beta-account', '', '', NULL, :secret, NULL)"
            ),
            {
                "forge": _sealed(b"forge-token-acme"),
                "ci": _sealed(token),
                "secret": _sealed(b"secret"),
                "at": SIGNED_IN_AT,
            },
        )
    engine.dispose()


def _rows(database_url: str, columns: str) -> dict[str, Any]:
    engine = create_engine(database_url)
    with engine.connect() as connection:
        found = connection.execute(
            text(f"SELECT org_id, {columns} FROM org_accounts ORDER BY org_id")
        ).mappings()
        rows = {row["org_id"]: dict(row) for row in found}
    engine.dispose()
    return rows


def test_the_ci_credentials_move_into_one_state_and_back_with_the_same_token(
    migrated_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNICON_TOKEN_ENCRYPTION_KEY", TEST_KEY)
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0016")
    _accounts_before_the_state(migrated_database_url, b"ci-token-acme")

    # 0040 drops the state again, so it is read just before.
    command.upgrade(config, "0039")

    moved = _rows(migrated_database_url, "ci_state")
    assert json.loads(_opened(moved["acme"]["ci_state"])) == {
        "user_id": 4,
        "token": "ci-token-acme",
        "signed_in_at": SIGNED_IN_AT.isoformat(),
        "account_id": 9,
    }
    assert moved["beta"]["ci_state"] == b""
    assert {"ci_token", "ci_user_id", "ci_signed_in_at"} & _columns(
        migrated_database_url, "org_accounts"
    ) == set()

    command.downgrade(config, "0016")

    back = _rows(migrated_database_url, "ci_token, ci_user_id, ci_signed_in_at")
    assert _opened(back["acme"]["ci_token"]) == b"ci-token-acme"
    assert (back["acme"]["ci_user_id"], back["acme"]["ci_signed_in_at"]) == (4, SIGNED_IN_AT)
    assert (back["beta"]["ci_token"], back["beta"]["ci_user_id"]) == (b"", None)
    assert back["beta"]["ci_signed_in_at"] is None
    assert "ci_state" not in _columns(migrated_database_url, "org_accounts")
    command.upgrade(config, "head")


def test_without_the_key_a_token_is_not_moved_and_nothing_changes(
    migrated_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UNICON_TOKEN_ENCRYPTION_KEY", raising=False)
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0016")
    _accounts_before_the_state(migrated_database_url, b"ci-token-acme")

    with pytest.raises(RuntimeError, match="UNICON_TOKEN_ENCRYPTION_KEY"):
        command.upgrade(config, "head")

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() == "0016"
    engine.dispose()
    kept = _rows(migrated_database_url, "ci_token")
    assert _opened(kept["acme"]["ci_token"]) == b"ci-token-acme"
    monkeypatch.setenv("UNICON_TOKEN_ENCRYPTION_KEY", TEST_KEY)
    command.upgrade(config, "head")


OTHER_KEY = base64.urlsafe_b64encode(b"\x01" * 32).decode().rstrip("=")


def _revision(database_url: str) -> str | None:
    engine = create_engine(database_url)
    with engine.connect() as connection:
        found = MigrationContext.configure(connection).get_current_revision()
    engine.dispose()
    return found


def test_a_wrong_key_moves_nothing_in_either_direction(
    migrated_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0016")
    _accounts_before_the_state(migrated_database_url, b"ci-token-acme")

    monkeypatch.setenv("UNICON_TOKEN_ENCRYPTION_KEY", OTHER_KEY)
    with pytest.raises(RuntimeError, match="does not open"):
        command.upgrade(config, "head")
    assert _revision(migrated_database_url) == "0016"

    monkeypatch.setenv("UNICON_TOKEN_ENCRYPTION_KEY", TEST_KEY)
    command.upgrade(config, "0017")
    monkeypatch.setenv("UNICON_TOKEN_ENCRYPTION_KEY", OTHER_KEY)
    with pytest.raises(RuntimeError, match="does not open"):
        command.downgrade(config, "0016")
    assert _revision(migrated_database_url) == "0017"


def test_going_back_without_the_key_moves_nothing(
    migrated_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0016")
    _accounts_before_the_state(migrated_database_url, b"ci-token-acme")
    monkeypatch.setenv("UNICON_TOKEN_ENCRYPTION_KEY", TEST_KEY)
    command.upgrade(config, "0017")

    monkeypatch.delenv("UNICON_TOKEN_ENCRYPTION_KEY")
    with pytest.raises(RuntimeError, match="UNICON_TOKEN_ENCRYPTION_KEY"):
        command.downgrade(config, "0016")

    assert _revision(migrated_database_url) == "0017"
    assert _rows(migrated_database_url, "ci_state")["acme"]["ci_state"] != b""


def test_entrants_take_the_place_of_contestants_and_teams_and_what_named_them_goes(
    migrated_database_url: str,
) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0017")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO contestants (id, contest_id, user_id, status, registered_at) "
                "VALUES (gen_random_uuid(), 'acme/spring', 8, 'approved', now())"
            )
        )
        _grading(connection, "done", None, "k-1234567", stage=None)
        connection.execute(
            text(
                "INSERT INTO marks (id, workspace_id, task_id, submission_number, marked_by) "
                "VALUES (gen_random_uuid(), 'acme/spring/@u7', 'acme/spring/sum', 1, 7)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO uploads (id, owner_user_id, purpose, task_id, filename, size, "
                "digest, status, expires_at) VALUES "
                "(gen_random_uuid(), 8, 'submission', 'acme/spring/sum', 'main.py', 3, "
                "'abc', 'verified', now()), "
                "(gen_random_uuid(), 7, 'task_file', 'acme/spring/sum', 'input', 3, "
                "'def', 'verified', now())"
            )
        )
        connection.execute(
            text(
                "INSERT INTO invites (id, scope, grants, username, user_id, invited_by_user_id, "
                "token_hash, status, expires_at, mail_status) VALUES (gen_random_uuid(), "
                "'acme/spring', 'contestant', 'bob', 8, 7, 'h', 'accepted', now(), 'off')"
            )
        )
    engine.dispose()

    command.upgrade(config, "0018")

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        counts: dict[str, int] = {
            table: connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            for table in ("gradings", "marks", "entrants", "entrant_members")
        }
        purposes: list[str] = list(
            connection.execute(text("SELECT purpose FROM uploads")).scalars()
        )
        kept = connection.execute(text("SELECT grants, entrant_id FROM invites")).all()
        names = set(inspect(connection).get_table_names())
    engine.dispose()
    assert counts == {"gradings": 0, "marks": 0, "entrants": 0, "entrant_members": 0}
    assert purposes == ["task_file"]
    assert [tuple(row) for row in kept] == [("contestant", None)]
    assert not names & {"contestants", "teams", "team_members"}


def test_going_back_from_entrants_drops_a_members_invite_and_brings_the_tables_back_empty(
    migrated_database_url: str,
) -> None:
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO invites (id, scope, grants, username, user_id, invited_by_user_id, "
                "token_hash, status, expires_at, mail_status, entrant_id) VALUES "
                "(gen_random_uuid(), 'acme/spring', 'member', 'bob', 8, 7, 'h1', 'pending', "
                "now(), 'off', gen_random_uuid()), "
                "(gen_random_uuid(), 'acme/spring', 'contestant', 'cyd', 9, 7, 'h2', 'pending', "
                "now(), 'off', NULL)"
            )
        )
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(
                text(
                    "INSERT INTO invites (id, scope, grants, username, user_id, "
                    "invited_by_user_id, token_hash, status, expires_at, mail_status) "
                    "VALUES (gen_random_uuid(), 'acme/spring', 'member', 'dee', 10, 7, "
                    "'h3', 'pending', now(), 'off')"
                )
            )
    engine.dispose()

    command.downgrade(alembic_config(migrated_database_url), "0017")

    engine = create_engine(migrated_database_url)
    with engine.connect() as connection:
        grants: list[str] = list(connection.execute(text("SELECT grants FROM invites")).scalars())
        contestants: int = connection.execute(text("SELECT count(*) FROM contestants")).scalar_one()
    engine.dispose()
    assert (grants, contestants) == (["contestant"], 0)
    upgrade_to_head(migrated_database_url)


def test_submission_reuse_migration_copies_another_submissions_pinned_measurement(
    migrated_database_url: str,
) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0032")
    engine = create_engine(migrated_database_url)
    first = "00000000-0000-0000-0000-000000000001"
    second = "00000000-0000-0000-0000-000000000002"
    output = "00000000-0000-0000-0000-000000000003"
    with engine.begin() as connection:
        _row(connection, id=f"'{first}'", **SUBMISSION)
        _row(
            connection,
            id=f"'{second}'",
            **{**SUBMISSION, "submission_id": "'acme/spring/@u7/sum#2'", "submission_number": "2"},
        )
        connection.execute(
            text("""
            INSERT INTO step_outputs
              (id, org_id, key, pipeline, reusable, grading_id, step, outputs, files, measured_at)
            VALUES (:id, 'acme', 'same-code', 'early', true, :grading, 'solution',
                    '{"time_ms": "17"}', '{"out": {"object": "kept-object"}}', now())
        """),
            {"id": output, "grading": first},
        )
        connection.execute(
            text(
                "INSERT INTO grading_reuses (grading_id,key,output_id) VALUES "
                "(:grading,'same-code',:output)"
            ),
            {"grading": second, "output": output},
        )
    command.upgrade(config, "0035")
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT id::text,submission_id,outputs,files FROM step_outputs "
                "WHERE reusable ORDER BY submission_id"
            )
        ).all()
        assert [row.submission_id for row in rows] == [
            "acme/spring/@u7/sum#1",
            "acme/spring/@u7/sum#2",
        ]
        assert rows[0].id == output and rows[1].id != output
        assert all(row.outputs == {"time_ms": "17"} for row in rows)
        assert all(row.files == {"out": {"object": "kept-object"}} for row in rows)
        assert (
            connection.scalar(
                text("SELECT output_id::text FROM grading_reuses WHERE grading_id=:grading"),
                {"grading": second},
            )
            == output
        )
    engine.dispose()


def test_no_reuse_keeps_each_output_and_drops_the_keys_and_the_pins(
    migrated_database_url: str,
) -> None:
    # #625: what a step did stays its grading's, and nothing is left to
    # reuse it by.
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0035")
    engine = create_engine(migrated_database_url)
    grading = "00000000-0000-0000-0000-000000000001"
    output = "00000000-0000-0000-0000-000000000003"
    with engine.begin() as connection:
        _row(connection, id=f"'{grading}'", **SUBMISSION)
        connection.execute(
            text("""
            INSERT INTO step_outputs
              (id, org_id, submission_id, key, pipeline, reusable, grading_id, step,
               outputs, files, measured_at)
            VALUES (:id, 'acme', 'acme/spring/@u7/sum#1', 'k', 'early', true, :grading,
                    'solution', '{"time_ms": "17"}', '{}', now())
        """),
            {"id": output, "grading": grading},
        )
    command.upgrade(config, "head")
    found = inspect(engine)
    columns = {column["name"] for column in found.get_columns("step_outputs")}
    tables = set(found.get_table_names())
    with engine.connect() as connection:
        kept = connection.execute(text("SELECT id::text, outputs FROM step_outputs")).all()
    engine.dispose()
    assert kept == [(output, {"time_ms": "17"})]
    assert not columns & {"org_id", "submission_id", "key", "reusable"}
    assert "grading_reuses" not in tables


def test_a_grading_keeps_one_output_per_item(migrated_database_url: str) -> None:
    # #625: a second output for the same step and run of a grading is
    # refused, a step done once, with no run, among them.
    engine = create_engine(migrated_database_url)
    grading = "00000000-0000-0000-0000-000000000001"
    insert = text("""
        INSERT INTO step_outputs (id, pipeline, grading_id, step, run, outputs, files, measured_at)
        VALUES (gen_random_uuid(), 'grading', :grading, :step, :run, '{}', '{}', now())
    """)
    with engine.begin() as connection:
        _row(connection, id=f"'{grading}'", **SUBMISSION)
        for step, run in (("solution", "r1"), ("solution", "r2"), ("compile", None)):
            connection.execute(insert, {"grading": grading, "step": step, "run": run})
    for step, run in (("solution", "r1"), ("compile", None)):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(insert, {"grading": grading, "step": step, "run": run})
    engine.dispose()


def test_one_row_per_grading_keeps_each_early_row_as_its_gradings_and_drops_each_late_one(
    migrated_database_url: str,
) -> None:
    # #647: a late row goes with its steps and their outputs; going back
    # makes each grading's row an early row again.
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0037")
    engine = create_engine(migrated_database_url)
    early = "00000000-0000-0000-0000-000000000001"
    late = "00000000-0000-0000-0000-000000000002"
    with engine.begin() as connection:
        _row(connection, id=f"'{early}'", **SUBMISSION)
        _row(connection, id=f"'{late}'", pipeline="'late'", early_id=f"'{early}'", **SUBMISSION)
        for grading, pipeline in ((early, "early"), (late, "late")):
            given = {"grading": grading, "pipeline": pipeline}
            connection.execute(
                text(
                    "INSERT INTO grading_steps (grading_id, step, pipeline, token_hash, "
                    "expires_at) VALUES (:grading, 'solution', :pipeline, '\\x00', now())"
                ),
                given,
            )
            connection.execute(
                text(
                    "INSERT INTO step_outputs (id, pipeline, grading_id, step, run, outputs, "
                    "files, measured_at) VALUES (gen_random_uuid(), :pipeline, :grading, "
                    "'solution', 'r1', '{}', '{}', now())"
                ),
                given,
            )

    def rows() -> dict[str, list[tuple[str, str]]]:
        with engine.connect() as connection:
            return {
                table: [
                    (row[0], row[1])
                    for row in connection.execute(text(f"SELECT {column}, pipeline FROM {table}"))
                ]
                for table, column in (
                    ("gradings", "id::text"),
                    ("grading_steps", "grading_id::text"),
                    ("step_outputs", "grading_id::text"),
                )
            }

    command.upgrade(config, "0038")
    assert rows() == {
        table: [(early, "grading")] for table in ("gradings", "grading_steps", "step_outputs")
    }
    assert "early_id" not in {column["name"] for column in inspect(engine).get_columns("gradings")}
    command.downgrade(config, "0037")
    assert rows() == {
        table: [(early, "early")] for table in ("gradings", "grading_steps", "step_outputs")
    }
    engine.dispose()
    upgrade_to_head(migrated_database_url)


def test_a_run_that_reports_once_drops_the_steps_and_the_ci_state_and_brings_them_back_empty(
    migrated_database_url: str,
) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0039")
    engine = create_engine(migrated_database_url)
    dead = {"progress", "log_key", "callback_token_hash"}
    grading = "00000000-0000-0000-0000-000000000001"
    with engine.begin() as connection:
        _row(
            connection,
            id=f"'{grading}'",
            status="'dispatched'",
            run_id="'7'",
            run_user="10001",
            restarts="'6'",
            deadline_at="now()",
            **SUBMISSION,
        )
        connection.execute(
            text(
                "INSERT INTO grading_steps (grading_id, step, pipeline, token_hash, expires_at) "
                "VALUES (:grading, 'solution', 'grading', '\\x00', now())"
            ),
            {"grading": grading},
        )
        connection.execute(
            text(
                "INSERT INTO publication_objects (publication_id, task_id, objects, read_at) "
                "VALUES ('acme/spring/sum#1', 'acme/spring/sum', '{}', now())"
            )
        )
        connection.execute(
            text(
                "INSERT INTO org_accounts (id, org_id, username, forge_token, ci_state, "
                "event_secret) VALUES (gen_random_uuid(), 'acme', 'acme-account', '\\x01', "
                "'\\x03', '\\x02')"
            )
        )

    def state() -> tuple[set[str], set[str], set[str | None], set[str]]:
        found = inspect(engine)
        return (
            {"grading_steps", "publication_objects"} & set(found.get_table_names()),
            {"run_user", "restarts", "deadline_at", "run_number", *dead}
            & {column["name"] for column in found.get_columns("gradings")},
            {index["name"] for index in found.get_indexes("gradings")}
            & {"ix_gradings_run_user", "ix_gradings_status"},
            {"ci_state"} & {column["name"] for column in found.get_columns("org_accounts")},
        )

    command.upgrade(config, "0040")
    assert state() == (
        set(),
        {"run_number"},
        {"ix_gradings_status"},
        set(),
    )
    with engine.connect() as connection:
        kept = connection.execute(text("SELECT id::text, run_id, run_number FROM gradings")).all()
        account: bytes = connection.execute(
            text("SELECT forge_token FROM org_accounts")
        ).scalar_one()
    assert ([tuple(row) for row in kept], account) == ([(grading, "7", None)], b"\x01")

    command.downgrade(config, "0039")
    assert state() == (
        {"grading_steps", "publication_objects"},
        {"run_user", "restarts", "deadline_at", *dead},
        {"ix_gradings_run_user"},
        {"ci_state"},
    )
    with engine.connect() as connection:
        back = connection.execute(
            text("SELECT run_user, restarts, deadline_at FROM gradings")
        ).one()
        steps: int = connection.execute(text("SELECT count(*) FROM grading_steps")).scalar_one()
        objects: int = connection.execute(
            text("SELECT count(*) FROM publication_objects")
        ).scalar_one()
        ci_state: bytes = connection.execute(text("SELECT ci_state FROM org_accounts")).scalar_one()
    assert (tuple(back), steps, objects, ci_state) == ((None, None, None), 0, 0, b"")
    engine.dispose()
    upgrade_to_head(migrated_database_url)


def test_the_org_accounts_go_and_come_back_empty(migrated_database_url: str) -> None:
    config = alembic_config(migrated_database_url)
    command.downgrade(config, "0040")
    engine = create_engine(migrated_database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO org_accounts (id, org_id, username, forge_token, event_secret) "
                "VALUES (gen_random_uuid(), 'acme', 'acme-account', '\\x01', '\\x02')"
            )
        )

    def tables() -> set[str]:
        return {"org_accounts", "orgs"} & set(inspect(engine).get_table_names())

    command.upgrade(config, "0041")
    assert tables() == {"orgs"}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM orgs")).scalar_one() == 0

    command.downgrade(config, "0040")
    assert tables() == {"org_accounts"}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM org_accounts")).scalar_one() == 0
    engine.dispose()
    upgrade_to_head(migrated_database_url)

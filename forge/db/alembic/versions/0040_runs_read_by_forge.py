"""Forge reads a grading's run once it has ended: `grading_steps` and
`publication_objects` go, and on `gradings` the run's user with its index
and sequence, `restarts`, `deadline_at`, `progress`, `log_key` and
`callback_token_hash`; `run_number` comes, the run's number among its
task's runs, and an index on `status` for the rows the sweep reads. A
`score` row runs a grading's or a save's value programs (Open question
27): it names the row it scores in `scored_id` and the check in
`scored_check`, and has no submission. What an org account held at the
CI, `ci_state`, goes. Nothing is moved: what was there is dropped.

Going back brings each back empty, and deletes every score row.

Revision ID: 0040
Revises: 0039
Create Date: 2026-11-13 00:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UNFINISHED = "run_user is not null and status in ('queued', 'dispatched', 'running')"
SWEPT = "status in ('queued', 'dispatched', 'running', 'system_error')"
PIPELINES = "pipeline in ('save', 'grading', 'score')"
TWO = "pipeline in ('save', 'grading')"
SUBMISSION = (
    "(pipeline = 'grading') = (submission_id is not null) and (pipeline <> 'grading' or ("
    "workspace_id is not null and submission_number is not null "
    "and submission_version is not null and submitted_at is not null))"
)
SAVE_SUBMISSION = (
    "(pipeline = 'save') = (submission_id is null) and (pipeline = 'save' or ("
    "workspace_id is not null and submission_number is not null "
    "and submission_version is not null and submitted_at is not null))"
)
SCORED = "(pipeline = 'score') = (scored_id is not null)"
SCORE_LINE = "pipeline = 'score'"
SCORE_INDEX = "ix_gradings_scored_id_scored_check_attempt"
DEAD = ("progress", "log_key", "callback_token_hash")


def upgrade() -> None:
    op.drop_table("grading_steps")
    op.drop_table("publication_objects")
    op.drop_index(
        "ix_gradings_run_user", table_name="gradings", postgresql_where=sa.text(UNFINISHED)
    )
    op.drop_column("gradings", "run_user")
    op.execute("DROP SEQUENCE grading_users")
    op.drop_column("gradings", "restarts")
    op.drop_column("gradings", "deadline_at")
    for column in DEAD:
        op.drop_column("gradings", column)
    op.add_column("gradings", sa.Column("run_number", sa.Integer(), nullable=True))
    op.create_index("ix_gradings_status", "gradings", ["status"], postgresql_where=sa.text(SWEPT))
    op.drop_column("org_accounts", "ci_state")
    op.add_column(
        "gradings",
        sa.Column(
            "scored_id",
            sa.Uuid(),
            sa.ForeignKey("gradings.id", name=op.f("fk_gradings_scored_id")),
            nullable=True,
        ),
    )
    op.add_column("gradings", sa.Column("scored_check", sa.Integer(), nullable=True))
    _swap("gradings", "ck_gradings_pipeline", PIPELINES)
    _swap("step_outputs", "ck_step_outputs_pipeline", PIPELINES)
    _swap("gradings", "ck_gradings_submission", SUBMISSION)
    op.create_check_constraint(op.f("ck_gradings_scored"), "gradings", SCORED)
    op.create_index(
        SCORE_INDEX,
        "gradings",
        ["scored_id", "scored_check", "attempt"],
        unique=True,
        postgresql_nulls_not_distinct=True,
        postgresql_where=sa.text(SCORE_LINE),
    )


def downgrade() -> None:
    op.drop_index(SCORE_INDEX, table_name="gradings", postgresql_where=sa.text(SCORE_LINE))
    op.drop_constraint(op.f("ck_gradings_scored"), "gradings", type_="check")
    op.execute(
        "DELETE FROM step_outputs WHERE grading_id IN "
        "(SELECT id FROM gradings WHERE pipeline = 'score')"
    )
    op.execute("DELETE FROM gradings WHERE pipeline = 'score'")
    _swap("gradings", "ck_gradings_submission", SAVE_SUBMISSION)
    _swap("step_outputs", "ck_step_outputs_pipeline", TWO)
    _swap("gradings", "ck_gradings_pipeline", TWO)
    op.drop_column("gradings", "scored_check")
    op.drop_column("gradings", "scored_id")
    op.create_table(
        "publication_objects",
        sa.Column("publication_id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("objects", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("read_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("publication_id", name=op.f("pk_publication_objects")),
    )
    op.add_column(
        "org_accounts",
        sa.Column("ci_state", sa.LargeBinary(), nullable=False, server_default=sa.text("''")),
    )
    op.alter_column("org_accounts", "ci_state", server_default=None)
    op.drop_index("ix_gradings_status", table_name="gradings", postgresql_where=sa.text(SWEPT))
    op.drop_column("gradings", "run_number")
    op.add_column("gradings", sa.Column("progress", postgresql.JSONB(), nullable=True))
    op.add_column("gradings", sa.Column("log_key", sa.Text(), nullable=True))
    op.add_column("gradings", sa.Column("callback_token_hash", sa.LargeBinary(), nullable=True))
    op.add_column("gradings", sa.Column("deadline_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column("gradings", sa.Column("restarts", sa.Text(), nullable=True))
    op.execute("CREATE SEQUENCE grading_users")
    op.add_column("gradings", sa.Column("run_user", sa.Integer(), nullable=True))
    op.create_index(
        "ix_gradings_run_user",
        "gradings",
        ["run_user"],
        unique=True,
        postgresql_where=sa.text(UNFINISHED),
    )
    op.create_table(
        "grading_steps",
        sa.Column("grading_id", sa.Uuid(), nullable=False),
        sa.Column("step", sa.Text(), nullable=False),
        sa.Column("woodpecker", sa.Text(), nullable=True),
        sa.Column("pipeline", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("job_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("items", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("served", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("box_first", sa.Integer(), nullable=True),
        sa.Column("uploads", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("done_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("fault", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "pipeline in ('save', 'grading')", name=op.f("ck_grading_steps_pipeline")
        ),
        sa.PrimaryKeyConstraint("grading_id", "step", name=op.f("pk_grading_steps")),
    )
    op.create_index(
        "ix_grading_steps_box_first",
        "grading_steps",
        ["box_first"],
        unique=True,
        postgresql_where=sa.text("box_first is not null"),
    )
    op.create_index(
        "ix_grading_steps_grading_id_woodpecker",
        "grading_steps",
        ["grading_id", "woodpecker"],
        unique=True,
    )


def _swap(table: str, check: str, rule: str) -> None:
    op.drop_constraint(op.f(check), table, type_="check")
    op.create_check_constraint(op.f(check), table, rule)

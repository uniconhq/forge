"""The store of a grading's step outputs (SIMPLER-CORE.md 11.6, 11.9).

`step_outputs` is one row per item a step did: the pipeline it was
measured in, the grading and step that did it and the run, none for a step
done once, what `outputs.json` said of it (`outputs`) and the files those
name, each with its object in the results store, its SHA-256 and size
(`files`). A row is read by its own grading alone (#625).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from forge.db.base import Base
from forge.domain.ids import new_id
from forge.domain.run_plan import PIPELINES


class StepOutput(Base):
    __tablename__ = "step_outputs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_id)
    pipeline: Mapped[str]
    grading_id: Mapped[uuid.UUID]
    step: Mapped[str]
    run: Mapped[str | None]
    outputs: Mapped[dict[str, Any]]
    files: Mapped[dict[str, Any]]
    measured_at: Mapped[datetime]

    __table_args__ = (
        CheckConstraint(f"pipeline in {PIPELINES}", name="pipeline"),
        # One output per item of a grading (#625): the reader reads it by
        # step and run alone.
        Index(
            "ix_step_outputs_grading_id_step_run",
            "grading_id",
            "step",
            "run",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

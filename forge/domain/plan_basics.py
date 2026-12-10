"""Names a plan of either format uses: its path, its limits and its report caps."""

from typing import Annotated

from pydantic import Field

from forge.domain.blocks.evaluate import Column
from forge.domain.blocks.numbers import Better, exact
from forge.domain.primitives import Outcomes
from forge.domain.yaml_models import Model, Number

STEP_ID = r"^[a-z0-9][a-z0-9_-]*$"
# A step's name inside a plan: a written id, or the path of written ids
# joined by `/` once a workflow holds another as a box; a linked group's
# ids are joined by `+`.
FLAT_STEP_ID = r"^[a-z0-9][a-z0-9_+-]*(/[a-z0-9][a-z0-9_+-]*)*$"
RESULT_MAX = 1024 * 1024
ERROR_LIMIT = 500


class StepLimits(Model):
    time_ms: Annotated[int, Field(ge=1)]
    memory_mb: Annotated[int, Field(ge=1)]
    pids: Annotated[int, Field(ge=1)]
    output_mb: Annotated[int, Field(ge=1)]
    gpus: Annotated[int, Field(ge=0)]


class ReportEntry(Model):
    """One name a plan reports: the step and output it reads, and, for a
    number of a task's plan, which way is better and its bounds, so a
    missing report's worst bound is read from the plan alone; for an
    outcome, its words and their colours.
    """

    step: Annotated[str, Field(pattern=FLAT_STEP_ID)]
    output: Annotated[str, Field(min_length=1)]
    better: Better | None = None
    at_least: Number | None = None
    at_most: Number | None = None
    outcomes: Outcomes | None = None

    def column(self) -> Column:
        """The entry as the blocks read a report: which way is better and
        its bounds, exact, or an outcome's words and colours.
        """
        return Column(self.better, exact(self.at_least), exact(self.at_most), self.outcomes)

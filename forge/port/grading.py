"""Grading runs at the CI: starting a grading's run as the platform, with a
token of its own that reads only its submission, reading where that run is
and its artifacts once it has ended, and deleting the tokens of gradings
that have ended.

A run is started once per grading and never again. What it runs is the
task's own files at the publication's version; the port hands the CI no
steps.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Protocol

from forge.domain.grading import Artifact, Dispatch, Run, RunInput, RunState
from forge.domain.ids import RunId, TaskId


class GradingPort(Protocol):
    async def start(self, row: Dispatch, run: RunInput) -> Run:
        """Start the grading's run, with `run` as its `run` input
        (`RunInput.text`). A grading of a submission is first given a token
        that reads that submission alone, which goes in `run`; it stays
        until `drop_token`. `Rejected` when the CI answers without a
        run, or the input is over its cap; `Unavailable` when no answer
        came back; `NotFound` when the CI knows no such publication.
        """
        ...

    async def token_holders(self) -> list[uuid.UUID]:
        """The gradings that hold a token `start` made."""
        ...

    async def drop_token(self, grading: uuid.UUID) -> None:
        """Delete the grading's token; one that is not there changes nothing."""
        ...

    async def run_state(self, task: TaskId, run: RunId) -> RunState:
        """Where the CI has the task's run `run`. `NotFound` when it has no
        such run; `Unavailable` when it did not answer.
        """
        ...

    async def artifacts(self, task: TaskId, run: RunId) -> list[Artifact]:
        """The artifacts of the task's run `run`, listed afresh. `NotFound`
        when it has no such run; `Unavailable` when it did not answer.
        """
        ...

    def artifact_zip(self, task: TaskId, artifact: int) -> AsyncGenerator[bytes]:
        """The zip of the task's artifact `artifact`, in chunks, only as far
        as the caller reads. `NotFound` when it is gone; `Unavailable` when
        the CI did not answer.
        """
        ...

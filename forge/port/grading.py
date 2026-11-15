"""Grading runs at the CI: setting an org up there, starting a grading's
run as the org's account, and reading, as that account, where that run is
and its artifacts once it has ended.

A run is started once per grading and never again. What it runs is the
task's own files at the publication's version; the port hands the CI no
steps.
"""

from collections.abc import AsyncGenerator
from typing import Protocol

from forge.domain.grading import Artifact, Dispatch, Run, RunInput, RunState
from forge.domain.identity import AsOrgAccount, OrgAccountRef
from forge.domain.ids import OrgId, RunId, TaskId


class GradingPort(Protocol):
    async def set_up_org(self, org: OrgId, account: OrgAccountRef) -> None:
        """Set the org up at the CI for `account`, its service account at
        the forge: what the org's runs check its files out with. Setting up
        again replaces what was made before.
        """
        ...

    async def tear_down_org(self, org: OrgId) -> None:
        """Remove what the org was given at the CI; what is not there
        changes nothing.
        """
        ...

    async def start(self, as_: AsOrgAccount, row: Dispatch, run: RunInput) -> Run:
        """Start the grading's run as the org's account, with `run` as its
        `run` input (`RunInput.text`). `Rejected` when the CI answers
        without a run, or the input is over its cap; `Unavailable` when no
        answer came back; `NotFound` when the CI knows no such
        publication, or `as_` is another org's account.
        """
        ...

    async def run_state(self, as_: AsOrgAccount, task: TaskId, run: RunId) -> RunState:
        """Where the CI has the task's run `run`, read as the org's account.
        `NotFound` when it has no such run; `Unavailable` when it did not
        answer.
        """
        ...

    async def artifacts(self, as_: AsOrgAccount, task: TaskId, run: RunId) -> list[Artifact]:
        """The artifacts of the task's run `run`, listed afresh as the org's
        account.
        `NotFound` when it has no such run; `Unavailable` when it did not
        answer.
        """
        ...

    def artifact_zip(self, as_: AsOrgAccount, task: TaskId, artifact: int) -> AsyncGenerator[bytes]:
        """The zip of the task's artifact `artifact`, read as the org's
        account in chunks, only as far as the caller reads. `NotFound` when it is gone;
        `Unavailable` when the CI did not answer.
        """
        ...

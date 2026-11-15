"""An org account's identity is read from its row, asking nothing of the
CI, and so is the account's event secret.
"""

from datetime import timedelta

import pytest

from forge.adapters.fakes import FakeForge
from forge.domain.errors import NotFound
from forge.domain.identity import AsOrgAccount
from forge.domain.ids import OrgId
from forge.domain.sessions import Session
from forge.runtime.context import Context
from forge.runtime.setup import Setup
from forge.services import org_accounts, orgs, sessions
from forge.testing import FakeClock

ACME = OrgId("acme")


@pytest.fixture
async def made(setup: Setup, fake: FakeForge) -> None:
    """The org `acme`, made."""
    async with setup.unit_of_work() as ctx:
        session: Session = await sessions.create(
            ctx, user=fake.users[7], credential=fake.mint(7), ip=None, user_agent=None
        )
    await orgs.create(setup, session, ACME, description="Acme")
    fake.reset_calls()


async def _identity(setup: Setup, org: OrgId) -> AsOrgAccount:
    async with setup.unit_of_work() as ctx:
        return await org_accounts.identity(ctx, org)


async def test_the_identity_is_handed_out_as_it_is_however_old(
    setup: Setup, fake: FakeForge, made: None, clock: FakeClock
) -> None:
    first = await _identity(setup, ACME)
    clock.advance(timedelta(days=400))

    assert await _identity(setup, ACME) == first
    assert first.org == "acme" and first.forge_token in fake.state.tokens
    assert fake.calls == []


async def test_the_identity_and_the_event_secret_come_from_the_row(ctx: Context) -> None:
    with pytest.raises(NotFound):
        await org_accounts.identity(ctx, OrgId("nowhere"))
    with pytest.raises(NotFound):
        await org_accounts.event_secret_of(ctx, OrgId("nowhere"))

    await org_accounts.ensure_row(ctx, ACME)
    secret = await org_accounts.event_secret_of(ctx, ACME)

    assert len(secret) >= 32
    with pytest.raises(NotFound, match="not ready"):
        await org_accounts.identity(ctx, ACME)
    await org_accounts.ensure_row(ctx, ACME)
    assert await org_accounts.event_secret_of(ctx, ACME) == secret

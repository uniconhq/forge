"""An org's row holds its event secret as ciphertext and is read without
asking the forge.
"""

import pytest

from forge.db.tables import Org
from forge.domain.errors import NotFound
from forge.domain.ids import OrgId
from forge.runtime.context import Context
from forge.services import org_rows

ACME = OrgId("acme")


async def test_the_event_secret_comes_from_the_row(ctx: Context) -> None:
    with pytest.raises(NotFound):
        await org_rows.event_secret_of(ctx, OrgId("nowhere"))

    secret = await org_rows.add(ctx, ACME)

    assert len(secret) >= 32
    assert await org_rows.event_secret_of(ctx, ACME) == secret
    row = await ctx.db.get(Org, ACME)
    assert row is not None and secret not in row.event_secret


async def test_every_org_is_listed_by_key(ctx: Context) -> None:
    for org in ("zeta", "acme"):
        await org_rows.add(ctx, OrgId(org))

    assert await org_rows.org_ids(ctx) == (OrgId("acme"), OrgId("zeta"))

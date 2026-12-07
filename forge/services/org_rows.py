"""Each org's row: the secret its event push is signed with, as
ciphertext. `add` makes it when the org is made; `event_secret_of` and
`org_ids` are what the rest of the package reads.
"""

import secrets

from sqlalchemy import select

from forge.db.tables import Org
from forge.domain.errors import NotFound
from forge.domain.ids import OrgId
from forge.runtime.context import Context
from forge.services import credentials

SECRET_BYTES = 32


async def add(ctx: Context, org: OrgId) -> bytes:
    """The org's row with a fresh event secret, which it hands back."""
    secret = secrets.token_urlsafe(SECRET_BYTES)
    ctx.db.add(Org(id=org, event_secret=credentials.encrypt_text(secret, ctx.settings)))
    await ctx.db.flush()
    return secret.encode()


async def event_secret_of(ctx: Context, org: OrgId) -> bytes:
    """The secret the org's event push is signed with. `NotFound` when the
    org has no row.
    """
    row = await ctx.db.get(Org, org)
    if row is None:
        raise NotFound(f"the org {org} has no row")
    return credentials.decrypt_text(row.event_secret, ctx.settings).encode()


async def org_ids(ctx: Context) -> tuple[OrgId, ...]:
    """Every org the platform made, by key. Their names are in the `names`
    table.
    """
    found = await ctx.db.execute(select(Org.id).order_by(Org.id))
    return tuple(OrgId(name) for name in found.scalars())

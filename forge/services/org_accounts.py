"""An org's service account, `unicon-ci-<org>`: the one account that
starts the org's grading runs. It is a user at the forge, a member of the
org account's place in the org and nothing else, and the CI is set up for
the org with it. The `org_accounts` row holds its forge credential and the
secret the org's event push is signed with, each as ciphertext; its
password at the forge is never stored.

The building blocks here are the steps making an org runs, and `identity`
and `event_secret_of` are what the rest of the package reads.
"""

import secrets

from sqlalchemy import select

from forge.db.tables import OrgAccount
from forge.domain.errors import NotFound
from forge.domain.identity import AsOrgAccount, OrgAccountRef
from forge.domain.ids import OrgId
from forge.domain.names import service_account_name
from forge.log import get_logger
from forge.runtime.context import Context
from forge.services import credentials

log = get_logger(__name__)

TOKEN_NAME = "unicon"
TOKEN_SCOPES = ("write:repository",)
EMAIL_DOMAIN = "unicon.invalid"
SECRET_BYTES = 32


async def ensure_row(ctx: Context, org: OrgId) -> None:
    """The org's row with a fresh event secret and no credentials yet; the
    steps after this one fill it in. One that is there already is kept.
    """
    if await _find(ctx, org) is not None:
        return
    ctx.db.add(
        OrgAccount(
            org_id=org,
            username=service_account_name(org),
            forge_token=b"",
            event_secret=credentials.encrypt_text(
                secrets.token_urlsafe(SECRET_BYTES), ctx.settings
            ),
        )
    )
    await ctx.db.flush()


async def create_forge_account(ctx: Context, org: OrgId, password: str) -> int:
    """Make the account at the forge with `password`, record its id and
    hand it back. A username someone already took at the forge is refused
    with `Conflict`, since anyone may sign up there and nobody may be handed
    the org account's place.
    """
    row = await _row(ctx, org)
    user = await ctx.forge.identity.create_user(
        row.username,
        f"{row.username}@{EMAIL_DOMAIN}",
        password,
        must_change_password=False,
    )
    row.forge_user_id = user.id
    await ctx.db.flush()
    return user.id


async def join_org(ctx: Context, org: OrgId) -> None:
    """Put the account in its place in the org."""
    row = await _row(ctx, org)
    if row.forge_user_id is None:
        raise NotFound(f"the org account of {org} has not been made at the forge")
    await ctx.forge.orgs.ensure_account_membership(org, row.forge_user_id)


async def mint_forge_token(ctx: Context, org: OrgId, password: str) -> None:
    """Mint the account's forge credential with `password`."""
    row = await _row(ctx, org)
    token = await ctx.forge.identity.mint_token(
        row.username, password, name=TOKEN_NAME, scopes=TOKEN_SCOPES
    )
    row.forge_token = credentials.encrypt_text(token, ctx.settings)
    await ctx.db.flush()


async def set_up_at_ci(ctx: Context, org: OrgId, password: str) -> None:
    """Set the org up at the CI for its account, which `password` signs in
    at the forge.
    """
    row = await _row(ctx, org)
    if row.forge_user_id is None:
        raise NotFound(f"the org account of {org} has not been made at the forge")
    await ctx.forge.grading.set_up_org(
        org, OrgAccountRef(row.username, row.forge_user_id, password)
    )


async def identity(ctx: Context, org: OrgId) -> AsOrgAccount:
    """The account as a call through the port is made under it. `NotFound`
    when the org has no account ready.
    """
    return _identity(await _row(ctx, org), ctx)


async def event_secret_of(ctx: Context, org: OrgId) -> bytes:
    """The secret the org's event push is signed with. `NotFound` when the
    org has no account row.
    """
    row = await _row(ctx, org)
    return credentials.decrypt_text(row.event_secret, ctx.settings).encode()


async def org_ids(ctx: Context) -> tuple[OrgId, ...]:
    """Every org the platform made, the ones with an account row, by key.
    Their names are in the `names` table.
    """
    found = await ctx.db.execute(select(OrgAccount.org_id).order_by(OrgAccount.org_id))
    return tuple(OrgId(name) for name in found.scalars())


async def service_account_ids(ctx: Context) -> frozenset[int]:
    """The forge ids of every org's service account, the accounts the
    platform made itself. A user is a service account exactly when their id
    is here: anyone may sign up under a name that looks like one, so the
    name decides nothing.
    """
    found = await ctx.db.execute(
        select(OrgAccount.forge_user_id).where(OrgAccount.forge_user_id.is_not(None))
    )
    return frozenset(user_id for user_id in found.scalars() if user_id is not None)


def _identity(row: OrgAccount, ctx: Context) -> AsOrgAccount:
    if not row.forge_token:
        raise NotFound(f"the org account of {row.org_id} is not ready")
    return AsOrgAccount(
        row.org_id, forge_token=credentials.decrypt_text(row.forge_token, ctx.settings)
    )


async def _row(ctx: Context, org: OrgId) -> OrgAccount:
    row = await _find(ctx, org)
    if row is None:
        raise NotFound(f"the org {org} has no account")
    return row


async def _find(ctx: Context, org: OrgId) -> OrgAccount | None:
    return (
        await ctx.db.execute(select(OrgAccount).where(OrgAccount.org_id == org))
    ).scalar_one_or_none()

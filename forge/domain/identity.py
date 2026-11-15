"""Who a person is at the forge, the credential the platform holds to act as
them, and the identity a call through the port is made under.
"""

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class User:
    """A person as the forge describes them. `id` is the forge's own numeric id
    and is the only key the platform stores; the username is display data and
    can change.
    """

    id: int
    username: str
    name: str | None = None
    email: str | None = None
    avatar_url: str | None = None
    active: bool = True


@dataclass(frozen=True, slots=True)
class Credential:
    """What the platform presents to act at the forge as one user. It expires
    and is refreshed from `refresh` before it does.
    """

    access: str
    refresh: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Platform:
    """The platform's own service account, which provisions and creates
    protected versions.
    """


@dataclass(frozen=True, slots=True)
class AsUser:
    """A call made as one person with their own credential, so the forge records
    the change as theirs and enforces their permissions.
    """

    user_id: int
    credential: Credential


@dataclass(frozen=True, slots=True)
class OrgAccountRef:
    """The org account as the CI's implementation sets it up: its username
    and id at the forge, and the password it was just given there, which is
    never stored.
    """

    username: str
    forge_user_id: int
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AsOrgAccount:
    """A call made as the service account that starts the gradings of one
    org. It carries the account's credential at the forge, the way `AsUser`
    carries a person's; it is not printed.
    """

    org: str
    forge_token: str = field(repr=False)


Identity = Platform | AsUser | AsOrgAccount

PLATFORM = Platform()

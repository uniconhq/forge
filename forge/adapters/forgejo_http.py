"""The client both Forgejo adapters, the git host's and the CI's, call
Forgejo through: the shared retrying client, for calls made as one of the
port's identities, signed the way Forgejo reads each. `build` makes one and
hands it to both.
"""

from forge.adapters import http
from forge.domain.errors import Forbidden
from forge.domain.identity import AsOrgAccount, AsUser, Identity, Platform

Http = http.Http[Identity]


class ForgejoAuth:
    def __init__(self, admin_token: str) -> None:
        self._admin_token = admin_token

    async def header(self, as_: Identity) -> str:
        match as_:
            case Platform():
                return f"token {self._admin_token}"
            case AsUser(credential=credential):
                return f"Bearer {credential.access}"
            case AsOrgAccount(forge_token=token):
                return f"token {token}"
        raise Forbidden("unknown identity")

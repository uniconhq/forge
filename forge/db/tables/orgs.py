"""One row per org the platform made, by its key: the secret the org's
event push is signed with, AES-256-GCM ciphertext under
`UNICON_TOKEN_ENCRYPTION_KEY`, the way a session's credential is, so a copy
of the table hands out no access.
"""

from sqlalchemy.orm import Mapped, mapped_column

from forge.db.base import Base, Timestamped


class Org(Base, Timestamped):
    __tablename__ = "orgs"

    id: Mapped[str] = mapped_column(primary_key=True)
    event_secret: Mapped[bytes]

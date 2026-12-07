"""The password the package makes for an account it creates: a person's
first password, handed to the operator once.
"""

import secrets

PASSWORD_BYTES = 24


def new_password() -> str:
    return secrets.token_urlsafe(PASSWORD_BYTES)

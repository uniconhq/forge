"""`build` picks the fakes for `UNICON_FORGE=fake`, the in-memory CI with
them, and Forgejo Actions for `UNICON_FORGE=forgejo`.
"""

from forge import adapters
from forge.adapters.ci.fake import FakeGrading
from forge.adapters.ci.forgejo import ForgejoGrading
from forge.settings import ForgejoSettings, S3Settings, Settings


def test_the_fakes_grade_with_the_in_memory_ci() -> None:
    forge = adapters.build(Settings.for_tests(), sign_in_redirect_uri="http://app.test/cb")

    assert isinstance(forge.grading, FakeGrading)


async def test_forgejo_grades_with_forgejo_actions() -> None:
    settings = Settings.for_tests(
        forge="forgejo",
        forge_public_url="http://forge.test",
        forgejo=ForgejoSettings(
            internal_url="http://forgejo:3000",
            admin_token="admin",
            admin_password="password",
            oauth_client_id="client",
            oauth_client_secret="secret",
            platform_account="platform",
        ),
        s3=S3Settings(
            endpoint="http://garage:3900",
            access_key="key",
            secret_key="secret",
        ),
    )

    forge = adapters.build(settings, sign_in_redirect_uri="http://app.test/cb")

    assert isinstance(forge.grading, ForgejoGrading)
    await forge.aclose()

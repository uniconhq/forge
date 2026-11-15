"""The grading results store over S3 against a running Garage, named by
`UNICON_LIVE_S3_ENDPOINT` with the platform's key in
`UNICON_LIVE_S3_ACCESS_KEY` and `UNICON_LIVE_S3_SECRET_KEY`, and its
`unicon-results` bucket made. The URL is signed for the endpoint itself,
where a deployment signs it for the proxy in front of it.

What people upload goes into the forge's own large-file store through the
upload door, which `findings/upload-door-test.md` measures against a
running Forgejo.
"""

import io
import os
import secrets
from datetime import timedelta

import httpx
import pytest

from forge.adapters.objects.s3 import S3Objects, StorageConfig
from forge.domain.errors import NotFound, Rejected

ENDPOINT = os.environ.get("UNICON_LIVE_S3_ENDPOINT")
ACCESS_KEY = os.environ.get("UNICON_LIVE_S3_ACCESS_KEY")
SECRET_KEY = os.environ.get("UNICON_LIVE_S3_SECRET_KEY")

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ENDPOINT and ACCESS_KEY and SECRET_KEY), reason="no live object store configured"
    ),
]


@pytest.fixture
def store() -> S3Objects:
    assert ENDPOINT and ACCESS_KEY and SECRET_KEY
    return S3Objects(
        StorageConfig(
            endpoint=ENDPOINT,
            region="garage",
            access_key=ACCESS_KEY,
            secret_key=SECRET_KEY,
            results_bucket="unicon-results",
            machine_url=ENDPOINT,
        )
    )


async def test_the_platform_writes_a_file_and_reads_it_under_a_bound(store: S3Objects) -> None:
    key = f"results/{secrets.token_hex(8)}/steps/solution/out/1/output"

    await store.write(key, io.BytesIO(b"the log"))

    assert await store.read(key) == b"the log"
    assert await store.read(key, max_size=7) == b"the log"
    with pytest.raises(Rejected):
        await store.read(key, max_size=6)


async def test_a_file_that_was_never_written_is_not_found(store: S3Objects) -> None:
    with pytest.raises(NotFound):
        await store.read(f"results/{secrets.token_hex(8)}/1.log")


async def test_a_file_is_read_by_its_link_and_by_nothing_else(store: S3Objects) -> None:
    key = f"results/{secrets.token_hex(8)}/steps/solution/out/1/output"
    await store.write(key, io.BytesIO(b"42\n"))

    read = httpx.get(store.get_url(key, expires_in=timedelta(minutes=15)), timeout=30)
    other = httpx.get(
        store.get_url(key, expires_in=timedelta(minutes=15)).replace("/out/1/", "/out/2/"),
        timeout=30,
    )
    late = httpx.get(store.get_url(key, expires_in=timedelta(seconds=-1)), timeout=30)

    assert read.status_code == 200 and read.content == b"42\n"
    assert other.status_code in (400, 403), other.text
    # Garage answers an expired presigned URL 400 ("Date is too old"), where
    # AWS answers 403.
    assert late.status_code in (400, 403), late.text

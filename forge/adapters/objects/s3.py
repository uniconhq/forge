"""The grading results store over S3, as Garage serves it beside Forgejo.

Everything a person uploads goes into the forge's own large-file store
through the upload door (`adapters.git.forgejo.uploads`) and never passes
through here.

Forge writes a step's files itself. A grading machine is handed presigned
GET links signed for the address machines reach the platform at, under
which the proxy passes `/unicon-results/` to the store with the Host
header unchanged, so the signature the store checks is the one made here.
Addresses are path-style, the bucket first.

boto3 is a blocking client, so each call to the store runs on a worker
thread. Signing makes no call at all.
"""

import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import urlsplit

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from forge.domain.errors import (
    Misconfigured,
    NotFound,
    PortError,
    Rejected,
    Unavailable,
)
from forge.port.objects import Part

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

CHUNK = 1024 * 1024
WRITING = TransferConfig(use_threads=False)
"""One part at a time, so a write holds one part in memory."""
NO_STORE = "the platform is running without an object store"
MISSING = frozenset({"NoSuchKey", "NoSuchUpload", "NoSuchBucket", "404", "NotFound"})
REFUSED = frozenset({"InvalidPart", "InvalidPartOrder", "EntityTooSmall", "MalformedXML"})
DENIED = frozenset({"AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch"})


@dataclass(frozen=True, slots=True)
class StorageConfig:
    """Where the store is and how the platform signs in to it: the internal
    endpoint, its region, the key, the bucket run logs go in, and the
    address a grading machine reaches the platform at, which is what a
    signature for it is made for.
    """

    endpoint: str
    region: str
    access_key: str
    secret_key: str = field(repr=False)
    results_bucket: str
    machine_url: str
    uploads_bucket: str = "unicon-uploads"
    public_url: str | None = None


def _client(
    config: StorageConfig, endpoint: str, access_key: str, secret_key: str, *, short: bool = False
) -> S3Client:
    client: S3Client = boto3.client(
        "s3",
        endpoint_url=endpoint.rstrip("/"),
        region_name=config.region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=3 if short else 5,
            read_timeout=5 if short else 60,
            retries={"total_max_attempts": 1 if short else 4, "mode": "standard"},
        ),
    )
    return client


def _refusal(exc: Exception) -> PortError:
    """What a failure of the store is, as one of the port's errors."""
    if isinstance(exc, ClientError):
        error: dict[str, Any] = dict(exc.response.get("Error") or {})
        code = str(error.get("Code", ""))
        status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)
        if code in MISSING or status == 404:
            return NotFound(f"the store has no such object ({code})")
        if code in REFUSED or status == 400:
            return Rejected(f"the store refused the request ({code})")
        if code in DENIED or status == 403:
            return Misconfigured(f"the store refused the platform's key ({code})")
        return Unavailable(f"the store answered {status or code}")
    return Unavailable(f"no answer from the store: {type(exc).__name__}")


class _InOrder:
    """`content` with only `read`, so boto reads it once in order rather
    than seeking back, which a zip entry pays for by unpacking again."""

    def __init__(self, content: IO[bytes]) -> None:
        self.read = content.read


class S3Objects:
    def __init__(self, config: StorageConfig) -> None:
        self._internal = _client(config, config.endpoint, config.access_key, config.secret_key)
        self._machines = _client(config, config.machine_url, config.access_key, config.secret_key)
        self._uploads = _client(
            config, config.public_url or config.machine_url, config.access_key, config.secret_key
        )
        self._upload_internal = _client(
            config, config.endpoint, config.access_key, config.secret_key, short=True
        )
        self._uploads_bucket = config.uploads_bucket
        self._bucket = config.results_bucket
        machines = urlsplit(config.machine_url)
        self._origin = f"{machines.scheme}://{machines.netloc}"

    async def write(self, key: str, content: IO[bytes]) -> None:
        await self._call(
            self._internal.upload_fileobj,
            Fileobj=_InOrder(content),
            Bucket=self._bucket,
            Key=key,
            Config=WRITING,
        )

    def get_url(self, key: str, *, expires_in: timedelta) -> str:
        return self._machines.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=int(expires_in.total_seconds()),
        )

    def link_origin(self) -> str:
        return self._origin

    async def read(self, key: str, *, max_size: int | None = None) -> bytes:
        bucket = self._bucket

        def read_all() -> bytes:
            got = self._internal.get_object(Bucket=bucket, Key=key)
            body = got["Body"]
            try:
                if max_size is None:
                    return body.read()
                if int(got.get("ContentLength") or 0) > max_size:
                    raise Rejected(f"the object is larger than {max_size} bytes")
                content = body.read(max_size + 1)
            finally:
                body.close()
            if len(content) > max_size:
                raise Rejected(f"the object is larger than {max_size} bytes")
            return content

        return await self._call(read_all)

    async def create_multipart(self, key: str) -> str:
        made = await self._call(
            self._upload_internal.create_multipart_upload, Bucket=self._uploads_bucket, Key=key
        )
        return str(made["UploadId"])

    def part_url(self, key: str, upload: str, number: int, *, expires_in: timedelta) -> str:
        return self._uploads.generate_presigned_url(
            "upload_part",
            Params={
                "Bucket": self._uploads_bucket,
                "Key": key,
                "UploadId": upload,
                "PartNumber": number,
            },
            ExpiresIn=int(expires_in.total_seconds()),
        )

    async def list_parts(self, key: str, upload: str) -> list[Part]:
        found: list[Part] = []
        marker = 0
        while True:
            page = await self._call(
                self._upload_internal.list_parts,
                Bucket=self._uploads_bucket,
                Key=key,
                UploadId=upload,
                PartNumberMarker=marker,
            )
            found.extend(
                Part(int(part["PartNumber"]), str(part["ETag"]), int(part["Size"]))
                for part in page.get("Parts", [])
            )
            if not page.get("IsTruncated"):
                return found
            next_marker = int(page["NextPartNumberMarker"])
            if next_marker <= marker:
                raise Unavailable("the store's parts page did not advance")
            marker = next_marker

    async def complete_multipart(self, key: str, upload: str, parts: Sequence[Part]) -> None:
        # Joining a large upload takes the store a while: the normal client's
        # wait, not the short one's.
        await self._call(
            self._internal.complete_multipart_upload,
            Bucket=self._uploads_bucket,
            Key=key,
            UploadId=upload,
            MultipartUpload={
                "Parts": [{"ETag": part.etag, "PartNumber": part.number} for part in parts]
            },
        )

    async def abort_multipart(self, key: str, upload: str) -> None:
        with suppress(NotFound):
            await self._call(
                self._upload_internal.abort_multipart_upload,
                Bucket=self._uploads_bucket,
                Key=key,
                UploadId=upload,
            )

    async def head_upload(self, key: str) -> int:
        got = await self._call(
            self._upload_internal.head_object, Bucket=self._uploads_bucket, Key=key
        )
        return int(got["ContentLength"])

    async def stream_upload(self, key: str) -> AsyncGenerator[bytes]:
        got = await self._call(
            self._upload_internal.get_object, Bucket=self._uploads_bucket, Key=key
        )
        body = got["Body"]
        try:
            while chunk := await self._call(lambda: body.read(CHUNK)):
                yield chunk
        finally:
            await asyncio.to_thread(body.close)

    async def delete_upload(self, key: str) -> None:
        await self._call(self._upload_internal.delete_object, Bucket=self._uploads_bucket, Key=key)

    @staticmethod
    async def _call[T](function: Callable[..., T], /, **arguments: Any) -> T:
        try:
            return await asyncio.to_thread(function, **arguments)
        except (ClientError, BotoCoreError) as exc:
            raise _refusal(exc) from exc


class NoStore:
    """The object store of a forge joined without one, as a test of another
    area joins it: every call is `Misconfigured`.
    """

    async def write(self, key: str, content: IO[bytes]) -> None:
        raise Misconfigured(NO_STORE)

    def get_url(self, key: str, *, expires_in: timedelta) -> str:
        raise Misconfigured(NO_STORE)

    def link_origin(self) -> str:
        raise Misconfigured(NO_STORE)

    async def read(self, key: str, *, max_size: int | None = None) -> bytes:
        raise Misconfigured(NO_STORE)

    async def create_multipart(self, key: str) -> str:
        raise Misconfigured(NO_STORE)

    def part_url(self, key: str, upload: str, number: int, *, expires_in: timedelta) -> str:
        raise Misconfigured(NO_STORE)

    async def list_parts(self, key: str, upload: str) -> list[Part]:
        raise Misconfigured(NO_STORE)

    async def complete_multipart(self, key: str, upload: str, parts: Sequence[Part]) -> None:
        raise Misconfigured(NO_STORE)

    async def abort_multipart(self, key: str, upload: str) -> None:
        raise Misconfigured(NO_STORE)

    async def head_upload(self, key: str) -> int:
        raise Misconfigured(NO_STORE)

    def stream_upload(self, key: str) -> AsyncGenerator[bytes]:
        raise Misconfigured(NO_STORE)

    async def delete_upload(self, key: str) -> None:
        raise Misconfigured(NO_STORE)

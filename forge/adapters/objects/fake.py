"""The grading results store in memory, with the forge's large-file
objects beside it. A test plays the grading machine through `get`, and a
browser's part upload through `put`, handing back a URL the store handed
out, which allows only the method and the one object it was signed for,
until it expires.

Everything a person uploads goes into the forge's own large-file store
(`adapters.git.fake.uploads`); a test puts what a machine should find
there in `lfs`, by SHA-256.
"""

import hashlib
import secrets
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import IO
from urllib.parse import parse_qs, urlsplit

from forge.domain.clock import Clock
from forge.domain.errors import Forbidden, NotFound, Rejected
from forge.port.objects import Part

MACHINE_URL = "http://machines.test"
RESULTS_BUCKET = "unicon-results"
UPLOADS_BUCKET = "unicon-uploads"


@dataclass(frozen=True, slots=True)
class _Signed:
    """What one handed-out URL allows: the method, the bucket and key, and
    until when."""

    key: str
    expires_at: datetime
    method: str = "PUT"
    bucket: str = RESULTS_BUCKET
    upload: str | None = None
    number: int | None = None


class FakeObjects:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self.objects: dict[str, bytes] = {}
        self.lfs: dict[str, bytes] = {}
        self.uploads: dict[str, bytes] = {}
        self.multipart: dict[str, tuple[str, dict[int, bytes]]] = {}
        self._signed: dict[str, _Signed] = {}

    async def write(self, key: str, content: IO[bytes]) -> None:
        self.objects[key] = content.read()

    def get_url(self, key: str, *, expires_in: timedelta) -> str:
        token = self._sign(_Signed(key, self._clock.now() + expires_in, "GET"))
        return f"{MACHINE_URL}/{RESULTS_BUCKET}/{key}?signature={token}"

    def link_origin(self) -> str:
        return MACHINE_URL

    async def read(self, key: str, *, max_size: int | None = None) -> bytes:
        try:
            content = self.objects[key]
        except KeyError:
            raise NotFound(f"no object at {key}") from None
        if max_size is not None and len(content) > max_size:
            raise Rejected(f"the object at {key} is larger than {max_size} bytes")
        return content

    def put(self, url: str, content: bytes) -> None:
        """Write one part with a URL `part_url` handed out, as a browser
        does. `Forbidden` once it has expired.
        """
        signed = self._check(_signature(url))
        if signed.method != "PUT":
            raise Forbidden("the store's answer was signed for another method")
        if signed.upload not in self.multipart or signed.number is None:
            raise NotFound("no such multipart upload")
        key, parts = self.multipart[signed.upload]
        if key != signed.key:
            raise Forbidden("the upload is for another object")
        parts[signed.number] = content

    def get(self, url: str) -> bytes:
        """Read with a URL `get_url` handed out, as a grading machine does.
        `Forbidden` once it has expired, `NotFound` when nothing is there.
        """
        signed = self._check(_signature(url))
        if signed.method != "GET":
            raise Forbidden("the store's answer was signed for another method")
        found = self.objects.get(signed.key)
        if found is None:
            raise NotFound(f"no object at {signed.key}")
        return found

    async def create_multipart(self, key: str) -> str:
        upload = secrets.token_urlsafe(12)
        self.multipart[upload] = key, {}
        return upload

    def part_url(self, key: str, upload: str, number: int, *, expires_in: timedelta) -> str:
        token = self._sign(
            _Signed(
                key,
                self._clock.now() + expires_in,
                bucket=UPLOADS_BUCKET,
                upload=upload,
                number=number,
            )
        )
        return (
            f"{MACHINE_URL}/{UPLOADS_BUCKET}/{key}?signature={token}"
            f"&uploadId={upload}&partNumber={number}"
        )

    def _parts(self, key: str, upload: str) -> dict[int, bytes]:
        found = self.multipart.get(upload)
        if found is None or found[0] != key:
            raise NotFound("no such multipart upload")
        return found[1]

    async def list_parts(self, key: str, upload: str) -> list[Part]:
        return [
            Part(number, hashlib.sha256(body).hexdigest(), len(body))
            for number, body in sorted(self._parts(key, upload).items())
        ]

    async def complete_multipart(self, key: str, upload: str, parts: Sequence[Part]) -> None:
        stored = await self.list_parts(key, upload)
        if stored != list(parts):
            raise Rejected("the upload's parts do not match")
        self.uploads[key] = b"".join(self._parts(key, upload)[part.number] for part in parts)
        del self.multipart[upload]

    async def abort_multipart(self, key: str, upload: str) -> None:
        if upload in self.multipart:
            self._parts(key, upload)
            del self.multipart[upload]

    async def head_upload(self, key: str) -> int:
        if key not in self.uploads:
            raise NotFound("no such upload object")
        return len(self.uploads[key])

    async def stream_upload(self, key: str) -> AsyncGenerator[bytes]:
        if key not in self.uploads:
            raise NotFound("no such upload object")
        content = self.uploads[key]
        for offset in range(0, len(content), 1024 * 1024):
            yield content[offset : offset + 1024 * 1024]

    async def delete_upload(self, key: str) -> None:
        self.uploads.pop(key, None)

    def _sign(self, signed: _Signed) -> str:
        token = secrets.token_urlsafe(12)
        self._signed[token] = signed
        return token

    def _check(self, token: str) -> _Signed:
        signed = self._signed.get(token)
        if signed is None:
            raise Forbidden("the store was not asked for this")
        if self._clock.now() > signed.expires_at:
            raise Forbidden("the store's answer has expired")
        return signed


def _signature(url: str) -> str:
    return parse_qs(urlsplit(url).query).get("signature", [""])[0]

"""The object store the platform keeps task steps' outputs in. A person's
files go into the forge's large-file store through the upload door
(`port.uploads`), and never pass through the platform.

Forge writes the files a step's artifact held itself, once it has read
the run. A grading machine is handed URLs signed for the address
machines reach the platform at, each to read one object.
"""

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import IO, Protocol


@dataclass(frozen=True, slots=True)
class Part:
    number: int
    etag: str
    size: int


class ObjectStore(Protocol):
    async def write(self, key: str, content: IO[bytes]) -> None:
        """Write what `content` reads, read once to its end, at `key`,
        replacing what was there."""
        ...

    def get_url(self, key: str, *, expires_in: timedelta) -> str:
        """A URL a grading machine reads the one object at `key` with,
        signed for the address machines reach the platform at, until
        `expires_in` has passed.
        """
        ...

    def link_origin(self) -> str:
        """The scheme, host and port every URL `get_url` hands out starts
        with, as `scheme://host[:port]`."""
        ...

    async def read(self, key: str, *, max_size: int | None = None) -> bytes:
        """The object at `key`. `NotFound` when there is none, and `Rejected`
        when it is larger than `max_size`, of which no more than `max_size`
        and one bytes are read.
        """
        ...

    async def create_multipart(self, key: str) -> str:
        """Start an organiser upload in the temporary uploads bucket."""
        ...

    def part_url(self, key: str, upload: str, number: int, *, expires_in: timedelta) -> str:
        """Sign one UploadPart on the browser's public origin."""
        ...

    async def list_parts(self, key: str, upload: str) -> list[Part]: ...

    async def complete_multipart(self, key: str, upload: str, parts: Sequence[Part]) -> None: ...

    async def abort_multipart(self, key: str, upload: str) -> None: ...

    async def head_upload(self, key: str) -> int:
        """The length of the completed temporary object at `key`. `NotFound`
        when there is none.
        """
        ...

    def stream_upload(self, key: str) -> AsyncGenerator[bytes]:
        """Stream the completed temporary object with bounded memory."""
        ...

    async def delete_upload(self, key: str) -> None: ...

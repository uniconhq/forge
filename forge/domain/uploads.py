"""The rules a file follows from the slot it is asked for to the commit that
holds it. Files never pass through the platform: the browser works out the
file's SHA-256, asks for a slot, and sends the bytes through the upload door
to the forge's large-file store, which hashes them as it writes and refuses
anything that is not what the slot declared. The platform then asks the forge
whether the place holds that object *at that length*, measured and not taken
on trust (`port.uploads`), and the commit carries a pointer to it
(`pointer_text`).

One person holds at most `OPEN_MAX` uploads for a task that no submit has
used, and at most `OPEN_SUBMISSIONS` whole submissions' worth of bytes
declared by them together, so nobody fills the store with slots they never
submit.

An upload no submit uses loses its row once `LIFETIME` has passed since it
was asked for, the next time its owner asks for a slot; that frees the
person's allowance. Its bytes are the forge's to collect, which it does once
no commit names them (`[cron.gc_lfs]`), about a week later. An upload a
submit used keeps its row as the record of what was submitted, and its bytes
belong to the commit from then on.

A file name is one plain path segment; where a file goes under its input,
`files/<input>/<path>`, is that name for a file input, and a path of such
names for a folder input (`forge.domain.submissions.path_problem`).

Content the platform writes from someone's typed text is never a pointer,
and nobody may write a place's own rules about which of its files are large
ones (`refuse_pointer`); only the platform lists a submission's and a
task's pointers (`attributes_text`). A pointer names bytes by their hash alone,
and a grading machine's checkout serves one from the org's shared store
without asking the forge, so text that happens to parse as a pointer would
read another run's file. Every pointer in every place is one the platform
wrote itself, for an object the forge confirmed that place holds.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Literal

from forge.domain.content import UNSAFE_CHARACTERS, UploadInfo
from forge.domain.errors import InvalidInputs

LIFETIME = timedelta(days=2)
FILENAME_MAX = 255
CONTENT_TYPE_MAX = 255
OPEN_MAX = 200
"""The most uploads one person holds for a task before a submit uses them:
several folder inputs of dozens of files each, sent twice over."""
OPEN_SUBMISSIONS = 2
"""How many whole submissions' worth of bytes one person's open uploads for
a task may declare together: one submission's files and one more try."""

DIGEST_CHARACTERS = frozenset("0123456789abcdef")
DIGEST_LENGTH = 64

POINTER_V1 = "https://git-lfs.github.com/spec/v1"
POINTER_LEGACY = "https://hawser.github.com/spec/v1"
POINTER_GIT_MEDIA = "http://git-media.io/v/2"
POINTER_MARK = re.compile(rb"git-media|hawser|git-lfs")
"""What git-lfs wants to see in a blob's first bytes before it parses them."""
POINTER_MAX = 1024
"""How much of a blob git-lfs reads when it asks whether it is a pointer:
the first this many bytes, of a blob of any length."""


class UploadStatus(StrEnum):
    """Where an upload stands: `waiting` until the forge holds its bytes,
    `verified` once the forge says it does, and `consumed` once a commit
    holds the pointer to it.
    """

    WAITING = "waiting"
    VERIFIED = "verified"
    CONSUMED = "consumed"


PartUploadStatus = Literal["open", "finishing", "stored", "refused", "aborted"]
"""Where an organiser's transfer in parts stands: `open` while parts arrive,
`finishing` while Forgejo is handed the joined file, `stored` once it holds
it, and `refused` or `aborted` when it ended without."""

OPEN = (UploadStatus.WAITING, UploadStatus.VERIFIED)
"""The statuses of an upload that counts against its owner's allowance: its
bytes may be on the way or already at the forge, and no commit holds them."""


class UploadPurpose(StrEnum):
    """What an upload is for, which decides the place its bytes go into: a
    contestant's submission repository, or the task's own repository.
    """

    SUBMISSION = "submission"
    TASK_FILE = "task_file"
    WORKFLOW_FILE = "workflow_file"


def open_bytes(submission_limit: int) -> int:
    """The most bytes one person's open uploads for a task may declare
    together, when a whole submission of it is at most `submission_limit`.
    """
    return OPEN_SUBMISSIONS * submission_limit


def pointer_text(digest: str, size: int) -> bytes:
    """The file a commit holds in place of an object's bytes: the git-lfs
    pointer naming its SHA-256 and its length. Three lines in this order
    with a trailing newline, which is the whole of the format.
    """
    return f"version {POINTER_V1}\noid sha256:{digest}\nsize {size}\n".encode()


def is_pointer(content: bytes) -> bool:
    """Whether git-lfs could read this content as a pointer rather than as
    the file itself. git-lfs reads the first `POINTER_MAX` bytes of a blob
    of any length, wants one of its marks in them, trims the space around
    them and parses what is left; this does the same up to the first line
    and stops there. Whatever follows a line that opens a pointer counts,
    because what matters is what a checkout would do with it and not
    whether it is well formed.
    """
    head = content[:POINTER_MAX]
    if not POINTER_MARK.search(head):
        return False
    first = head.strip().split(b"\n", 1)[0].strip()
    specs = (POINTER_V1, POINTER_LEGACY, POINTER_GIT_MEDIA)
    return any(first == f"version {spec}".encode() for spec in specs)


def read_pointer(content: bytes) -> tuple[str, int] | None:
    """The digest and size a pointer names, or none when this is not one the
    platform wrote. Only the exact three lines `pointer_text` writes are
    read back; `is_pointer` is the wider test, for refusing content that a
    checkout would act on.
    """
    if not is_pointer(content):
        return None
    lines = content.decode("utf-8", "replace").splitlines()
    if len(lines) != 3 or not lines[1].startswith("oid sha256:"):
        return None
    digest = lines[1].removeprefix("oid sha256:")
    size = lines[2].removeprefix("size ")
    if digest_problem(digest) is not None or not size.isdigit():
        return None
    return digest, int(size)


POINTER_LEAST = len(pointer_text("0" * DIGEST_LENGTH, 0))
POINTER_MOST = len(pointer_text("0" * DIGEST_LENGTH, 10**19 - 1))
"""The shortest and the longest pointer `pointer_text` writes, a byte apart
for each digit of the size: a file of any other size is not an upload, and
is known so without reading it."""


def may_be_pointer(size: int | None) -> bool:
    """Whether a file of `size` bytes could be a pointer the platform wrote,
    the only files worth reading to tell an upload from a typed file.
    """
    return size is not None and POINTER_LEAST <= size <= POINTER_MOST


def upload_info(content: bytes) -> UploadInfo | None:
    """What an upload holds, when `content` is a pointer the platform wrote,
    or none for a typed file.
    """
    named = read_pointer(content)
    return UploadInfo(size=named[1], digest=named[0]) if named is not None else None


ATTRIBUTES_FILE = ".gitattributes"
"""The file git reads a place's own rules about its files from. A
submission's and a task's list their pointers, so a job's checkout of either
gets the real files. The forge's file API applies the rules as they stand at
each file it writes, so a pointer written under an `lfs` rule is stored as a
second object: the list is removed before a submission's files are written
and written after them, and a task's save that carries the list takes it
out before its files and puts it back after them. A workflow's lists none:
a job reads another repository's large files without its token
(`forge.domain.ci_files.jobs.LFS_PULL`)."""


QUOTED = {
    **{character: f"\\\\{character}" for character in "*?[]"},
    "\\": "\\\\\\\\",
    '"': '\\"',
}
"""Each character `attributes_text` writes otherwise: glob characters escaped
for the pattern, then that and a quote escaped again for git's C quoting."""


def attributes_text(paths: Iterable[str]) -> bytes:
    """The `.gitattributes` naming each path as a large file. Each path is
    quoted, so a space stays in it, with git's glob characters escaped, so
    it names that one file. A path starting with `!` is escaped too, since
    git reads an unescaped `!` as a pattern that excludes the file."""
    lines = []
    for path in sorted(paths):
        escaped = "".join(QUOTED.get(character, character) for character in path)
        if path.startswith("!"):
            escaped = "\\\\" + escaped
        lines.append(f'"{escaped}" filter=lfs diff=lfs merge=lfs -text\n')
    return "".join(lines).encode()


def refuse_pointer(path: str, content: bytes) -> None:
    """Refuse content someone typed that a checkout would not read as itself:
    a large-file pointer, or a file of the rules that decide what is one.
    `InvalidInputs`, naming the path, or nothing at all.
    """
    if path == ATTRIBUTES_FILE or path.endswith(f"/{ATTRIBUTES_FILE}"):
        problem = (
            f"A file called {ATTRIBUTES_FILE} cannot be saved here, since it would change how "
            "the files beside it are kept. Remove it."
        )
    elif is_pointer(content):
        problem = (
            "This text is a pointer to a large file, which cannot be saved as text. Upload the "
            "file itself instead."
        )
    else:
        return
    raise InvalidInputs(problem, errors=[{"input": path, "message": problem}])


UNREADABLE_FILE = "The file's details did not come through right. Choose the file again."
"""For what the page sends about a file, such as its SHA-256 or size, being
malformed: the person can only choose it again."""
EMPTY_FILE = "The file is empty. Choose a file with something in it."


def digest_problem(digest: str) -> str | None:
    """What is wrong with `digest` as a file's SHA-256, if anything."""
    if (
        not isinstance(digest, str)
        or len(digest) != DIGEST_LENGTH
        or any(character not in DIGEST_CHARACTERS for character in digest)
    ):
        return UNREADABLE_FILE
    return None


def size_problem(size: object, *, empty: bool = False) -> str | None:
    """What is wrong with `size` as a file's size in bytes, if anything; an
    empty file is refused unless `empty`.
    """
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return UNREADABLE_FILE
    if size == 0 and not empty:
        return EMPTY_FILE
    return None


GIT_FOLDER = ".git"
"""The one name git keeps for itself, refused in any case, with trailing dots
and as its short name `git~1`, as git does (`core.protectNTFS`, on by default)."""


def filename_problem(name: str) -> str | None:
    """What is wrong with `name` as the name of an uploaded file, if anything."""
    if not name or len(name) > FILENAME_MAX:
        return f"A file name must be 1 to {FILENAME_MAX} characters long."
    if name in (".", "..") or "/" in name:
        return "A file name cannot include a folder."
    if any(
        character in UNSAFE_CHARACTERS or ord(character) < 32 or character == "\x7f"
        for character in name
    ):
        return 'A file name cannot hold any of \\ ? # % : * " < > | or control characters.'
    if name != name.strip():
        return "A file name cannot start or end with a space."
    if name.lower().rstrip(".") == GIT_FOLDER or name.lower() == "git~1":
        return f"A file cannot be called {GIT_FOLDER}, since git keeps its own data there."
    if name == ATTRIBUTES_FILE:
        return (
            f"A file cannot be called {ATTRIBUTES_FILE}, since it would change how the files "
            "beside it are kept."
        )
    return None


@dataclass(frozen=True, slots=True)
class Door:
    """Where at the forge the proxy sends one file's bytes or reads them
    from, and what to present there: an upload's body goes through `path`,
    and a download is streamed back from it, with `authorization` in place of
    whatever the browser sent, so neither reaches the browser.
    """

    path: str
    authorization: str

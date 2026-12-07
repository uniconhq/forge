"""Prepare immutable per-language folders from conda-forge, PyPI, Maven Central
and npm pieces."""

import asyncio
import hashlib
import json
import shutil
import tarfile
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from compression.zstd import ZstdError, ZstdFile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import mkdtemp
from typing import cast
from urllib.parse import urlsplit

import httpx

from forge.adapters.registries.conda import CondaRegistry
from forge.adapters.registries.maven import MavenResolver
from forge.adapters.registries.npm import Held, NpmResolver
from forge.adapters.registries.pypi import PypiResolver, Python
from forge.domain.environment import (
    PLATFORMS,
    Asked,
    CondaPiece,
    EnvironmentLock,
    LanguageLock,
    MavenJar,
    NpmPackage,
    locked_sets,
    pieces_fingerprint,
)
from forge.domain.environment.tools import COMPANIONS, SOURCES, TOOLS, VERSIONS
from forge.domain.errors import Rejected, TooLarge, Unavailable
from forge.domain.yaml_models import size_in_words
from forge.port.packages import PreparedEnvironment
from forge.port.registries import RegistryPort

PACKAGE_JSON_MOST = 1024 * 1024
"""The most of a toolchain's npm `package.json` read for its version."""


class EnvironmentResolver:
    def __init__(
        self,
        cache: Path,
        *,
        registry: RegistryPort | None = None,
        maven: MavenResolver | None = None,
        npm: NpmResolver | None = None,
    ) -> None:
        self.registry = registry if registry is not None else CondaRegistry(cache)
        self.pypi = PypiResolver()
        self.maven = maven if maven is not None else MavenResolver()
        self.npm = npm if npm is not None else NpmResolver()

    @asynccontextmanager
    async def prepare(
        self,
        asked: Asked,
        *,
        cap: int,
        previous: EnvironmentLock | None = None,
        proceed: Callable[[], Awaitable[None]] | None = None,
    ) -> AsyncIterator[PreparedEnvironment]:
        files: dict[str, Path] = {}
        folder = mkdtemp(prefix="unicon-packages-")
        try:
            root = Path(folder)
            async with httpx.AsyncClient(
                timeout=60, follow_redirects=False, trust_env=False
            ) as client:

                async def one(language: str, entry: dict[str, object]) -> dict[str, LanguageLock]:
                    return await self._language(
                        language, entry, root, client, files, cap=cap, proceed=proceed
                    )

                lock = await locked_sets(asked, previous, one, proceed)
            yield PreparedEnvironment(lock, files)
        finally:
            await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)

    async def _language(
        self,
        language: str,
        entry: dict[str, object],
        root: Path,
        client: httpx.AsyncClient,
        files: dict[str, Path],
        *,
        cap: int,
        proceed: Callable[[], Awaitable[None]] | None,
    ) -> dict[str, LanguageLock]:
        """`language` locked as `entry` asks, on each platform, its pieces
        downloaded into `root` and listed in `files`. A Python source that
        holds C code has the toolchain solved again with a C compiler, the
        one its `conda` asks for if it does, at the Python version its
        packages were resolved for, and the first solve's pieces the second
        does not name are left out of `files`."""
        found: dict[str, LanguageLock] = {}
        tool = TOOLS[language]
        version = entry.get("version")
        packages = cast(list[str], entry.get("packages", []))
        conda = cast(list[str], entry.get("conda", []))
        source = SOURCES.get(language)
        specs = [f"{tool} {version}.*" if version else _offered(language)]
        if companion := COMPANIONS.get(language):
            specs.append(_offered(companion))
        if source == "r":
            specs.extend(f"r-{_spec(each)}" for each in packages)
        if language in ("c", "cpp") and conda:
            specs.append("pkg-config")
        specs.extend(_spec(each) for each in conda)
        newest_before = None if version else datetime.now(UTC) - timedelta(days=14)

        async def solved_with(
            specs: list[str],
        ) -> tuple[dict[str, list[CondaPiece]], int, set[str]]:
            """The solve of `specs`, the most a platform's pieces come to,
            and the pieces it downloaded into `files`."""
            solved = await self.registry.solve(language, specs, newest_before)
            largest = max(_size(records) for records in solved.values())
            if largest > cap:
                raise TooLarge(
                    f"The {language} toolchain and packages come to "
                    f"{size_in_words(largest)}, more than {size_in_words(cap)}."
                )
            added: set[str] = set()
            for records in solved.values():
                for piece in records:
                    if piece.sha256 not in files:
                        if proceed is not None:
                            await proceed()
                        path = root / piece.sha256
                        await _download(client, piece, path)
                        await asyncio.to_thread(_check_scripts, path, piece)
                        files[piece.sha256] = path
                        added.add(piece.sha256)
            return solved, largest, added

        solved, largest, first = await solved_with(specs)
        jars: list[MavenJar] = []
        trees: dict[str, list[NpmPackage]] = {platform: [] for platform in PLATFORMS}
        if packages and source == "maven":
            if proceed is not None:
                await proceed()
            jars, downloaded = await self.maven.resolve(packages, root, cap=cap - largest)
            files.update(downloaded)
        elif packages and source == "npm":
            held = {
                platform: await asyncio.to_thread(_node_places, records, files)
                for platform, records in solved.items()
            }
            trees, downloaded = await self.npm.resolve(
                packages,
                root,
                client,
                cap=cap - largest,
                proceed=proceed,
                held=held,
            )
            files.update(downloaded)
        pythons: dict[str, Python] = {}
        for platform, records in solved.items():
            total = (
                _size(records)
                + sum(jar.size for jar in jars)
                + sum({each.sha256: each.size for each in trees[platform]}.values())
            )
            if total > cap:
                raise TooLarge(
                    f"The {language} toolchain and packages come to "
                    f"{size_in_words(total)}, more than {size_in_words(cap)}."
                )
            pythons[platform] = Python()
            if packages and source == "pypi":
                pythons[platform], downloaded = await self.pypi.resolve(
                    packages,
                    _conda_version(records, tool),
                    platform,
                    root,
                    client,
                    cap=cap - total,
                )
                files.update(downloaded)
        needs_c = any(python.needs_c for python in pythons.values())
        if needs_c:
            # The solve keeps the tool's version the same on every platform.
            picked = _conda_version(solved[PLATFORMS[0]], tool)
            asks_c = any(each.split("=")[0] == TOOLS["c"] for each in conda)
            compiler = [] if asks_c else [_offered("c")]
            solved, _, _ = await solved_with([f"{tool} =={picked}", *compiler, *specs[1:]])
            named = {piece.sha256 for records in solved.values() for piece in records}
            for digest in first - named:
                del files[digest]
            for platform, records in solved.items():
                python = pythons[platform]
                total = (
                    _size(records)
                    + sum(wheel.size for wheel in (*python.wheels, *python.build))
                    + sum(sdist.size for sdist in python.sdists)
                )
                if total > cap:
                    raise TooLarge(
                        f"The {language} toolchain, its C compiler and packages come to "
                        f"{size_in_words(total)}, more than {size_in_words(cap)}."
                    )
        for platform, records in solved.items():
            python = pythons[platform]
            found[platform] = LanguageLock(
                asked=entry,
                picked=f"{tool} {_conda_version(records, tool)}",
                conda=records,
                pypi=python.wheels,
                sdists=python.sdists,
                build=python.build,
                maven=jars,
                npm=trees[platform],
                compiler=f"{TOOLS['c']} {_conda_version(records, TOOLS['c'])}" if needs_c else None,
                fingerprint=pieces_fingerprint(
                    records, python.wheels, jars, trees[platform], python.sdists, python.build
                ),
            )
        return found


def _size(records: list[CondaPiece]) -> int:
    """What a platform's conda pieces come to, each counted once."""
    return sum({piece.sha256: piece.size for piece in records}.values())


def _conda_version(records: list[CondaPiece], name: str) -> str:
    """The version of the conda package `name` among `records`."""
    return next(piece.version for piece in records if piece.name == name)


def _spec(entry: str) -> str:
    """A task's `name=version` entry as the conda spec of that version prefix."""
    return entry.replace("=", " ") + (".*" if "=" in entry else "")


def _offered(language: str) -> str:
    """The conda spec of the language's toolchain at any version it offers."""
    return f"{TOOLS[language]} {'|'.join(f'{each}.*' for each in VERSIONS[language])}"


async def _download(client: httpx.AsyncClient, piece: CondaPiece, path: Path) -> None:
    url = urlsplit(piece.url)
    if (
        url.scheme != "https"
        or url.netloc != "conda.anaconda.org"
        or not url.path.startswith("/conda-forge/")
        or url.query
        or url.fragment
    ):
        raise Rejected(f"{piece.name} did not come from conda-forge.")
    digest, size = hashlib.sha256(), 0
    try:
        async with client.stream("GET", piece.url) as response:
            response.raise_for_status()
            with path.open("wb") as output:
                async for chunk in response.aiter_bytes(1024 * 1024):
                    size += len(chunk)
                    if size > piece.size:
                        raise Rejected(f"{piece.name} was larger than its locked size.")
                    digest.update(chunk)
                    output.write(chunk)
    except httpx.HTTPError as error:
        raise Unavailable(f"Could not download {piece.name} from conda-forge.") from error
    if size != piece.size or digest.hexdigest() != piece.sha256:
        raise Rejected(f"{piece.name} did not match its locked size and SHA-256.")


def _members(path: Path, piece: CondaPiece) -> Iterator[tuple[tarfile.TarFile, tarfile.TarInfo]]:
    """Each file of a conda package, with the archive it is read from while
    it is the one yielded."""
    if piece.file_name.endswith(".conda"):
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.endswith(".tar.zst"):
                    with (
                        archive.open(name) as compressed,
                        ZstdFile(compressed) as stream,
                        tarfile.open(fileobj=stream, mode="r|") as content,
                    ):
                        for member in content:
                            yield content, member
    elif piece.file_name.endswith(".tar.bz2"):
        with tarfile.open(path) as archive:
            for member in archive:
                yield archive, member
    else:
        raise Rejected(f"{piece.name} has an unsupported conda archive format.")


def _node_places(records: list[CondaPiece], files: dict[str, Path]) -> dict[str, Held]:
    """Each place under `lib/` that the toolchain's conda packages install an
    npm package at, as npm's lock names a place (`node_modules/npm`), with
    the conda package that installs it and the version its `package.json`
    gives."""
    places: dict[str, Held] = {}
    versions: dict[str, str] = {}
    for piece in records:
        try:
            for archive, member in _members(files[piece.sha256], piece):
                parts = member.name.split("/")
                if parts[:2] != ["lib", "node_modules"] or len(parts) < 4:
                    continue
                end = 4 if parts[2].startswith("@") else 3
                if len(parts) <= end:
                    continue
                place = "/".join(parts[1:end])
                places.setdefault(place, Held(piece.name, None))
                if parts[end:] == ["package.json"] and member.isfile():
                    version = _version_of(archive, member)
                    if version is not None:
                        versions.setdefault(place, version)
        except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile, ZstdError) as error:
            raise Rejected(f"{piece.name} could not be inspected as a conda package.") from error
    return {place: Held(held.piece, versions.get(place)) for place, held in places.items()}


def _version_of(archive: tarfile.TarFile, member: tarfile.TarInfo) -> str | None:
    """The `version` an npm package's `package.json` gives, or None."""
    if member.size > PACKAGE_JSON_MOST:
        return None
    stream = archive.extractfile(member)
    if stream is None:
        return None
    try:
        version = json.loads(stream.read()).get("version")
    except ValueError, AttributeError, RecursionError:
        return None
    return version if isinstance(version, str) else None


def _check_scripts(path: Path, piece: CondaPiece) -> None:
    try:
        for _, member in _members(path, piece):
            if member.name.endswith(
                (
                    "-pre-link.sh",
                    "-post-link.sh",
                    "-pre-unlink.sh",
                    "-pre-link.bat",
                    "-post-link.bat",
                    "-pre-unlink.bat",
                )
            ):
                raise Rejected(
                    f"{piece.name} carries a link script and cannot be installed "
                    "with scripts disabled."
                )
    except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile, ZstdError) as error:
        raise Rejected(f"{piece.name} could not be inspected as a conda package.") from error

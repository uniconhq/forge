"""uv resolution of wheels for both grading platforms, with no project
configuration, and a package with no wheel taken by its source, which only
exec's box ever builds: its dependencies and what builds it are read from
its archive, never worked out by running it."""

import asyncio
import email.parser
import hashlib
import io
import os
import re
import tarfile
import tomllib
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
import uv
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from forge.domain.environment import Sdist, Wheel
from forge.domain.errors import Rejected, TooLarge, Unavailable
from forge.domain.yaml_models import size_in_words

TARGETS = {"linux-64": "x86_64-manylinux_2_28", "linux-aarch64": "aarch64-manylinux_2_28"}
MACHINES = {"linux-64": "x86_64", "linux-aarch64": "aarch64"}
SDIST_NAME = re.compile(r"[A-Za-z0-9_.+!-]+\.(?:tar\.gz|zip)")
LEGACY_BUILD = ["setuptools>=40.8.0"]
"""What builds a source that names nothing (PEP 517)."""
METADATA_MOST = 1024 * 1024
"""The most of a source's `PKG-INFO` or `pyproject.toml` read."""
C_SUFFIXES = (".c", ".pyx")
"""The files of a source that hold C code, or Cython's, which builds to C."""


@dataclass(frozen=True, slots=True)
class Python:
    """A platform's locked Python packages: the wheels installed, the
    sources built on the machine, the wheels those are built with, and
    whether any source holds C code, which the lock then holds a C compiler
    for."""

    wheels: list[Wheel] = field(default_factory=list)
    sdists: list[Sdist] = field(default_factory=list)
    build: list[Wheel] = field(default_factory=list)
    needs_c: bool = False


ROUNDS = 8
"""How many times the sources taken are worked out again before giving up."""
NO_WHEEL = re.compile(r"Wheels are required for `([^`]+)`")
"""How uv names a package it found no wheel of."""


class Unresolved(Rejected):
    """uv could not resolve the packages; `said` is its own error."""

    def __init__(self, python_version: str, said: str) -> None:
        super().__init__(
            f"The Python packages could not be resolved for Python {python_version}: {said}"
        )
        self.said = said


@dataclass(frozen=True, slots=True)
class _Source:
    sdist: Sdist
    needs: list[str]
    builds: list[str]
    needs_c: bool


class PypiResolver:
    async def resolve(
        self,
        packages: list[str],
        python_version: str,
        platform: str,
        root: Path,
        client: httpx.AsyncClient,
        *,
        cap: int,
    ) -> tuple[Python, dict[str, Path]]:
        files: dict[str, Path] = {}
        target = TARGETS[platform]
        sources: dict[str, _Source] = {}
        for _ in range(ROUNDS):
            needs = [need for each in sources.values() for need in each.needs]
            try:
                wheels = await _wheels(
                    [*packages, *needs],
                    "run",
                    python_version,
                    platform,
                    root,
                    client,
                    files,
                    dropped=list(sources),
                )
            except Unresolved as refused:
                # A package uv found no wheel of, and that has none alone, is taken by its source.
                named = [
                    name
                    for name in dict.fromkeys(NO_WHEEL.findall(refused.said))
                    if _key(name) not in sources
                    and not await _compiles([name], python_version, target, root)
                ]
                if not named:
                    raise
                limits = _limits([*packages, *needs], python_version, platform)
                for name in named:
                    sources[_key(name)] = await _sdist(
                        name, limits.get(_key(name)), python_version, platform, root, client
                    )
                continue
            if not sources:
                break
            # Every package's own limits on a source's version, the wheels' among them.
            asks = [*packages, *needs, *[r for w in wheels for r in _wheel_needs(files[w.sha256])]]
            limits = _limits(asks, python_version, platform)
            stale = [
                name
                for name, each in sources.items()
                if name in limits and not limits[name].specifier.contains(each.sdist.version)
            ]
            if not stale:
                break
            for name in stale:
                sources[name] = await _sdist(
                    name, limits[name], python_version, platform, root, client
                )
        else:
            raise Rejected("The Python packages' sources did not settle on one version each.")
        builds = [build for each in sources.values() for build in each.builds]
        tools = await _wheels(builds, "build", python_version, platform, root, client, files)
        for each in sources.values():
            files[each.sdist.sha256] = root / each.sdist.sha256
        found = Python(
            wheels,
            [each.sdist for each in sources.values()],
            tools,
            any(each.needs_c for each in sources.values()),
        )
        total = sum(each.size for each in (*found.wheels, *found.build)) + sum(
            each.size for each in found.sdists
        )
        if total > cap:
            raise TooLarge(f"The Python packages come to more than {size_in_words(cap)}.")
        return found, files


def _key(name: str) -> str:
    """A package's name as PyPI compares names (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _limits(asks: list[str], python_version: str, platform: str) -> dict[str, Requirement]:
    """What every ask that applies here says of each package: its versions
    and extras together."""
    here = _environment(python_version, platform)
    found: dict[str, Requirement] = {}
    for text in asks:
        asked = Requirement(text)
        if asked.marker is not None and not asked.marker.evaluate(here):
            continue
        key = _key(asked.name)
        if key in found:
            found[key].specifier &= asked.specifier
            found[key].extras |= asked.extras
        else:
            asked.marker = None
            found[key] = asked
    return found


def _wheel_needs(path: Path) -> list[str]:
    """The `Requires-Dist` of the wheel at `path`, from its own METADATA."""
    with zipfile.ZipFile(path) as archive:
        name = next(
            each
            for each in archive.namelist()
            if each.count("/") == 1 and each.endswith(".dist-info/METADATA")
        )
        message = email.parser.BytesParser().parse(io.BytesIO(archive.read(name)), headersonly=True)
    return message.get_all("Requires-Dist", [])


async def _wheels(
    packages: list[str],
    name: str,
    python_version: str,
    platform: str,
    root: Path,
    client: httpx.AsyncClient,
    files: dict[str, Path],
    *,
    dropped: Sequence[str] = (),
) -> list[Wheel]:
    """The wheels `packages` resolve to, downloaded into `root`, leaving out
    the packages `dropped`, which are taken by their sources."""
    if not packages:
        return []
    requirements = _written(root, f"{name}.in", packages)
    output = root / f"pylock.{name}-{platform}.toml"
    await _compile(requirements, output, TARGETS[platform], python_version, dropped)
    resolved = tomllib.loads(output.read_text())
    wheels: list[Wheel] = []
    for package in resolved.get("packages", []):
        candidates = package.get("wheels", [])
        if not candidates:
            raise Rejected(
                f"{package['name']} has no ready-built wheel for Python "
                f"{python_version} on {platform}."
            )
        piece = candidates[0]
        name_of = _pypi_file(piece["url"])
        if not name_of.endswith(".whl"):
            raise Rejected("The package registry did not name a wheel.")
        wheel = Wheel(
            name=package["name"],
            version=package["version"],
            file_name=name_of,
            sha256=piece["hashes"]["sha256"],
            size=piece["size"],
        )
        wheels.append(wheel)
        path = root / wheel.sha256
        if not path.exists():
            await _download(client, piece["url"], path, wheel)
        files[wheel.sha256] = path
    return wheels


def _pypi_file(link: str) -> str:
    """The file name of a link into PyPI's store, refusing any other."""
    url = urlsplit(link)
    if (
        url.scheme != "https"
        or url.hostname != "files.pythonhosted.org"
        or url.username
        or url.password
    ):
        raise Rejected("The package did not come from PyPI's store.")
    name = unquote(url.path.rsplit("/", 1)[-1])
    if "/" in name or "\\" in name:
        raise Rejected("The package registry did not name a file.")
    return name


async def _compiles(packages: list[str], python_version: str, target: str, root: Path) -> bool:
    try:
        await _compile(
            _written(root, "alone.in", packages), root / "pylock.alone.toml", target, python_version
        )
    except Unresolved:
        return False
    return True


def _written(root: Path, name: str, packages: list[str]) -> Path:
    path = root / name
    path.write_text("\n".join(packages) + "\n")
    return path


async def _sdist(
    name: str,
    limit: Requirement | None,
    python_version: str,
    platform: str,
    root: Path,
    client: httpx.AsyncClient,
) -> _Source:
    """The newest source of `name` within `limit` for `python_version`,
    downloaded into `root`, with what it needs to run and to build, as its
    archive says them: its `PKG-INFO`'s `Requires-Dist` for this platform
    and the extras asked, and its `pyproject.toml`'s build requirements, or
    setuptools."""
    asked = limit or Requirement(name)
    try:
        answer = await client.get(f"https://pypi.org/pypi/{asked.name}/json")
        answer.raise_for_status()
        releases = answer.json().get("releases", {})
    except (httpx.HTTPError, ValueError) as error:
        raise Unavailable(f"Could not read {asked.name} from PyPI.") from error
    picked = None
    for text in sorted(releases, key=lambda each: _version_key(each) or Version("0"), reverse=True):
        version = _version_key(text)
        if version is None or not asked.specifier.contains(version):
            continue
        for each in releases[text]:
            if (
                each.get("packagetype") == "sdist"
                and not each.get("yanked")
                and _runs_on(asked.name, text, each.get("requires_python"), python_version)
            ):
                picked = (text, each)
                break
        if picked is not None:
            break
    if picked is None:
        raise Rejected(
            f"{asked.name} has no wheel, and no source within {asked.specifier or 'any version'} "
            f"for Python {python_version} on {platform}."
        )
    version_text, piece = picked
    file_name = _pypi_file(piece["url"])
    if not SDIST_NAME.fullmatch(file_name):
        raise Rejected(f"{asked.name}'s source is not a .tar.gz or .zip archive.")
    sdist = Sdist(
        name=asked.name,
        version=version_text,
        file_name=file_name,
        sha256=piece["digests"]["sha256"],
        size=piece["size"],
    )
    path = root / sdist.sha256
    if not path.exists():
        await _download(client, piece["url"], path, sdist)
    pkg_info, pyproject, needs_c = await asyncio.to_thread(_metadata, path, file_name)
    needs = _needs(asked.name, pkg_info, python_version, platform, asked.extras)
    return _Source(sdist, needs, _builds(pyproject), needs_c)


def _runs_on(name: str, version: str, needs: str | None, python_version: str) -> bool:
    """Whether a release's source says it runs on `python_version`."""
    if not needs:
        return True
    try:
        return SpecifierSet(needs).contains(python_version)
    except InvalidSpecifier as error:
        raise Rejected(
            f"PyPI gives the Python versions {name} {version} runs on as {needs!r}, "
            "which cannot be read."
        ) from error


def _version_key(text: str) -> Version | None:
    try:
        return Version(text)
    except InvalidVersion:
        return None


def _metadata(path: Path, name: str) -> tuple[bytes, bytes | None, bool]:
    """The source's own `PKG-INFO` and `pyproject.toml`, at its top folder,
    and whether it holds C code (`C_SUFFIXES`)."""
    found: dict[str, bytes] = {}
    wanted = ("PKG-INFO", "pyproject.toml")
    needs_c = False
    try:
        if name.endswith(".zip"):
            with zipfile.ZipFile(path) as archive:
                for info in archive.infolist():
                    parts = info.filename.split("/")
                    needs_c = needs_c or info.filename.endswith(C_SUFFIXES)
                    if len(parts) == 2 and parts[1] in wanted and info.file_size <= METADATA_MOST:
                        found[parts[1]] = archive.read(info)
        else:
            with tarfile.open(path) as archive:
                for member in archive:
                    parts = member.name.split("/")
                    needs_c = needs_c or (member.isfile() and member.name.endswith(C_SUFFIXES))
                    if len(parts) == 2 and parts[1] in wanted and member.isfile():
                        if member.size > METADATA_MOST:
                            continue
                        stream = archive.extractfile(member)
                        if stream is not None:
                            found[parts[1]] = stream.read()
    except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile) as error:
        raise Rejected(f"{name} could not be read as a source archive.") from error
    if "PKG-INFO" not in found:
        raise Rejected(f"{name} has no PKG-INFO, so what it needs cannot be read.")
    return found["PKG-INFO"], found.get("pyproject.toml"), needs_c


def _environment(python_version: str, platform: str) -> dict[str, str]:
    """The marker values of a grading machine of `platform`."""
    return {
        "python_version": ".".join(python_version.split(".")[:2]),
        "python_full_version": python_version,
        "sys_platform": "linux",
        "platform_system": "Linux",
        "os_name": "posix",
        "platform_machine": MACHINES[platform],
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "extra": "",
    }


def _needs(
    name: str, pkg_info: bytes, python_version: str, platform: str, extras: set[str]
) -> list[str]:
    """The packages the source's `PKG-INFO` says it needs on `platform` with
    `extras`, refusing one whose needs are worked out only by building it."""
    message = email.parser.BytesParser().parse(io.BytesIO(pkg_info), headersonly=True)
    dynamic = {each.strip().lower() for each in message.get_all("Dynamic", [])}
    if "requires-dist" in dynamic:
        raise Rejected(
            f"{name} works out what it needs only by building it, which forge does not do. "
            "Name its packages instead."
        )
    here = _environment(python_version, platform)
    found = []
    for line in message.get_all("Requires-Dist", []):
        try:
            requirement = Requirement(line)
        except InvalidRequirement as error:
            raise Rejected(
                f"{name}'s source names a package it needs as {line!r}, which cannot be read."
            ) from error
        marker = requirement.marker
        if marker is None or any(
            marker.evaluate(here | {"extra": extra}) for extra in ("", *sorted(extras))
        ):
            requirement.marker = None
            found.append(str(requirement))
    return found


def _builds(pyproject: bytes | None) -> list[str]:
    """The packages that build the source, as its `pyproject.toml` names them."""
    if pyproject is None:
        return list(LEGACY_BUILD)
    try:
        system = tomllib.loads(pyproject.decode()).get("build-system", {})
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise Rejected("A source's pyproject.toml could not be read.") from error
    requires = system.get("requires", LEGACY_BUILD)
    if not isinstance(requires, list) or not all(isinstance(each, str) for each in requires):
        raise Rejected("A source's build requirements are not a list of packages.")
    return list(requires)


async def _compile(
    requirements: Path,
    output: Path,
    target: str,
    python_version: str,
    dropped: Sequence[str] = (),
) -> None:
    """Resolve `requirements` to wheels into the pylock file `output`, with
    every package `dropped` left out."""
    overrides = (
        [
            "--override",
            str(
                _written(
                    requirements.parent,
                    f"{requirements.stem}.overrides",
                    [f"{each}; sys_platform == 'never'" for each in dropped],
                )
            ),
        ]
        if dropped
        else []
    )
    # Configuration and environment variables cannot add a registry or a source.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("UV_", "PIP_"))
        and key not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    }
    process = await asyncio.create_subprocess_exec(
        uv.find_uv_bin(),
        "--no-config",
        "pip",
        "compile",
        str(requirements),
        "--only-binary",
        ":all:",
        "--generate-hashes",
        "--python-version",
        python_version,
        "--python-platform",
        target,
        "--index-url",
        "https://pypi.org/simple",
        *overrides,
        "--format",
        "pylock.toml",
        "--output-file",
        str(output),
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, error = await process.communicate()
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise Unresolved(python_version, error.decode(errors="replace")[-4000:])


async def _download(client: httpx.AsyncClient, url: str, path: Path, wheel: Wheel | Sdist) -> None:
    digest = hashlib.sha256()
    size = 0
    try:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            with path.open("wb") as output:
                async for chunk in response.aiter_bytes(1024 * 1024):
                    size += len(chunk)
                    if size > wheel.size:
                        raise Rejected(f"{wheel.file_name} was larger than its lock says.")
                    digest.update(chunk)
                    output.write(chunk)
    except httpx.HTTPError as error:
        raise Unavailable(f"Could not download {wheel.file_name} from PyPI.") from error
    if size != wheel.size or digest.hexdigest() != wheel.sha256:
        raise Rejected(f"{wheel.file_name} did not match its locked size and SHA-256.")

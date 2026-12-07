"""Checked task requirements and the immutable pieces each platform uses."""

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Literal

from packaging.requirements import InvalidRequirement, Requirement
from pydantic import ConfigDict, Field, PlainValidator, RootModel, model_validator

from forge.domain.environment.tools import EDITIONS, LANGUAGES, NAMES, SOURCES, TOOLS, VERSIONS
from forge.domain.yaml_models import Model, Problems, joined

PLATFORMS = ("linux-64", "linux-aarch64")
TASK_SET = "task"
"""The set of packages the task asks for, which the entrant's code and
every program not a workflow's own use. A workflow's own set is keyed by
what it asks for (`own_set`)."""
PreparationStatus = Literal["preparing", "ready", "refused", "replaced"]
"""Where a task's background package preparation stands."""
MOST_PACKAGES = 100
"""The most entries a language's `packages` may name."""


def _requirement(value: str) -> str | None:
    try:
        parsed = Requirement(value)
    except InvalidRequirement:
        return None
    return str(parsed) if parsed.url is None and parsed.marker is None else None


def _version(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value):
        return value
    raise ValueError("Name one version, such as 3.13")


VersionText = Annotated[str, PlainValidator(_version)]
CONDA_ENTRY = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)(?:(?:==?| +)([0-9]+(?:\.[0-9]+)*))?")
R_ENTRY = re.compile(r"([A-Za-z][A-Za-z0-9.]*)(?:(?:==?| +)([0-9]+(?:\.[0-9]+)*))?")
MAVEN_ENTRY = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*:[0-9][A-Za-z0-9._-]*\+?"
)
NPM_NAME = r"(?:@[A-Za-z0-9_~-][A-Za-z0-9_.~-]*/)?[A-Za-z0-9_~-][A-Za-z0-9_.~-]*"
"""An npm package's name, as exec reads one where npm's lock places it:
legacy names with capitals among them, and never `.` or `..`."""
NPM_ENTRY = re.compile(rf"({NPM_NAME})(?:@([0-9A-Za-z.^~<>=*+| -]*[0-9A-Za-z*]))?")


def _conda(value: object) -> str:
    if isinstance(value, str) and (found := CONDA_ENTRY.fullmatch(value)):
        name, version = found.groups()
        return name.lower() + (f"={version}" if version else "")
    raise ValueError(
        "A conda entry is a package name and optional version, such as libboost-headers=1.89"
    )


CondaText = Annotated[str, PlainValidator(_conda)]


def _r(value: str) -> str | None:
    if found := R_ENTRY.fullmatch(value):
        name, version = found.groups()
        return name.lower() + (f"={version}" if version else "")
    return None


def _maven(value: str) -> str | None:
    return value if MAVEN_ENTRY.fullmatch(value) and len(value) <= 300 else None


def _npm(value: str) -> str | None:
    if (found := NPM_ENTRY.fullmatch(value)) and len(found[1]) <= 214:
        return value
    return None


PACKAGES = {
    "pypi": (
        _requirement,
        "is not a package and version. Name a package from PyPI, such as numpy==2.3.*",
    ),
    "r": (
        _r,
        "is not an R package and version. Name a package from CRAN, such as testthat "
        "or ggplot2=3.5",
    ),
    "maven": (
        _maven,
        "is not a Maven package. Name its group, artifact and version, such as "
        "org.junit.jupiter:junit-jupiter:5.+",
    ),
    "npm": (
        _npm,
        "is not an npm package and version. Name a package from npm, such as jest@30 or chai",
    ),
}
"""How each source reads one `packages` entry, giving its usual form or None,
and what is said of an entry it cannot read."""


class LanguageEnvironment(Model):
    version: VersionText | None = None
    edition: str | None = None
    conda: list[CondaText] = Field(default_factory=list)
    packages: list[str] = Field(default_factory=list)


def _named(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


class Environment(RootModel[dict[str, LanguageEnvironment]]):
    """A task's `environment`: each language it names, with the version it
    picks from its list, Rust's edition too, its conda-forge packages and
    its own packages."""

    model_config = ConfigDict(frozen=True)
    root: dict[str, LanguageEnvironment] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def notebooks(cls, value: object) -> object:
        if isinstance(value, dict) and "ipynb" in value:
            raise ValueError("Notebooks use the python entry")
        return value

    @model_validator(mode="after")
    def agreement(self) -> Environment:
        problems = Problems()
        for name, entry in self.root.items():
            if name not in TOOLS:
                problems.add(
                    (name,), f"Unicon has no {name} toolchain. Name one of {joined(LANGUAGES)}."
                )
                continue
            offered = VERSIONS[name]
            if entry.version is not None and entry.version not in offered:
                problems.add(
                    (name, "version"),
                    f"{NAMES[name]} offers {' or '.join(offered)}. Name one of them, or none "
                    "for the newest.",
                )
            if entry.edition is not None:
                editions = EDITIONS.get(name)
                if editions is None:
                    problems.add((name, "edition"), f"{NAMES[name]} takes no edition.")
                elif entry.edition not in editions:
                    problems.add(
                        (name, "edition"),
                        f"{NAMES[name]} offers the editions {' or '.join(editions)}. Name one "
                        "of them, or none for the newest.",
                    )
            source = SOURCES.get(name)
            if source is None:
                if entry.packages:
                    problems.add(
                        (name, "packages"),
                        f"{NAMES[name]} takes no `packages` yet; use `conda` for conda-forge "
                        "packages",
                    )
                continue
            if len(entry.packages) > MOST_PACKAGES:
                problems.add(
                    (name, "packages"),
                    f"{NAMES[name]} takes at most {MOST_PACKAGES} packages. Name fewer.",
                )
                continue
            read, refusal = PACKAGES[source]
            for index, each in enumerate(entry.packages):
                if read(each) is None:
                    problems.add((name, "packages", index), f"{each} {refusal}")
        c, cpp = self.root.get("c"), self.root.get("cpp")
        if c and cpp and c.version and cpp.version and c.version != cpp.version:
            problems.add(
                ("cpp", "version"),
                f"C version {c.version} and C++ version {cpp.version} must agree",
            )
        for name, prefix in (("python", ""), ("r", "r-")):
            if (named := self.root.get(name)) is None:
                continue
            read = PACKAGES[SOURCES[name]][0]
            given = {
                _named(re.split(r"[^A-Za-z0-9_.-]", usual, maxsplit=1)[0])
                for each in named.packages
                if (usual := read(each)) is not None
            }
            conda = {_named(each.split("=", 1)[0]).removeprefix(prefix) for each in named.conda}
            if overlap := given & conda:
                problems.add(
                    (name,),
                    f"{', '.join(sorted(overlap))} is named in both "
                    f"{name}.packages and {name}.conda",
                )
        problems.raise_any()
        return self

    def requirements(self) -> dict[str, dict[str, object]]:
        """Each named language's entry in its usual form, as the lock records
        what was asked, a language with editions always naming one, the
        newest when the task names none."""
        found: dict[str, dict[str, object]] = {}
        for name, entry in self.root.items():
            asked = entry.model_dump(exclude_none=True, exclude_defaults=True)
            if name in EDITIONS:
                asked["edition"] = entry.edition or EDITIONS[name][0]
            if entry.packages:
                read = PACKAGES[SOURCES[name]][0]
                asked["packages"] = [read(each) for each in entry.packages]
            found[name] = asked
        return found

    def covering(self, languages: set[str]) -> Environment:
        given = self.requirements()
        return Environment.model_validate(
            {name: given.get(name, {}) for name in languages | given.keys()}
        )


class Wheel(Model):
    name: str
    version: str
    file_name: str
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size: Annotated[int, Field(ge=0)]


class Sdist(Model):
    """A Python package with no wheel, by its source, which each machine
    builds for itself in exec's box."""

    name: str
    version: str
    file_name: str
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size: Annotated[int, Field(ge=0)]


class CondaPiece(Model):
    name: str
    version: str
    build: str
    subdir: str
    file_name: str
    url: str
    size: Annotated[int, Field(ge=0)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    record: dict[str, object]


class MavenJar(Model):
    """One jar from Maven Central, placed as `file_name` in `/env/lib/java/`."""

    coord: str
    file_name: str
    url: str
    size: Annotated[int, Field(ge=0)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class NpmPackage(Model):
    """One npm tarball, unpacked at `path` below `/env/lib`, as
    `node_modules/jest` or `node_modules/a/node_modules/b`."""

    path: str
    name: str
    version: str
    url: str
    size: Annotated[int, Field(ge=0)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class LanguageLock(Model):
    asked: dict[str, object]
    picked: str
    fingerprint: str
    conda: list[CondaPiece] = Field(default_factory=list)
    pypi: list[Wheel] = Field(default_factory=list)
    sdists: list[Sdist] = Field(default_factory=list)
    build: list[Wheel] = Field(default_factory=list)
    """The wheels the sources build with, never installed."""
    maven: list[MavenJar] = Field(default_factory=list)
    npm: list[NpmPackage] = Field(default_factory=list)
    compiler: str | None = None
    """The C compiler `conda` holds beside the language, as `gcc 16.2.0`,
    when a source holds C code, which exec builds in a larger box."""


Locked = dict[str, dict[str, LanguageLock]]
"""One set's languages, by platform."""


Asked = dict[str, Environment]
"""What each set asks for, by its key."""


class EnvironmentLock(Model):
    """Each set's locked languages, by platform: the task's (`TASK_SET`)
    and each workflow's own, by the key of what it asks for (`own_set`)."""

    version: Literal[4] = 4
    prefix: Literal["/env"] = "/env"
    sets: dict[str, Locked]


def reused(
    previous: EnvironmentLock | None, language: str, entry: dict[str, object]
) -> dict[str, LanguageLock] | None:
    """`language`'s lock on each platform from any set of `previous` that
    asked for it as `entry`, so it is not resolved again."""
    for locked in previous.sets.values() if previous is not None else ():
        found = {platform: locked.get(platform, {}).get(language) for platform in PLATFORMS}
        if all(each is not None and each.conda and each.asked == entry for each in found.values()):
            return {platform: each for platform, each in found.items() if each is not None}
    return None


async def locked_sets(
    asked: Asked,
    previous: EnvironmentLock | None,
    one: Callable[[str, dict[str, object]], Awaitable[dict[str, LanguageLock]]],
    proceed: Callable[[], Awaitable[None]] | None,
) -> EnvironmentLock:
    """Each set's lock: each language asked the same way in any set is
    locked once, by `one`, or taken from `previous` when it asked the same."""
    done: dict[str, dict[str, LanguageLock]] = {}
    sets: dict[str, Locked] = {}
    for key, environment in asked.items():
        sets[key] = {platform: {} for platform in PLATFORMS}
        for language, entry in environment.requirements().items():
            memo = json.dumps([language, entry], sort_keys=True)
            if memo not in done:
                if proceed is not None:
                    await proceed()
                done[memo] = reused(previous, language, entry) or await one(language, entry)
            for platform in PLATFORMS:
                sets[key][platform][language] = done[memo][platform]
    return EnvironmentLock(sets=sets)


def own_set(environment: Environment | None) -> str:
    """The key of a workflow's own set: what it asks for, hashed, so its
    versions that ask the same share one."""
    asked = (environment or Environment()).requirements()
    return hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()


def fingerprint(hashes: list[str], prefix: str = "/env") -> str:
    return hashlib.sha256(
        json.dumps([prefix, *sorted(hashes)], separators=(",", ":")).encode()
    ).hexdigest()


def pieces_fingerprint(
    conda: Sequence[CondaPiece],
    pypi: Sequence[Wheel] = (),
    maven: Sequence[MavenJar] = (),
    npm: Sequence[NpmPackage] = (),
    sdists: Sequence[Sdist] = (),
    build: Sequence[Wheel] = (),
) -> str:
    """A language folder's name: every piece's SHA-256, with each jar's file
    name and each npm package's place in the tree, since the same files laid
    out otherwise make another folder, and each source and build wheel
    marked, as they are not installed as given."""
    return fingerprint(
        [piece.sha256 for piece in conda]
        + [wheel.sha256 for wheel in pypi]
        + [f"{sdist.sha256} sdist" for sdist in sdists]
        + [f"{wheel.sha256} build" for wheel in build]
        + [f"{jar.sha256} {jar.file_name}" for jar in maven]
        + [f"{package.sha256} {package.path}" for package in npm]
    )

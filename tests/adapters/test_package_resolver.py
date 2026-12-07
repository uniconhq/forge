"""The resolver uses only the fixed wheel registry and verifies every download."""

import asyncio
import hashlib
import io
import shutil
import tarfile
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from packaging.requirements import Requirement

from forge.adapters.registries import EnvironmentResolver, pypi
from forge.domain.environment import PLATFORMS, TASK_SET, CondaPiece, Environment, Wheel
from forge.domain.errors import Rejected, TooLarge


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    wheels = {platform: f"wheel for {platform}".encode() for platform in PLATFORMS}
    real_client = httpx.AsyncClient

    def download(request: httpx.Request) -> httpx.Response:
        if request.url.host == "conda.anaconda.org":
            return httpx.Response(200, content=archive())
        assert request.url.host == "files.pythonhosted.org"
        return httpx.Response(
            200,
            content=next(body for platform, body in wheels.items() if platform in request.url.path),
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(download), **kwargs),
    )
    monkeypatch.setenv("UV_INDEX_URL", "http://private.test")
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "http://private.test")

    class Process:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def compile(*args: str, **kwargs: Any) -> Process:
        assert args[1:4] == ("--no-config", "pip", "compile")
        assert args[args.index("--index-url") + 1] == "https://pypi.org/simple"
        assert args[args.index("--only-binary") + 1] == ":all:"
        assert args[args.index("--python-version") + 1] == "3.13"
        assert "--generate-hashes" in args
        assert not any(key.startswith(("UV_", "PIP_")) for key in kwargs["env"])
        target = args[args.index("--python-platform") + 1]
        platform = next(platform for platform, wanted in pypi.TARGETS.items() if wanted == target)
        output = Path(args[args.index("--output-file") + 1])
        assert output.name == f"pylock.run-{platform}.toml"
        body = wheels[platform]
        digest = hashlib.sha256(body).hexdigest()
        output.write_text(f'''[[packages]]
name = "numpy"
version = "2.3.0"
[[packages.wheels]]
url = "https://files.pythonhosted.org/packages/numpy-{platform}.whl"
size = {len(body)}
[packages.wheels.hashes]
sha256 = "{digest}"
''')
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", compile)
    return wheels


async def test_each_platform_is_resolved_and_each_wheel_is_verified_and_retained(
    registry: dict[str, bytes],
    tmp_path: Path,
) -> None:
    asked = Environment.model_validate({"python": {"packages": ["numpy>=2.3"]}})
    async with EnvironmentResolver(tmp_path, registry=Registry()).prepare(
        {TASK_SET: asked}, cap=1024 * 1024
    ) as prepared:
        assert set(prepared.lock.sets[TASK_SET]) == set(PLATFORMS)
        for platform, body in registry.items():
            (wheel,) = prepared.lock.sets[TASK_SET][platform]["python"].pypi
            assert wheel.sha256 == hashlib.sha256(body).hexdigest()
            assert prepared.files[wheel.sha256].read_bytes() == body
        paths = list(prepared.files.values())
    assert all(not path.exists() for path in paths)


async def test_the_folder_is_removed_off_the_event_loop(
    registry: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[Path] = []
    real = asyncio.to_thread

    async def threaded(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        if func is shutil.rmtree:
            removed.append(Path(args[0]))
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", threaded)
    asked = Environment.model_validate({"python": {"packages": ["numpy>=2.3"]}})
    async with EnvironmentResolver(tmp_path, registry=Registry()).prepare(
        {TASK_SET: asked}, cap=1024 * 1024
    ) as prepared:
        folder = next(iter(prepared.files.values())).parent

    assert removed == [folder] and not folder.exists()


async def test_the_environment_cap_is_checked_before_downloading(
    registry: dict[str, bytes],
    tmp_path: Path,
) -> None:
    asked = Environment.model_validate({"python": {"packages": ["numpy"]}})
    with pytest.raises(TooLarge, match=r"come to .*, more than 1 B"):
        async with EnvironmentResolver(tmp_path, registry=Registry()).prepare(
            {TASK_SET: asked}, cap=1
        ):
            pytest.fail("an oversized environment cannot be prepared")


def archive(script: bool = False, members: tuple[str, ...] | Mapping[str, bytes] = ()) -> bytes:
    """A conda package of `members`, each holding `exit` unless given its
    content."""
    given = members if isinstance(members, Mapping) else dict.fromkeys(members, b"exit")
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:bz2") as tar:
        for name, content in {
            **given,
            **({"bin/.python-post-link.sh": b"exit"} if script else {}),
        }.items():
            item = tarfile.TarInfo(name)
            item.size = len(content)
            tar.addfile(item, io.BytesIO(content))
    return output.getvalue()


class Registry:
    def __init__(
        self,
        script: bool = False,
        tool: str = "python",
        members: tuple[str, ...] | Mapping[str, bytes] = (),
    ) -> None:
        self.script = script
        self.tool = tool
        self.members = members
        self.calls: list[str] = []

    async def solve(
        self, language: str, specs: Any, newest_before: Any
    ) -> dict[str, list[CondaPiece]]:
        self.calls.append(language)
        body = archive(self.script, self.members)
        digest = hashlib.sha256(body).hexdigest()
        return {
            platform: [
                CondaPiece(
                    name=self.tool,
                    version="3.13",
                    build="test",
                    subdir=platform,
                    file_name="python.tar.bz2",
                    url="https://conda.anaconda.org/conda-forge/noarch/python.tar.bz2",
                    sha256=digest,
                    size=len(body),
                    record={},
                )
            ]
            for platform in PLATFORMS
        }


async def test_unchanged_language_records_are_reused_without_another_solve_or_download(
    registry: dict[str, bytes],
    tmp_path: Path,
) -> None:
    source = Registry()
    resolver = EnvironmentResolver(tmp_path, registry=source)
    asked = Environment.model_validate({"python": {"packages": ["numpy"]}})
    async with resolver.prepare({TASK_SET: asked}, cap=1024 * 1024) as first:
        previous = first.lock
    async with resolver.prepare({TASK_SET: asked}, cap=1024 * 1024, previous=previous) as second:
        assert second.lock == previous and second.files == {}
    assert source.calls == ["python"]


@pytest.mark.parametrize("allowed", [0, 1])
async def test_a_stopped_preparation_solves_and_downloads_nothing_more(
    registry: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allowed: int,
) -> None:
    import forge.adapters.registries as registries

    class Stopped(Exception):
        pass

    asked: list[int] = []
    downloads: list[str] = []

    async def proceed() -> None:
        asked.append(1)
        if len(asked) > allowed:
            raise Stopped

    async def downloaded(client: httpx.AsyncClient, piece: CondaPiece, path: Path) -> None:
        downloads.append(piece.name)

    monkeypatch.setattr(registries, "_download", downloaded)
    source = Registry()
    with pytest.raises(Stopped):
        async with EnvironmentResolver(tmp_path, registry=source).prepare(
            {TASK_SET: Environment.model_validate({"python": {}})}, cap=1024 * 1024, proceed=proceed
        ):
            pytest.fail("a stopped preparation yields nothing")
    assert source.calls == ["python"][:allowed] and downloads == []


async def test_a_link_script_is_refused_naming_the_package(
    registry: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import forge.adapters.registries as registries

    async def downloaded(client: httpx.AsyncClient, piece: CondaPiece, path: Path) -> None:
        path.write_bytes(archive(True))

    monkeypatch.setattr(registries, "_download", downloaded)
    with pytest.raises(Rejected, match="python carries a link script"):
        async with EnvironmentResolver(tmp_path, registry=Registry(True)).prepare(
            {TASK_SET: Environment.model_validate({"python": {}})},
            cap=1024 * 1024,
        ):
            pytest.fail("link scripts cannot be installed")


@pytest.mark.parametrize("version", [None, "3.15"])
async def test_unnamed_tools_age_fourteen_days_but_named_versions_do_not(
    registry: dict[str, bytes], tmp_path: Path, version: str | None
) -> None:
    from datetime import UTC, datetime, timedelta

    class Recording(Registry):
        async def solve(
            self, language: str, specs: Any, newest_before: Any
        ) -> dict[str, list[CondaPiece]]:
            assert specs == ["python 3.15.*"]
            if version:
                assert newest_before is None
            else:
                age = datetime.now(UTC) - newest_before
                assert timedelta(days=14) <= age < timedelta(days=14, seconds=5)
            return await super().solve(language, specs, newest_before)

    value = {"version": version} if version else {}
    async with EnvironmentResolver(tmp_path, registry=Recording()).prepare(
        {TASK_SET: Environment.model_validate({"python": value})}, cap=1024 * 1024
    ) as prepared:
        assert prepared.lock.sets[TASK_SET]["linux-64"]["python"].picked == "python 3.13"


@pytest.mark.parametrize(
    ("language", "entry", "specs"),
    [
        ("javascript", {}, ["nodejs 26.*|24.*"]),
        ("javascript", {"version": "24"}, ["nodejs 24.*"]),
        ("typescript", {}, ["typescript 6.0.*", "nodejs 26.*|24.*"]),
        ("kotlin", {}, ["kotlin 2.4.*", "openjdk 25.*"]),
        ("rust", {}, ["rust 1.99.*", "gcc 16.*"]),
        ("csharp", {}, ["dotnet 10.0.*"]),
        ("ruby", {"conda": ["libyaml"]}, ["ruby 4.0.*", "libyaml"]),
        (
            "r",
            {"packages": ["testthat", "data.table=1.17"]},
            ["r-base 4.6.*|4.5.*", "r-testthat", "r-data.table 1.17.*"],
        ),
        ("r", {"version": "4.5", "conda": ["r-ggplot2"]}, ["r-base 4.5.*", "r-ggplot2"]),
        ("cpp", {}, ["gxx 16.*"]),
        (
            "cpp",
            {"conda": ["gtest", "eigen=5.0"]},
            ["gxx 16.*", "pkg-config", "gtest", "eigen 5.0.*"],
        ),
        ("c", {"conda": ["zlib"]}, ["gcc 16.*", "pkg-config", "zlib"]),
    ],
)
async def test_each_language_solves_its_toolchain_its_companion_and_its_conda_libraries(
    registry: dict[str, bytes],
    tmp_path: Path,
    language: str,
    entry: dict[str, object],
    specs: list[str],
) -> None:
    from forge.domain.environment.tools import TOOLS

    asked: list[list[str]] = []

    class Recording(Registry):
        async def solve(
            self, language: str, specs: Any, newest_before: Any
        ) -> dict[str, list[CondaPiece]]:
            asked.append(specs)
            solved = await super().solve(language, specs, newest_before)
            return {
                platform: [piece.model_copy(update={"name": TOOLS[language]}) for piece in pieces]
                for platform, pieces in solved.items()
            }

    async with EnvironmentResolver(tmp_path, registry=Recording()).prepare(
        {TASK_SET: Environment.model_validate({language: entry})}, cap=1024 * 1024
    ) as prepared:
        assert prepared.lock.version == 4
        assert (
            prepared.lock.sets[TASK_SET]["linux-64"][language].picked == f"{TOOLS[language]} 3.13"
        )
    assert asked == [specs]


async def test_no_wheel_refusal_names_the_solved_python_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def compile(
        requirements: Path, output: Path, target: str, python_version: str, dropped: Any = ()
    ) -> None:
        assert python_version == "3.12.9"
        output.write_text('[[packages]]\nname="no-wheel"\nversion="1"\n')

    monkeypatch.setattr(pypi, "_compile", compile)
    async with httpx.AsyncClient() as client:
        with pytest.raises(
            Rejected, match=r"no-wheel has no ready-built wheel for Python 3\.12\.9"
        ):
            await pypi.PypiResolver().resolve(
                ["no-wheel"], "3.12.9", "linux-aarch64", tmp_path, client, cap=1024
            )


@pytest.mark.parametrize("truncated", [False, True])
async def test_a_malformed_conda_zstd_member_is_refused_without_leaving_preparation_pending(
    tmp_path: Path,
    truncated: bool,
) -> None:
    import zipfile
    from compression.zstd import compress

    from forge.adapters.registries import _check_scripts

    records = await Registry().solve("python", ["python"], None)
    piece = records["linux-64"][0].model_copy(update={"file_name": "python.conda"})
    path = tmp_path / "python.conda"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "pkg-python.tar.zst", compress(b"data")[:-1] if truncated else b"not zstd data"
        )
    with pytest.raises(Rejected, match="could not be inspected"):
        _check_scripts(path, piece)


def a_source(pkg_info: str, pyproject: str | None = None, more: Mapping[str, str] = {}) -> bytes:
    """A source archive holding `PKG-INFO`, when given `pyproject.toml`, and
    the `more` files."""
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for name, text in {"PKG-INFO": pkg_info, "pyproject.toml": pyproject, **more}.items():
            if text is None:
                continue
            item = tarfile.TarInfo(f"docopt-0.6.2/{name}")
            item.size = len(text.encode())
            tar.addfile(item, io.BytesIO(text.encode()))
    return output.getvalue()


def a_wheel(name: str, needs: tuple[str, ...] = ()) -> bytes:
    """A wheel holding only its METADATA, which says what it needs."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            f"{name}-1.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 1\n"
            + "".join(f"Requires-Dist: {each}\n" for each in needs),
        )
    return output.getvalue()


def source_registry(
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    *,
    versions: tuple[str, ...] = ("0.6.2",),
    wheels: Mapping[str, tuple[str, ...]] = {},
    requires_python: str | None = None,
) -> list[list[str]]:
    """PyPI holding docopt only as `body` at each of `versions`, and wheels
    of anything else, each needing what `wheels` says; a compile finds no
    wheel of docopt unless it is dropped, as uv says it. Each compile's
    requirements and what it dropped, in order."""
    compiled: list[list[str]] = []

    def sha(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    async def compile(
        requirements: Path, output: Path, target: str, python_version: str, dropped: Any = ()
    ) -> None:
        packages = requirements.read_text().split()
        compiled.append(packages + [f"-{each}" for each in dropped])
        named = {Requirement(each).name for each in packages}
        named |= {
            need.split(">")[0].split("<")[0] for each in named for need in wheels.get(each, ())
        }
        if "docopt" in named and "docopt" not in dropped:
            raise pypi.Unresolved(python_version, "hint: Wheels are required for `docopt` because")
        output.write_text(
            "".join(
                f'[[packages]]\nname = "{each}"\nversion = "1"\n[[packages.wheels]]\n'
                f'url = "https://files.pythonhosted.org/{each}-1-py3-none-any.whl"\n'
                f"size = {len(a_wheel(each, wheels.get(each, ())))}\n"
                f'hashes = {{sha256 = "{sha(a_wheel(each, wheels.get(each, ())))}"}}\n'
                for each in sorted(named - {"docopt"})
            )
        )

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "pypi.org":
            assert request.url.path == "/pypi/docopt/json"
            source = {
                "packagetype": "sdist",
                "url": "https://files.pythonhosted.org/docopt-0.6.2.tar.gz",
                "digests": {"sha256": hashlib.sha256(body).hexdigest()},
                "size": len(body),
                "requires_python": requires_python,
                "yanked": False,
            }
            return httpx.Response(
                200, json={"releases": {version: [source] for version in versions} | {"9": []}}
            )
        if request.url.path.endswith(".gz"):
            return httpx.Response(200, content=body)
        name = request.url.path.rsplit("/", 1)[-1].split("-1-")[0]
        return httpx.Response(200, content=a_wheel(name, wheels.get(name, ())))

    monkeypatch.setattr(pypi, "_compile", compile)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(answer), **kwargs),
    )
    return compiled


async def test_a_package_with_no_wheel_is_locked_by_its_source_with_what_it_needs_and_builds_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = a_source(
        "Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n"
        "Requires-Dist: six\nRequires-Dist: colorama; sys_platform == 'win32'\n",
        '[build-system]\nrequires = ["flit_core>=3"]\n',
    )
    compiled = source_registry(monkeypatch, body)
    async with httpx.AsyncClient() as client:
        found, files = await pypi.PypiResolver().resolve(
            ["docopt", "numpy"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
        )
    (sdist,) = found.sdists
    assert (sdist.name, sdist.version, sdist.file_name) == (
        "docopt",
        "0.6.2",
        "docopt-0.6.2.tar.gz",
    )
    assert (
        sdist.sha256 == hashlib.sha256(body).hexdigest()
        and files[sdist.sha256].read_bytes() == body
    )
    assert [each.name for each in found.wheels] == ["numpy", "six"]
    assert [each.name for each in found.build] == ["flit_core"]
    assert not found.needs_c
    # Nothing is built: the package uv names alone, then the rest without it, then what builds it.
    assert compiled == [
        ["docopt", "numpy"],
        ["docopt"],
        ["docopt", "numpy", "six", "-docopt"],
        ["flit_core>=3"],
    ]


async def test_a_package_with_no_wheel_that_another_needs_is_taken_by_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """num2words has wheels and needs docopt, which has none."""
    source_registry(
        monkeypatch,
        a_source("Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n"),
        wheels={"num2words": ("docopt>=0.6.2",)},
    )
    async with httpx.AsyncClient() as client:
        found, _ = await pypi.PypiResolver().resolve(
            ["num2words"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
        )
    assert [each.name for each in found.wheels] == ["num2words"]
    assert [(each.name, each.version) for each in found.sdists] == [("docopt", "0.6.2")]


async def test_a_source_is_the_newest_version_every_package_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compiled = source_registry(
        monkeypatch,
        a_source("Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n"),
        versions=("0.6.2", "0.7"),
        wheels={"num2words": ("docopt<0.7",)},
    )
    async with httpx.AsyncClient() as client:
        found, _ = await pypi.PypiResolver().resolve(
            ["num2words"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
        )
    assert [(each.name, each.version) for each in found.sdists] == [("docopt", "0.6.2")]
    # 0.7 first, newest, then 0.6.2 once num2words's wheel says it needs less.
    assert compiled[-1] == ["setuptools>=40.8.0"]


async def test_a_source_needs_what_its_asked_extras_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_registry(
        monkeypatch,
        a_source(
            "Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n"
            "Requires-Dist: six; extra == 'cli'\nRequires-Dist: rich; extra == 'pretty'\n"
        ),
    )
    async with httpx.AsyncClient() as client:
        found, _ = await pypi.PypiResolver().resolve(
            ["docopt[cli]"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
        )
    assert [each.name for each in found.wheels] == ["six"]


async def test_a_package_uv_cannot_find_is_refused_with_uvs_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = "error: Because numpyy was not found in the package registry and you require numpyy"

    async def compile(
        requirements: Path, output: Path, target: str, python_version: str, dropped: Any = ()
    ) -> None:
        raise pypi.Unresolved(python_version, said)

    monkeypatch.setattr(pypi, "_compile", compile)
    async with httpx.AsyncClient() as client:
        with pytest.raises(Rejected) as refused:
            await pypi.PypiResolver().resolve(
                ["numpyy"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
            )
    assert said in str(refused.value) and "from PyPI" not in str(refused.value)


async def test_a_source_with_no_pyproject_builds_with_setuptools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_registry(monkeypatch, a_source("Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n"))
    async with httpx.AsyncClient() as client:
        found, _ = await pypi.PypiResolver().resolve(
            ["docopt"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
        )
    assert [each.name for each in found.build] == ["setuptools"] and found.wheels == []


async def test_a_source_whose_needs_are_known_only_by_building_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_registry(
        monkeypatch,
        a_source("Metadata-Version: 2.2\nName: docopt\nVersion: 0.6.2\nDynamic: Requires-Dist\n"),
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(Rejected, match="docopt works out what it needs only by building it"):
            await pypi.PypiResolver().resolve(
                ["docopt"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
            )


async def test_a_source_naming_a_need_that_cannot_be_read_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_registry(
        monkeypatch,
        a_source("Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\nRequires-Dist: six >=\n"),
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(Rejected) as refused:
            await pypi.PypiResolver().resolve(
                ["docopt"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
            )
    assert refused.value.detail == (
        "docopt's source names a package it needs as 'six >=', which cannot be read."
    )


async def test_a_source_whose_python_versions_cannot_be_read_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_registry(
        monkeypatch,
        a_source("Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n"),
        requires_python=">=3.6.*",
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(Rejected) as refused:
            await pypi.PypiResolver().resolve(
                ["docopt"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
            )
    assert refused.value.detail == (
        "PyPI gives the Python versions docopt 0.6.2 runs on as '>=3.6.*', which cannot be read."
    )


@pytest.mark.parametrize("name", ["src/speedups.c", "docopt/_fast.pyx"])
async def test_a_source_holding_c_or_cython_code_needs_a_c_compiler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    source_registry(
        monkeypatch,
        a_source("Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n", more={name: "int x;"}),
    )
    async with httpx.AsyncClient() as client:
        found, _ = await pypi.PypiResolver().resolve(
            ["docopt"], "3.13", "linux-64", tmp_path, client, cap=1024 * 1024
        )
    assert found.needs_c


@pytest.mark.parametrize(("more", "needs_c"), [({}, False), ({"src/speedups.c": b"int x;"}, True)])
def test_a_zip_source_holding_c_code_needs_a_c_compiler(
    tmp_path: Path, more: Mapping[str, bytes], needs_c: bool
) -> None:
    path = tmp_path / "docopt-0.6.2.zip"
    pkg_info = b"Metadata-Version: 2.1\nName: docopt\nVersion: 0.6.2\n"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in {"PKG-INFO": pkg_info, "docopt.py": b"", **more}.items():
            archive.writestr(f"docopt-0.6.2/{name}", content)
    assert pypi._metadata(path, path.name) == (pkg_info, None, needs_c)


@pytest.mark.parametrize("needs_c", [False, True])
async def test_a_source_holding_c_code_solves_python_again_with_a_c_compiler_at_its_version(
    registry: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, needs_c: bool
) -> None:
    asked: list[list[str]] = []

    class Recording(Registry):
        async def solve(
            self, language: str, specs: Any, newest_before: Any
        ) -> dict[str, list[CondaPiece]]:
            asked.append(specs)
            solved = await super().solve(language, specs, newest_before)
            if not any(spec.startswith("gcc ") for spec in specs):
                return solved
            return {
                platform: [
                    *pieces,
                    pieces[0].model_copy(update={"name": "gcc", "version": "16.2.0"}),
                ]
                for platform, pieces in solved.items()
            }

    async def resolve(
        self: pypi.PypiResolver,
        packages: list[str],
        python_version: str,
        platform: str,
        root: Path,
        client: httpx.AsyncClient,
        *,
        cap: int,
    ) -> tuple[pypi.Python, dict[str, Path]]:
        assert python_version == "3.13"
        return pypi.Python(needs_c=needs_c), {}

    monkeypatch.setattr(pypi.PypiResolver, "resolve", resolve)
    environment = Environment.model_validate({"python": {"packages": ["docopt"]}})
    async with EnvironmentResolver(tmp_path, registry=Recording()).prepare(
        {TASK_SET: environment}, cap=1024 * 1024
    ) as prepared:
        locked = prepared.lock.sets[TASK_SET]
    if needs_c:
        assert asked == [["python 3.15.*"], ["python ==3.13", "gcc 16.*"]]
    else:
        assert asked == [["python 3.15.*"]]
    for platform in PLATFORMS:
        python = locked[platform]["python"]
        assert python.picked == "python 3.13"
        assert python.compiler == ("gcc 16.2.0" if needs_c else None)
        assert [piece.name for piece in python.conda] == ["python", *(["gcc"] if needs_c else [])]


async def test_the_first_solves_pieces_the_compilers_solve_does_not_name_are_not_kept(
    registry: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Solved again with a C compiler, the toolchain may hold other pieces
    than the first solve did; only what the lock names is uploaded."""
    import forge.adapters.registries as registries

    class Moving(Registry):
        async def solve(
            self, language: str, specs: Any, newest_before: Any
        ) -> dict[str, list[CondaPiece]]:
            solved = await super().solve(language, specs, newest_before)
            again = any(spec.startswith("gcc ") for spec in specs)
            extra = {"name": "gcc", "version": "16.2.0", "sha256": "2" * 64}
            if not again:
                extra = {"name": "libfirst", "sha256": "1" * 64}
            return {
                platform: [*pieces, pieces[0].model_copy(update=extra)]
                for platform, pieces in solved.items()
            }

    async def downloaded(client: httpx.AsyncClient, piece: CondaPiece, path: Path) -> None:
        path.write_bytes(archive())

    async def resolve(*args: Any, **kwargs: Any) -> tuple[pypi.Python, dict[str, Path]]:
        return pypi.Python(needs_c=True), {}

    monkeypatch.setattr(registries, "_download", downloaded)
    monkeypatch.setattr(pypi.PypiResolver, "resolve", resolve)
    environment = Environment.model_validate({"python": {"packages": ["docopt"]}})
    async with EnvironmentResolver(tmp_path, registry=Moving()).prepare(
        {TASK_SET: environment}, cap=1024 * 1024
    ) as prepared:
        named = {
            piece.sha256
            for languages in prepared.lock.sets[TASK_SET].values()
            for piece in languages["python"].conda
        }
        assert "2" * 64 in named and "1" * 64 not in named
        assert set(prepared.files) == named


async def test_a_c_compiler_the_conda_packages_ask_for_is_the_one_solved_for(
    registry: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gcc the task names in Python's `conda` is not asked for twice, at
    another version, when a source holds C code."""
    asked: list[list[str]] = []

    class Recording(Registry):
        async def solve(
            self, language: str, specs: Any, newest_before: Any
        ) -> dict[str, list[CondaPiece]]:
            asked.append(specs)
            solved = await super().solve(language, specs, newest_before)
            gcc = {"name": "gcc", "version": "15.2.0"}
            return {
                platform: [*pieces, pieces[0].model_copy(update=gcc)]
                for platform, pieces in solved.items()
            }

    async def resolve(*args: Any, **kwargs: Any) -> tuple[pypi.Python, dict[str, Path]]:
        return pypi.Python(needs_c=True), {}

    monkeypatch.setattr(pypi.PypiResolver, "resolve", resolve)
    environment = Environment.model_validate(
        {"python": {"packages": ["docopt"], "conda": ["gcc=15"]}}
    )
    async with EnvironmentResolver(tmp_path, registry=Recording()).prepare(
        {TASK_SET: environment}, cap=1024 * 1024
    ) as prepared:
        locked = prepared.lock.sets[TASK_SET]
    assert asked == [["python 3.15.*", "gcc 15.*"], ["python ==3.13", "gcc 15.*"]]
    assert all(locked[platform]["python"].compiler == "gcc 15.2.0" for platform in PLATFORMS)


async def test_a_c_compiler_that_takes_the_packages_past_the_cap_is_refused(
    registry: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import forge.adapters.registries as registries

    class WithGcc(Registry):
        async def solve(
            self, language: str, specs: Any, newest_before: Any
        ) -> dict[str, list[CondaPiece]]:
            solved = await super().solve(language, specs, newest_before)
            if not any(spec.startswith("gcc ") for spec in specs):
                return solved
            gcc = {"name": "gcc", "sha256": "0" * 64, "size": 600}
            return {
                platform: [*pieces, pieces[0].model_copy(update=gcc)]
                for platform, pieces in solved.items()
            }

    async def downloaded(client: httpx.AsyncClient, piece: CondaPiece, path: Path) -> None:
        path.write_bytes(archive())

    wheel = Wheel(
        name="docopt", version="1", file_name="docopt-1-py3-none-any.whl", sha256="1" * 64, size=300
    )

    async def resolve(*args: Any, **kwargs: Any) -> tuple[pypi.Python, dict[str, Path]]:
        return pypi.Python(wheels=[wheel], needs_c=True), {}

    monkeypatch.setattr(registries, "_download", downloaded)
    monkeypatch.setattr(pypi.PypiResolver, "resolve", resolve)
    environment = Environment.model_validate({"python": {"packages": ["docopt"]}})
    # The toolchain fits with its compiler, but not with the packages beside it.
    with pytest.raises(TooLarge, match="its C compiler and packages come to"):
        async with EnvironmentResolver(tmp_path, registry=WithGcc()).prepare(
            {TASK_SET: environment}, cap=len(archive()) + 600
        ):
            pytest.fail("a compiler past the cap cannot be locked")

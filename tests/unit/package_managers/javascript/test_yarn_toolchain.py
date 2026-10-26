# SPDX-License-Identifier: GPL-3.0-only
import errno
import hashlib
import os
import tarfile
from io import BytesIO
from pathlib import Path
from subprocess import CalledProcessError
from unittest import mock

import pytest
from semver import Version

from hermeto.core.errors import (
    ChecksumVerificationFailed,
    FetchError,
    InvalidChecksum,
    PackageManagerError,
)
from hermeto.core.package_managers.javascript import yarn_toolchain as toolchain
from hermeto.core.package_managers.javascript.yarn_toolchain import (
    Yarn,
    _yarn_cache_dir,
)
from hermeto.core.rooted_path import RootedPath


def _make_tarball(entries: dict[str, bytes], directories: tuple[str, ...] = ()) -> BytesIO:
    """Build an in-memory .tar.gz with the given files and directories."""
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in directories:
            info = tarfile.TarInfo(name=name)
            info.type = tarfile.DIRTYPE
            tf.addfile(info)
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, BytesIO(data))
    buf.seek(0)
    return buf


@pytest.fixture(autouse=True)
def yarn_runner(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    """Simulate Node for the downloaded fixture artifacts."""

    def report_version(*, cmd: list[str], params: dict) -> str:
        binary = Path(cmd[1])
        if not binary.is_file():
            raise CalledProcessError(1, cmd, stderr="Cannot find module")
        release_dir = binary.parent.parent if binary.parent.name == "bin" else binary.parent
        return str(Version.parse(release_dir.name).replace(build=None)) + "\n"

    runner = mock.Mock(side_effect=report_version)
    monkeypatch.setattr(toolchain, "run_cmd", runner)
    return runner


@pytest.fixture
def yarn_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "yarn"
    monkeypatch.setattr(toolchain, "get_cache_dir", lambda: tmp_path)
    return cache


@pytest.fixture
def yarn_artifact(request: pytest.FixtureRequest) -> tuple[Version, bytes]:
    release = Version.parse(request.param)
    if release.major == 1:
        content = _make_tarball(
            {"package/bin/yarn.js": b"entry", "package/lib/cli.js": b"library"}
        ).getvalue()
    else:
        content = b"entry"
    return release, content


class TestYarnInstallation:
    @pytest.mark.parametrize("archive_root", ["package", "yarn-v1.22.22"])
    def test_publishes_classic_release_with_links_and_extra_files(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch, archive_root: str
    ) -> None:
        buf = BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in {
                "NOTICE": b"outside the release tree",
                f"{archive_root}/bin/yarn.js": b"entry",
                f"{archive_root}/lib/cli.js": b"library",
            }.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tf.addfile(member, BytesIO(data))

            symlink = tarfile.TarInfo(f"{archive_root}/bin/yarn")
            symlink.type = tarfile.SYMTYPE
            symlink.linkname = "yarn.js"
            tf.addfile(symlink)

            hardlink = tarfile.TarInfo(f"{archive_root}/lib/cli-copy.js")
            hardlink.type = tarfile.LNKTYPE
            hardlink.linkname = f"{archive_root}/lib/cli.js"
            tf.addfile(hardlink)

        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(buf.getvalue())
        )

        entry = Yarn.from_version(Version.parse("1.22.22")).binary
        release_dir = entry.parent.parent

        assert entry == yarn_cache / "1.22.22/bin/yarn.js"
        assert (release_dir / "bin/yarn").is_symlink()
        assert (release_dir / "bin/yarn").read_bytes() == b"entry"
        assert (release_dir / "lib/cli-copy.js").read_bytes() == b"library"
        assert not (release_dir / "NOTICE").exists()
        assert list(yarn_cache.iterdir()) == [release_dir]

    @pytest.mark.parametrize(
        "release, archive_root", [("1.22.22", "package"), ("1.22.19", "yarn-v1.22.19")]
    )
    def test_publishes_complete_classic_installation(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch, release: str, archive_root: str
    ) -> None:
        content = _make_tarball(
            {
                f"{archive_root}/bin/yarn.js": b"entry",
                f"{archive_root}/lib/cli.js": b"library",
                f"{archive_root}/lib/nested/module.js": b"module",
            },
            directories=(archive_root, f"{archive_root}/lib/nested", f"{archive_root}/empty"),
        ).getvalue()
        digest = hashlib.sha224(content).hexdigest()
        version = Version.parse(f"{release}+sha224.{digest}")
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(content)
        )

        entry = Yarn.from_version(version).binary

        assert entry == yarn_cache / str(version) / "bin/yarn.js"
        assert entry.read_bytes() == b"entry"
        assert (entry.parent.parent / "lib/cli.js").read_bytes() == b"library"
        assert (entry.parent.parent / "lib/nested/module.js").read_bytes() == b"module"
        assert (entry.parent.parent / "empty").is_dir()
        assert list(yarn_cache.iterdir()) == [yarn_cache / str(version)]
        assert not list((yarn_cache / str(version)).rglob("*.tgz"))

    def test_publishes_complete_berry_installation(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def download(_url: str, path: Path) -> None:
            path.write_bytes(b"berry-js-content")

        monkeypatch.setattr(toolchain, "download_binary_file", download)

        result = Yarn.from_version(Version.parse("4.6.0")).binary

        assert result == yarn_cache / "4.6.0" / "yarn.js"
        assert result.read_bytes() == b"berry-js-content"
        assert list(yarn_cache.iterdir()) == [yarn_cache / "4.6.0"]

    def test_download_failure_cleans_staging_directory(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def download(url: str, path: Path) -> None:
            path.write_bytes(b"incomplete download")
            raise OSError("download interrupted")

        monkeypatch.setattr(toolchain, "download_binary_file", download)

        with pytest.raises(PackageManagerError):
            Yarn.from_version(Version.parse("1.22.22"))

        assert list(yarn_cache.iterdir()) == []

    def test_missing_classic_entry_is_rejected_by_execution(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buf = _make_tarball({"package/README.md": b"no entry point"})
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda _url, path: path.write_bytes(buf.getvalue())
        )

        with pytest.raises(PackageManagerError) as exc_info:
            Yarn.from_version(Version.parse("1.22.22"))

        assert isinstance(exc_info.value.__cause__, PackageManagerError)
        assert isinstance(exc_info.value.__cause__.__cause__, CalledProcessError)
        release_dir = yarn_cache / "1.22.22"
        assert not (release_dir / "bin/yarn.js").exists()
        assert (release_dir / "README.md").read_bytes() == b"no entry point"
        assert list(yarn_cache.iterdir()) == [release_dir]

    def test_failed_extraction_is_not_cached_and_can_retry(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        archives = iter(
            [
                _make_tarball(
                    {
                        "package/bin/yarn.js": b"incomplete",
                        "package/lib/cli.js": b"library",
                        "package/../../escaped.js": b"unsafe",
                    }
                ),
                _make_tarball(
                    {"package/bin/yarn.js": b"complete", "package/lib/cli.js": b"library"}
                ),
            ]
        )
        download = mock.Mock(
            side_effect=lambda url, path: path.write_bytes(next(archives).getvalue())
        )
        monkeypatch.setattr(toolchain, "download_binary_file", download)
        version = Version.parse("1.22.22")

        with pytest.raises(PackageManagerError) as exc_info:
            Yarn.from_version(version)

        assert isinstance(exc_info.value.__cause__, tarfile.FilterError)
        assert list(yarn_cache.iterdir()) == []

        result = Yarn.from_version(version).binary

        assert download.call_count == 2
        assert result.read_bytes() == b"complete"
        assert (result.parent.parent / "lib/cli.js").read_bytes() == b"library"
        assert list(yarn_cache.iterdir()) == [yarn_cache / str(version)]

    @pytest.mark.parametrize("error", [PermissionError(), FileExistsError()])
    def test_cache_directory_creation_failure(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
    ) -> None:
        download = mock.Mock()
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        with mock.patch.object(Path, "mkdir", side_effect=error):
            with pytest.raises(PackageManagerError) as exc_info:
                Yarn.from_version(Version.parse("4.6.0"))

        assert exc_info.value.__cause__ is error
        download.assert_not_called()
        assert not yarn_cache.exists()

    @pytest.mark.parametrize(
        "missing_permission", [os.R_OK, os.W_OK, os.X_OK], ids=["read", "write", "search"]
    )
    def test_cache_permissions_checked_before_download(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch, missing_permission: int
    ) -> None:
        download = mock.Mock()
        monkeypatch.setattr(toolchain, "download_binary_file", download)
        # Simulate each missing permission even when tests run as root.
        monkeypatch.setattr(
            os, "access", lambda path, mode: path != yarn_cache or not (mode & missing_permission)
        )

        with pytest.raises(PackageManagerError) as exc_info:
            Yarn.from_version(Version.parse("4.6.0"))

        assert isinstance(exc_info.value.__cause__, PermissionError)
        download.assert_not_called()
        assert list(yarn_cache.iterdir()) == []

    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.get_cache_dir")
    def test_returns_yarn_subdir(self, mock_cache: mock.Mock, tmp_path: Path) -> None:
        mock_cache.return_value = tmp_path
        assert _yarn_cache_dir() == tmp_path / "yarn"

    @pytest.mark.parametrize("operation", ["TemporaryDirectory", "_prepare_artifact_path"])
    def test_failed_staging_setup_is_not_cached(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch, operation: str
    ) -> None:
        error = PermissionError(errno.EACCES, "Permission denied")
        download = mock.Mock()
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        with mock.patch.object(toolchain, operation, side_effect=error):
            with pytest.raises(PackageManagerError) as exc_info:
                Yarn.from_version(Version.parse("4.6.0"))

        assert exc_info.value.__cause__ is error
        download.assert_not_called()
        assert list(yarn_cache.iterdir()) == []

    def test_failed_extraction_write_cleans_staging_directory(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        content = _make_tarball(
            {"package/bin/yarn.js": b"entry", "package/lib/cli.js": b"library"}
        ).getvalue()
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(content)
        )
        error = OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(tarfile.TarFile, "extractall", side_effect=error):
            with pytest.raises(PackageManagerError) as exc_info:
                Yarn.from_version(Version.parse("1.22.22"))

        assert exc_info.value.__cause__ is error
        assert list(yarn_cache.iterdir()) == []

    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0"], indirect=True)
    def test_relative_cache_home_returns_absolute_entry_point(
        self,
        tmp_path: Path,
        yarn_artifact: tuple[Version, bytes],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        version, content = yarn_artifact
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("XDG_CACHE_HOME", "relative-cache")
        download = mock.Mock(side_effect=lambda url, path: path.write_bytes(content))
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        entry = Yarn.from_version(version).binary

        assert entry.is_absolute()
        assert entry.is_relative_to(tmp_path / "relative-cache")
        assert Yarn.from_version(version).binary == entry
        download.assert_called_once()

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        monkeypatch.chdir(project_dir)

        assert entry.read_bytes() == b"entry"

    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0", "4.6.0-rc.1"], indirect=True)
    def test_failed_download_is_not_cached_and_can_retry(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        version, content = yarn_artifact
        error = FetchError("Download interrupted")

        def interrupted_download(url: str, path: Path) -> None:
            path.write_bytes(b"partial download")
            raise error

        download = mock.Mock(side_effect=interrupted_download)
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        with pytest.raises(FetchError) as exc_info:
            Yarn.from_version(version)

        assert exc_info.value is error
        assert list(yarn_cache.iterdir()) == []

        download.side_effect = lambda url, path: path.write_bytes(content)
        entry = Yarn.from_version(version).binary

        assert entry.read_bytes() == b"entry"
        assert download.call_count == 2
        assert list(yarn_cache.iterdir()) == [yarn_cache / str(version)]

    def test_invalid_classic_tarball_is_not_cached(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(b"not a tarball")
        )

        with pytest.raises(PackageManagerError) as exc_info:
            Yarn.from_version(Version.parse("1.22.22"))

        assert isinstance(exc_info.value.__cause__, tarfile.ReadError)
        assert list(yarn_cache.iterdir()) == []

    def test_truncated_classic_tarball_is_not_cached(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        content = _make_tarball(
            {"package/bin/yarn.js": b"entry", "package/lib/cli.js": b"library"}
        ).getvalue()
        monkeypatch.setattr(
            toolchain,
            "download_binary_file",
            lambda url, path: path.write_bytes(content[: len(content) // 2]),
        )

        with pytest.raises(PackageManagerError) as exc_info:
            Yarn.from_version(Version.parse("1.22.22"))

        assert isinstance(exc_info.value.__cause__, EOFError)
        assert list(yarn_cache.iterdir()) == []

    def test_unexpected_installation_error_is_not_wrapped(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        error = RuntimeError("Unexpected installer failure")

        def failed_download(url: str, path: Path) -> None:
            path.write_bytes(b"partial download")
            raise error

        monkeypatch.setattr(toolchain, "download_binary_file", failed_download)

        with pytest.raises(RuntimeError) as exc_info:
            Yarn.from_version(Version.parse("1.22.22"))

        assert exc_info.value is error
        assert list(yarn_cache.iterdir()) == []

    @pytest.mark.parametrize("version", ["1.22.22", "4.6.0", "4.6.0-rc.1"])
    def test_does_not_redownload_an_existing_broken_release(
        self,
        yarn_cache: Path,
        version: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release = Version.parse(version)
        dest = yarn_cache / version
        dest.mkdir(parents=True)
        sentinel = dest / "existing-file"
        sentinel.write_bytes(b"unchanged")
        download = mock.Mock()
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        with pytest.raises(PackageManagerError):
            Yarn.from_version(release)
        download.assert_not_called()
        assert list(yarn_cache.iterdir()) == [dest]
        assert list(dest.iterdir()) == [sentinel]
        assert sentinel.read_bytes() == b"unchanged"

    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0", "4.6.0-rc.1"], indirect=True)
    def test_failed_publish_cleans_staging_directory(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        version, content = yarn_artifact
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(content)
        )
        error = PermissionError(errno.EACCES, "Permission denied")

        with mock.patch.object(Path, "rename", side_effect=error):
            with pytest.raises(PackageManagerError) as exc_info:
                Yarn.from_version(version)

        assert exc_info.value.__cause__ is error
        assert list(yarn_cache.iterdir()) == []

    @pytest.mark.parametrize("algorithm", ["sha1", "sha224", "sha512"])
    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0", "4.6.0-rc.1"], indirect=True)
    def test_downloads_release_url_and_verifies_artifact(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        monkeypatch: pytest.MonkeyPatch,
        algorithm: str,
    ) -> None:
        release, content = yarn_artifact
        digest = hashlib.new(algorithm, content).hexdigest()
        version = release.replace(build=f"{algorithm}.{digest}")
        download = mock.Mock(side_effect=lambda url, path: path.write_bytes(content))
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        result = Yarn.from_version(version).binary

        url_template = toolchain.CLASSIC_TARBALL_URL if release.major == 1 else toolchain.BERRY_URL
        download.assert_called_once_with(url_template.format(version=release), mock.ANY)
        assert result.read_bytes() == b"entry"
        assert result.is_relative_to(yarn_cache / str(version))
        assert list(yarn_cache.iterdir()) == [yarn_cache / str(version)]

    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0", "4.6.0-rc.1"], indirect=True)
    def test_checksum_mismatch_does_not_extract_or_cache(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release, content = yarn_artifact
        digest = hashlib.sha224(b"different artifact").hexdigest()
        version = release.replace(build=f"sha224.{digest}")
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(content)
        )
        extract = mock.Mock()
        monkeypatch.setattr(tarfile.TarFile, "extractall", extract)

        with pytest.raises(ChecksumVerificationFailed):
            Yarn.from_version(version)

        extract.assert_not_called()
        assert list(yarn_cache.iterdir()) == []

    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0", "4.6.0-rc.1"], indirect=True)
    def test_cache_reuse_requires_the_same_checksum(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release, content = yarn_artifact
        digest = hashlib.sha224(content).hexdigest()
        version = release.replace(build=f"sha224.{digest}")
        download = mock.Mock(side_effect=lambda url, path: path.write_bytes(content))
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        unverified_entry = Yarn.from_version(release).binary
        verified_entry = Yarn.from_version(version).binary

        assert unverified_entry != verified_entry
        assert download.call_count == 2
        assert Yarn.from_version(version).binary == verified_entry
        assert download.call_count == 2

        other_digest = hashlib.sha224(b"different artifact").hexdigest()
        with pytest.raises(ChecksumVerificationFailed):
            Yarn.from_version(release.replace(build=f"sha224.{other_digest}"))

        assert download.call_count == 3
        assert unverified_entry.read_bytes() == verified_entry.read_bytes() == b"entry"
        assert set(yarn_cache.iterdir()) == {yarn_cache / str(release), yarn_cache / str(version)}

    @pytest.mark.parametrize(
        "build",
        [
            "sha224",
            "sha224.abc",
            "sha224." + "g" * 56,
            "sha224." + "a" * 58,
            "unknown." + "a" * 56,
            "build.1",
        ],
    )
    def test_rejects_invalid_checksum_before_downloading(
        self, yarn_cache: Path, monkeypatch: pytest.MonkeyPatch, build: str
    ) -> None:
        download = mock.Mock()
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        with pytest.raises(InvalidChecksum):
            Yarn.from_version(Version.parse("4.6.0").replace(build=build))

        download.assert_not_called()
        assert not yarn_cache.exists()

    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0"], indirect=True)
    def test_factory_keeps_install_dir_for_new_and_cached_releases(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release, content = yarn_artifact
        spec = release.replace(build=f"sha224.{hashlib.sha224(content).hexdigest()}")
        download = mock.Mock(side_effect=lambda url, path: path.write_bytes(content))
        monkeypatch.setattr(toolchain, "download_binary_file", download)

        installed = Yarn.from_version(spec)
        cached = Yarn.from_version(spec)

        assert installed.install_dir == cached.install_dir == yarn_cache / str(spec)
        assert installed.install_dir.is_absolute()
        assert installed.binary == cached.binary
        assert installed.binary.is_relative_to(installed.install_dir)
        download.assert_called_once()

    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0"], indirect=True)
    def test_factory_keeps_the_verified_version(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        yarn_runner: mock.Mock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release, content = yarn_artifact
        spec = release.replace(build=f"sha224.{hashlib.sha224(content).hexdigest()}")
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(content)
        )

        yarn = Yarn.from_version(spec)

        assert yarn.binary.is_relative_to(yarn_cache / str(spec))
        assert str(yarn.version) == str(release)
        yarn_runner.assert_called_once()

    @pytest.mark.parametrize("reported_version", ["2.0.0", "2"])
    @pytest.mark.parametrize("yarn_artifact", ["1.22.22", "4.6.0"], indirect=True)
    def test_factory_rejects_wrong_or_invalid_reported_version(
        self,
        yarn_cache: Path,
        yarn_artifact: tuple[Version, bytes],
        yarn_runner: mock.Mock,
        monkeypatch: pytest.MonkeyPatch,
        reported_version: str,
    ) -> None:
        release, content = yarn_artifact
        monkeypatch.setattr(
            toolchain, "download_binary_file", lambda url, path: path.write_bytes(content)
        )
        yarn_runner.side_effect = None
        yarn_runner.return_value = reported_version

        with pytest.raises(PackageManagerError):
            Yarn.from_version(release)


@pytest.mark.parametrize(
    "env, expect_path",
    [
        (None, os.environ["PATH"]),
        ({}, os.environ["PATH"]),
        ({"yarn_global_folder": "/tmp/yarnberry"}, os.environ["PATH"]),
        ({"PATH": "/bin"}, "/bin"),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_run_yarn_cmd(
    mock_run_cmd: mock.Mock,
    env: dict[str, str] | None,
    expect_path: str,
    rooted_tmp_path: RootedPath,
) -> None:
    yarn_bin = Path("/cache/yarn/4.6.0/yarn.js")
    original_env = None if env is None else env.copy()
    Yarn(yarn_bin, install_dir=yarn_bin.parent)(
        ["info", "--json"], params={"cwd": rooted_tmp_path, "env": env}
    )

    expect_env = (env or {}) | {"PATH": expect_path, "NODE_USE_SYSTEM_CA": "1"}
    mock_run_cmd.assert_called_once_with(
        cmd=["node", str(yarn_bin), "info", "--json"],
        params={"cwd": rooted_tmp_path, "env": expect_env},
    )
    assert env == original_env


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_run_yarn_cmd_without_params(mock_run_cmd: mock.Mock) -> None:
    yarn_bin = Path("/cache/yarn/4.6.0/yarn.js")
    mock_run_cmd.return_value = "4.6.0\n"

    output = Yarn(yarn_bin, install_dir=yarn_bin.parent)(["--version"])

    assert output == "4.6.0\n"
    mock_run_cmd.assert_called_once_with(
        cmd=["node", str(yarn_bin), "--version"],
        params={"env": {"PATH": os.environ["PATH"], "NODE_USE_SYSTEM_CA": "1"}},
    )


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_run_yarn_cmd_forwards_params_without_mutating_them(
    mock_run_cmd: mock.Mock, tmp_path: Path
) -> None:
    yarn_bin = Path("/cache/yarn/4.6.0/yarn.js")
    params = {"cwd": tmp_path, "env": {"PATH": "/custom/bin"}, "timeout": 42}

    def run_cmd(*, cmd: list[str], params: dict) -> str:
        params.setdefault("capture_output", True)
        return "command output"

    mock_run_cmd.side_effect = run_cmd

    output = Yarn(yarn_bin, install_dir=yarn_bin.parent)(["info"], params=params)

    assert output == "command output"
    assert mock_run_cmd.call_args.kwargs["params"] == {
        "cwd": tmp_path,
        "env": {"PATH": "/custom/bin", "NODE_USE_SYSTEM_CA": "1"},
        "timeout": 42,
        "capture_output": True,
    }
    assert params == {"cwd": tmp_path, "env": {"PATH": "/custom/bin"}, "timeout": 42}


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_run_yarn_cmd_preserves_error_output(
    mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    cmd = ["install", "--mode", "skip-build"]
    yarn_bin = Path("/cache/yarn/4.6.0/yarn.js")
    output = "yarn stdout"
    mock_run_cmd.side_effect = CalledProcessError(
        1, ["node", str(yarn_bin), *cmd], output=output, stderr="unrelated stderr"
    )

    with pytest.raises(PackageManagerError) as exc_info:
        Yarn(yarn_bin, install_dir=yarn_bin.parent)(cmd, params={"cwd": rooted_tmp_path})

    assert exc_info.value.stderr == output


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_run_yarn_cmd_fail(
    mock_run_cmd: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    cmd = ["foo", "bar"]
    mock_run_cmd.side_effect = CalledProcessError(1, cmd=cmd)

    with pytest.raises(PackageManagerError):
        Yarn(Path("/cache/yarn/4.6.0/yarn.js"), install_dir=Path("/cache/yarn/4.6.0"))(
            cmd, params={"cwd": rooted_tmp_path}
        )


@pytest.mark.parametrize("entry_point", ["1.22.22/bin/yarn.js", "4.6.0/yarn.js"])
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_version_check_preserves_startup_failure(
    mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath, entry_point: str
) -> None:
    yarn_bin = rooted_tmp_path.path / "cache" / entry_point
    cmd = ["node", str(yarn_bin), "--version"]
    error = CalledProcessError(1, cmd=cmd, output="", stderr="Node startup error")
    mock_run_cmd.side_effect = error

    with pytest.raises(PackageManagerError) as exc_info:
        _ = Yarn(
            yarn_bin, install_dir=rooted_tmp_path.path / "cache" / entry_point.split("/")[0]
        ).version

    cause = exc_info.value.__cause__
    assert isinstance(cause, PackageManagerError)
    assert cause.__cause__ is error
    assert exc_info.value.stderr == error.stderr
    assert exc_info.value.solution is not None


@pytest.mark.parametrize(
    "version, entry",
    [("1.22.22", "bin/yarn.js"), ("4.6.0", "yarn.js"), ("4.6.0", "lib/yarn.js")],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_version_is_cached_per_toolchain_instance(
    mock_run_cmd: mock.Mock, tmp_path: Path, version: str, entry: str
) -> None:
    release_dir = tmp_path / "cache with spaces" / version
    binary = release_dir / entry
    mock_run_cmd.return_value = version + "\n"
    yarn = Yarn(binary, install_dir=release_dir)

    assert yarn.version == Version.parse(version)
    assert yarn.version == Version.parse(version)
    mock_run_cmd.assert_called_once_with(
        cmd=["node", str(binary), "--version"],
        params={
            "cwd": RootedPath(release_dir),
            "env": {
                "PATH": os.environ["PATH"],
                "NODE_USE_SYSTEM_CA": "1",
                "YARN_IGNORE_PATH": "true",
            },
        },
    )

    assert Yarn(binary, install_dir=release_dir).version == Version.parse(version)
    assert mock_run_cmd.call_count == 2


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_version_check_preserves_filesystem_failure(
    mock_run_cmd: mock.Mock, tmp_path: Path
) -> None:
    error = FileNotFoundError(errno.ENOENT, "No such file or directory")
    mock_run_cmd.side_effect = error

    with pytest.raises(PackageManagerError) as exc_info:
        _ = Yarn(tmp_path / "missing/yarn.js", install_dir=tmp_path / "missing").version

    assert exc_info.value.__cause__ is error
    assert exc_info.value.solution is not None


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_run_yarn_preserves_explicit_system_ca_setting(
    mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    env = {"PATH": "/custom/bin", "NODE_USE_SYSTEM_CA": "0"}
    mock_run_cmd.return_value = "command output"

    output = Yarn(Path("/cache/yarn.js"), install_dir=Path("/cache"))(
        ["info"], params={"cwd": rooted_tmp_path, "env": env}
    )

    assert output == "command output"
    assert mock_run_cmd.call_args.kwargs["params"]["env"] == env

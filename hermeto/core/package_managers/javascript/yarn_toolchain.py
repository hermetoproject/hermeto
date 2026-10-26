# SPDX-License-Identifier: GPL-3.0-only
"""Install and run Yarn releases from Hermeto's cache for hermetic builds.

Downloads are cached, so repeated requests will skip network usage.

Berry (v3+):
    We fetch the standalone yarn.js bundle directly from
    repo.yarnpkg.com and run it via `node`.

Classic (v1.x):
    The yarn npm package ships a full tree with a `bin/yarn.js` entry point.
    We extract the tree and point node at that entry.
"""

import errno
import hashlib
import logging
import os
import subprocess
import tarfile
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from string import hexdigits
from tempfile import TemporaryDirectory
from typing import Self

from semver import Version

from hermeto import APP_NAME
from hermeto.core.checksum import SUPPORTED_ALGORITHMS, ChecksumInfo, must_match_any_checksum
from hermeto.core.errors import InvalidChecksum, PackageManagerError
from hermeto.core.package_managers.general import download_binary_file
from hermeto.core.rooted_path import RootedPath
from hermeto.core.utils import get_cache_dir, run_cmd

log = logging.getLogger(__name__)

BERRY_URL = "https://repo.yarnpkg.com/{version}/packages/yarnpkg-cli/bin/yarn.js"
CLASSIC_TARBALL_URL = "https://registry.npmjs.org/yarn/-/yarn-{version}.tgz"


def _yarn_cache_dir() -> Path:
    """Create and check the directory used for downloaded Yarn releases."""
    cache_dir = get_cache_dir().absolute() / "yarn"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Directories also need search permission to access their contents.
        if not os.access(cache_dir, os.R_OK | os.W_OK | os.X_OK):
            raise PermissionError(
                errno.EACCES, "Permission denied, need rwx access to ", str(cache_dir)
            )
    except OSError as e:
        raise PackageManagerError(
            f"Could not use Yarn cache directory {cache_dir}: {e}",
            solution=(
                "Check the cache path, directory permissions, and available disk space, "
                "or set XDG_CACHE_HOME to a readable and writable directory."
            ),
        ) from e
    return cache_dir


def _get_checksum(version: Version) -> ChecksumInfo | None:
    """Read packageManager optional algorithm.hex checksum from version build metadata."""
    if version.build is None:
        return None

    algorithm, _, digest = version.build.partition(".")
    if (
        algorithm not in SUPPORTED_ALGORITHMS
        or not digest
        or any(char not in hexdigits for char in digest)
        or len(digest) != hashlib.new(algorithm).digest_size * 2
    ):
        raise InvalidChecksum(
            version.build,
            solution=(
                "Use yarn@<version>+<algorithm>.<hex-digest> in packageManager, "
                "with a supported hash algorithm and its complete hexadecimal digest."
            ),
        )
    return ChecksumInfo(algorithm, digest.lower())


def _verify_checksum(checksum: ChecksumInfo | None, artifact_path: Path) -> None:
    if checksum is not None:
        must_match_any_checksum(artifact_path, [checksum])


def _prepare_artifact_path(staging_dir: Path, is_classic: bool) -> tuple[Path, Path]:
    package_dir = staging_dir / "package"
    package_dir.mkdir()
    artifact_path = staging_dir / "yarn.tgz" if is_classic else package_dir / "yarn.js"

    return (artifact_path, package_dir)


@dataclass(frozen=True)
class Yarn:
    """A Yarn release installed in Hermeto's cache and invoked through Node."""

    binary: Path
    install_dir: Path

    @classmethod
    def from_version(cls, version: Version) -> Self:
        """Install a release and verify that its executable reports the requested version.

        :param version: exact Yarn version, optionally with a packageManager checksum.
        :raises PackageManagerError: if installation or version verification fails.
        """
        yarn = cls._install(version)
        expected_version = version.replace(build=None)
        if yarn.version != expected_version:
            raise PackageManagerError(
                f"{APP_NAME} expected yarn@{expected_version} but the installed binary "
                f"reports yarn@{yarn.version}.",
                solution="Remove the cached Yarn installation and retry the request.",
            )

        log.info("Processing the request using yarn@%s", yarn.version)
        return yarn

    def __call__(self, cmd: list[str], params: dict | None = None) -> str:
        """Run a command using this release.

        :param cmd: Yarn CLI arguments.
        :param params: optional subprocess arguments, such as cwd, env, and timeout.
        """
        params = dict(params or {})
        env = dict(params.get("env") or {})
        if "PATH" not in env and (self_path := os.environ.get("PATH")):
            env["PATH"] = self_path
        # Node needs this opt-in to respect certificates added to the OS trust store.
        env.setdefault("NODE_USE_SYSTEM_CA", "1")
        params["env"] = env

        try:
            return run_cmd(cmd=["node", str(self.binary), *cmd], params=params)
        except subprocess.CalledProcessError as e:
            # Yarn reports errors on stdout; Node startup errors use stderr.
            raise PackageManagerError(
                f"Yarn command failed: {' '.join(cmd)}", stderr=e.stdout or e.stderr
            ) from e

    @cached_property
    def version(self) -> Version:
        """The version reported by this executable, queried once per instance."""
        try:
            # Run from the installation directory to avoid loading the input project's
            # Yarn configuration during the version check.
            output = self(
                ["--version"],
                params={"cwd": RootedPath(self.install_dir), "env": {"YARN_IGNORE_PATH": "true"}},
            ).strip()
        except (PackageManagerError, OSError) as e:
            raise PackageManagerError(
                f"Could not run Yarn at {self.binary}.",
                solution=f"Remove the cached Yarn installation at {self.install_dir} and retry the request.",
                stderr=e.stderr if isinstance(e, PackageManagerError) else None,
            ) from e

        try:
            return Version.parse(output)
        except ValueError as e:
            raise PackageManagerError(
                "The command `yarn --version` did not return a valid semver."
            ) from e

    @classmethod
    def _install(cls, version: Version) -> Self:
        """Install a Yarn release into Hermeto's cache and return its toolchain.

        :param version: yarn version, optionally with a packageManager checksum.
        :return: toolchain with absolute binary and installation directory paths.
        :raises InvalidChecksum: when the checksum in the version is malformed or unsupported.
        :raises ChecksumVerificationFailed: when the downloaded artifact does not match the checksum.
        :raises FetchError: when the release download fails.
        :raises PackageManagerError: when the archive is invalid or installation fails.
        """
        checksum = _get_checksum(version)
        release = version.replace(build=None)
        is_classic = release < Version.parse("2.0.0")
        relative_entry_point = Path("bin/yarn.js") if is_classic else Path("yarn.js")
        url = (CLASSIC_TARBALL_URL if is_classic else BERRY_URL).format(version=release)
        dest_dir = _yarn_cache_dir() / str(version)
        entry_point = dest_dir / relative_entry_point

        if dest_dir.exists():
            log.debug("Using cached yarn %s at %s", version, entry_point)
            return cls(binary=entry_point, install_dir=dest_dir)

        log.info("Installing yarn@%s to %s", version, dest_dir)

        try:
            with TemporaryDirectory(prefix=f".{dest_dir.name}-", dir=dest_dir.parent) as temp_dir:
                artifact_path, package_dir = _prepare_artifact_path(Path(temp_dir), is_classic)
                download_binary_file(url, artifact_path)
                _verify_checksum(checksum, artifact_path)

                if is_classic:
                    with tarfile.open(artifact_path, "r:gz") as tf:
                        tf.extractall(package_dir, filter="data")
                    # Classic releases use either npm's package/ or yarn-v<version>/ layout.
                    package_dir /= (
                        "package" if (package_dir / "package").is_dir() else f"yarn-v{release}"
                    )

                package_dir.rename(dest_dir)
        except (tarfile.ReadError, tarfile.FilterError, EOFError) as e:
            raise PackageManagerError(
                f"Failed to extract yarn@{version} from {url}",
                solution="Retry the request.",
            ) from e
        except OSError as e:
            raise PackageManagerError(
                f"Could not install Yarn at {dest_dir}",
                solution="Check the cache path, directory permissions, and available disk space.",
            ) from e
        return cls(binary=entry_point, install_dir=dest_dir)

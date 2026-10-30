# SPDX-License-Identifier: GPL-3.0-only
"""
Parse the relevant files of a yarn project.

It also provides basic utility functions. The main logic to resolve and prefetch
the dependencies should be implemented in other modules.
"""

from dataclasses import dataclass, field
from typing import Any, Self

from pyarn import lockfile  # type: ignore

from hermeto.core.errors import InvalidLockfileFormat, LockfileNotFound, PackageRejected
from hermeto.core.package_managers.javascript.package_json import PackageJson
from hermeto.core.package_managers.javascript.yarn_toolchain import Yarn
from hermeto.core.rooted_path import RootedPath


@dataclass
class YarnLock:
    """A yarn.lock file."""

    data: dict[str, Any]
    yarn_lockfile: lockfile.Lockfile

    @classmethod
    def from_file(cls, path: RootedPath) -> Self:
        """Parse the content of a yarn.lock file."""
        try:
            yarn_lockfile = lockfile.Lockfile.from_file(path)
        except FileNotFoundError:
            raise LockfileNotFound(
                files=path.path,
                solution=(
                    "Please double-check that you have specified the correct path "
                    "to the package directory containing this file"
                ),
            )
        except ValueError as e:
            raise InvalidLockfileFormat(
                lockfile_path=path.path,
                err_details=str(e),
                solution="The yarn.lock file must be valid.",
            )

        if not yarn_lockfile:
            raise PackageRejected(
                reason="The yarn.lock file must not be empty",
                solution="Please verify the content of the file.",
            )

        return cls(yarn_lockfile.data, yarn_lockfile)


@dataclass
class Project:
    """Minimally, a directory containing yarn sources and parsed package.json."""

    source_dir: RootedPath
    package_json: PackageJson
    # Runtime configuration is assigned only after the selected release is verified.
    _yarn: Yarn | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def yarn(self) -> Yarn:
        """Return the configured Yarn toolchain."""
        if self._yarn is None:
            raise RuntimeError("Configure the Yarn toolchain before using it.")
        return self._yarn

    @yarn.setter
    def yarn(self, toolchain: Yarn) -> None:
        """Attach the configured Yarn toolchain."""
        self._yarn = toolchain

    @property
    def is_pnp_install(self) -> bool:
        """Is the project is using Plug'n'Play (PnP) workflow or not.

        This is determined by
        - `installConfig.pnp: true` in 'package.json'
        - the existence of file(s) with glob name '*.pnp.cjs'
        - the presence of an expanded node_modules directory
        For more details on PnP, see: https://classic.yarnpkg.com/en/docs/pnp
        """
        install_config = self.package_json.data.get("installConfig", {})
        pnp_enabled = install_config.get("pnp", False)

        pnp_cjs_exists = any(self.source_dir.path.glob("*.pnp.cjs"))
        node_modules_exists = self.source_dir.join_within_root("node_modules").exists()
        return pnp_enabled or pnp_cjs_exists or node_modules_exists

    @classmethod
    def from_source_dir(cls, source_dir: RootedPath) -> Self:
        """Create a Project from a sources directory path without configuring Yarn.

        The selected toolchain must be verified and assigned before accessing yarn.
        """
        package_json = PackageJson.from_dir(source_dir.path)
        return cls(source_dir, package_json)

# SPDX-License-Identifier: GPL-3.0-only
import json
from typing import Any

from hermeto.core.errors import InvalidLockfileFormat, LockfileNotFound, UnsupportedFeature
from hermeto.core.package_managers.nuget.models import NuGetPackage
from hermeto.core.rooted_path import RootedPath

SUPPORTED_LOCKFILE_VERSIONS = frozenset({1, 2})
REGENERATE_LOCKFILE_SOLUTION = "Regenerate the lockfile with `dotnet restore --use-lock-file`."

# Parsed content of packages.lock.json
LockfileData = dict[str, Any]


class Lockfile:
    """A NuGet packages.lock.json."""

    def __init__(self, path: RootedPath, data: LockfileData) -> None:
        if not isinstance(data, dict):
            raise InvalidLockfileFormat(
                path.path,
                "the lockfile is not a JSON object",
                solution=REGENERATE_LOCKFILE_SOLUTION,
            )

        version = data.get("version")
        if version not in SUPPORTED_LOCKFILE_VERSIONS:
            raise UnsupportedFeature(
                f"{path.path}: lockfile version {version} is unsupported, "
                f"supported versions: {sorted(SUPPORTED_LOCKFILE_VERSIONS)}",
                solution=(
                    "Use one of the supported lockfile versions. If you need a newer one, "
                    "please report your interest to the maintainers."
                ),
            )

        self.path = path
        self.data = data

    @classmethod
    def from_file(cls, project_dir: RootedPath) -> "Lockfile":
        """Load the lockfile of the project in project_dir."""
        lockfile_path = project_dir.join_within_root("packages.lock.json")
        if not lockfile_path.path.is_file():
            raise LockfileNotFound(
                lockfile_path.path,
                solution=(
                    "Generate the lockfile by setting the RestorePackagesWithLockFile property "
                    "to true in the project file and running `dotnet restore`, then commit it. "
                    "See https://learn.microsoft.com/en-us/nuget/consume-packages/"
                    "package-references-in-project-files#locking-dependencies"
                ),
            )

        try:
            with open(lockfile_path, "r") as file:
                data = json.load(file)
        except json.JSONDecodeError as e:
            raise InvalidLockfileFormat(
                lockfile_path.path,
                str(e),
                solution=REGENERATE_LOCKFILE_SOLUTION,
            ) from e

        return cls(lockfile_path, data)

    def resolve_packages(self) -> set[NuGetPackage]:
        """Return the packages pinned in the lockfile."""
        dependencies = self.data.get("dependencies")
        if not isinstance(dependencies, dict):
            raise InvalidLockfileFormat(
                self.path.path,
                "'dependencies' is missing or is not a JSON object",
                solution=REGENERATE_LOCKFILE_SOLUTION,
            )

        packages = set()
        for framework_packages in dependencies.values():
            for package_name, package_data in framework_packages.items():
                # Project entries are other projects in the repository, not packages to download
                if package_data.get("type") == "Project":
                    continue

                try:
                    version, content_hash = package_data["resolved"], package_data["contentHash"]
                except KeyError as e:
                    raise InvalidLockfileFormat(
                        self.path.path,
                        f"package '{package_name}' is missing {e}",
                        solution=REGENERATE_LOCKFILE_SOLUTION,
                    ) from e

                packages.add(NuGetPackage(package_name, version, content_hash))

        return packages

# SPDX-License-Identifier: GPL-3.0-only
from typing import Annotated, Self

from pydantic import BaseModel, Field, StringConstraints, ValidationError

from hermeto.core.errors import InvalidLockfileFormat, LockfileNotFound
from hermeto.core.package_managers.nuget.models import NuGetPackage
from hermeto.core.rooted_path import RootedPath

REGENERATE_LOCKFILE_SOLUTION = "Regenerate the lockfile with `dotnet restore --use-lock-file`."

# Target framework moniker, such as net8.0
TargetFramework = str

# Package ID consisting only of the characters NuGet allows in it
# https://github.com/NuGet/NuGet.Client/blob/7a84dac70389380433c19c244f6c26fc2df55688/src/NuGet.Core/NuGet.Packaging/PackageCreation/Utility/PackageIdValidator.cs#L27-L28
PackageId = Annotated[str, StringConstraints(pattern=r"^\w+([.-]\w+)*$", max_length=100)]


class _LockedPackage(BaseModel):
    resolved: str
    content_hash: str = Field(alias="contentHash")


class NuGetLockfile(BaseModel):
    """A NuGet packages.lock.json."""

    dependencies: dict[TargetFramework, dict[PackageId, _LockedPackage]]

    @classmethod
    def from_dir(cls, project_dir: RootedPath) -> Self:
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
            return cls.model_validate_json(lockfile_path.path.read_bytes())
        except ValidationError as e:
            error = e.errors()[0]
            location = " -> ".join(map(str, error["loc"]))

            raise InvalidLockfileFormat(
                lockfile_path.path,
                f"{location}: {error['msg']}" if location else error["msg"],
                solution=REGENERATE_LOCKFILE_SOLUTION,
            ) from e

    def resolve_packages(self) -> set[NuGetPackage]:
        """Return the packages pinned in the lockfile."""
        packages = set()
        for framework_packages in self.dependencies.values():
            for package_id, package in framework_packages.items():
                packages.add(NuGetPackage(package_id, package.resolved, package.content_hash))

        return packages

# SPDX-License-Identifier: GPL-3.0-only
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, ValidationError

from hermeto.core.errors import InvalidLockfileFormat, LockfileNotFound, UnsupportedFeature
from hermeto.core.package_managers.nuget.models import NuGetPackage
from hermeto.core.rooted_path import RootedPath

SUPPORTED_LOCKFILE_VERSIONS = frozenset({1, 2})
REGENERATE_LOCKFILE_SOLUTION = "Regenerate the lockfile with `dotnet restore --use-lock-file`."

# Target framework moniker, such as net8.0
TargetFramework = str

# Package ID consisting only of the characters NuGet allows in it
# https://github.com/NuGet/NuGet.Client/blob/7a84dac70389380433c19c244f6c26fc2df55688/src/NuGet.Core/NuGet.Packaging/PackageCreation/Utility/PackageIdValidator.cs#L27-L28
PackageId = Annotated[str, StringConstraints(pattern=r"^\w+([.-]\w+)*$", max_length=100)]


class _LockedPackage(BaseModel):
    type: Literal["Direct", "Transitive", "CentralTransitive"]
    resolved: str
    content_hash: str = Field(alias="contentHash")


class _LockedProject(BaseModel):
    type: Literal["Project"]


LockedDependency = Annotated[_LockedPackage | _LockedProject, Field(discriminator="type")]


# Validated before the rest, other versions may have a different layout
class _LockfileHeader(BaseModel):
    version: int


def _check_version_is_supported(version: int, lockfile_path: RootedPath) -> None:
    if version in SUPPORTED_LOCKFILE_VERSIONS:
        return

    raise UnsupportedFeature(
        f"{lockfile_path.path}: lockfile version {version} is unsupported, "
        f"supported versions: {sorted(SUPPORTED_LOCKFILE_VERSIONS)}",
        solution=(
            "Use one of the supported lockfile versions. If you need a newer one, "
            "please report your interest to the maintainers."
        ),
    )


class NuGetLockfile(BaseModel):
    """A NuGet packages.lock.json."""

    dependencies: dict[TargetFramework, dict[PackageId, LockedDependency]]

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

        content = lockfile_path.path.read_bytes()
        try:
            header = _LockfileHeader.model_validate_json(content)
            _check_version_is_supported(header.version, lockfile_path)

            return cls.model_validate_json(content)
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
            for package_id, dependency in framework_packages.items():
                if isinstance(dependency, _LockedProject):
                    continue

                packages.add(NuGetPackage(package_id, dependency.resolved, dependency.content_hash))

        return packages

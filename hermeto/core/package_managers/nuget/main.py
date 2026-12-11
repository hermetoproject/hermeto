# SPDX-License-Identifier: GPL-3.0-only
from hermeto.core.models.input import Request
from hermeto.core.models.output import RequestOutput
from hermeto.core.package_managers.nuget.feed import V3Feed
from hermeto.core.package_managers.nuget.lockfile import NuGetLockfile
from hermeto.core.package_managers.nuget.models import NuGetPackage, PackageSource

NUGET_ORG = PackageSource("nuget.org", "https://api.nuget.org/v3/index.json")


def fetch_nuget_source(request: Request) -> RequestOutput:
    """Download the NuGet packages listed in packages.lock.json of each project."""
    deps_dir = request.output_dir.re_root("deps/nuget")
    deps_dir.path.mkdir(parents=True, exist_ok=True)

    packages: set[NuGetPackage] = set()
    for project in request.nuget_packages:
        project_dir = request.source_dir.join_within_root(project.path)
        packages |= NuGetLockfile.from_dir(project_dir).resolve_packages()

    package_paths = {
        package: deps_dir.join_within_root(f"{package.name}.{package.version}.nupkg")
        for package in packages
    }

    V3Feed(NUGET_ORG).fetch(package_paths)

    return RequestOutput.from_obj_list(components=[])

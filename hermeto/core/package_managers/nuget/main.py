# SPDX-License-Identifier: GPL-3.0-only
import logging

from hermeto.core.errors import ChecksumVerificationFailed
from hermeto.core.models.input import Request
from hermeto.core.models.output import ProjectFile, RequestOutput
from hermeto.core.models.sbom import Annotation, create_backend_annotation
from hermeto.core.package_managers.nuget.config import hermetic_environment, hermetic_nuget_config
from hermeto.core.package_managers.nuget.content_hash import content_hash
from hermeto.core.package_managers.nuget.feed import V3Feed
from hermeto.core.package_managers.nuget.lockfile import NuGetLockfile
from hermeto.core.package_managers.nuget.models import NuGetPackage, PackageSource
from hermeto.core.rooted_path import RootedPath

log = logging.getLogger(__name__)

NUGET_ORG = PackageSource("nuget.org", "https://api.nuget.org/v3/index.json")


def fetch_nuget_source(request: Request) -> RequestOutput:
    """Download the NuGet packages listed in packages.lock.json of each project."""
    deps_dir = request.output_dir.re_root("deps/nuget")
    deps_dir.path.mkdir(parents=True, exist_ok=True)

    packages: set[NuGetPackage] = set()
    project_files: list[ProjectFile] = []
    for project in request.nuget_packages:
        project_dir = request.source_dir.join_within_root(project.path)
        packages |= NuGetLockfile.from_dir(project_dir).resolve_packages()
        project_files.append(hermetic_nuget_config(project_dir))

    package_paths = {
        package: deps_dir.join_within_root(f"{package.name}.{package.version}.nupkg")
        for package in packages
    }

    V3Feed(NUGET_ORG).fetch(package_paths)

    for package, path in package_paths.items():
        _verify_content_hash(package, path)

    components = [package.to_component() for package in packages]
    annotations: list[Annotation] = []
    if backend_annotation := create_backend_annotation(components, "x-nuget"):
        annotations.append(backend_annotation)

    return RequestOutput.from_obj_list(
        components=components,
        environment_variables=hermetic_environment(),
        project_files=project_files,
        annotations=annotations,
    )


def _verify_content_hash(package: NuGetPackage, path: RootedPath) -> None:
    actual = content_hash(path)
    if actual != package.content_hash:
        log.warning(
            "%s: content hash does not match (expected: %s, got: %s)",
            path.path.name,
            package.content_hash,
            actual,
        )

        raise ChecksumVerificationFailed(
            path.path.name,
            solution=(
                "Make sure packages.lock.json is up to date, e.g. by regenerating it with "
                "`dotnet restore --force-evaluate`. The same package version may also be "
                "locked with different content hashes in two projects."
            ),
        )

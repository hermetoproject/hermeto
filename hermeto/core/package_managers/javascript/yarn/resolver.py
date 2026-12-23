# SPDX-License-Identifier: GPL-3.0-only
"""
Resolve the dependency list for a yarn project.

It also performs the necessary validations to avoid allowing an invalid project to keep being
processed.
"""

import json
import logging
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from textwrap import dedent
from typing import Any, Self, assert_never
from urllib.parse import quote

import pydantic
from packageurl import PackageURL
from semver import Version

from hermeto import APP_NAME
from hermeto.core.config import get_config
from hermeto.core.constants import Mode
from hermeto.core.errors import (
    NotAGitRepo,
    PackageManagerError,
    PackageRejected,
    UnsupportedFeature,
)
from hermeto.core.models.property_semantics import PropertySet
from hermeto.core.models.sbom import (
    PROXY_COMMENT,
    PROXY_REF_TYPE,
    Component,
    ExternalReference,
    Patch,
    PatchDiff,
    Pedigree,
)
from hermeto.core.package_managers.general import get_vcs_qualifiers
from hermeto.core.package_managers.javascript.yarn.locators import (
    FileLocator,
    HttpsLocator,
    LinkLocator,
    Locator,
    NpmLocator,
    PatchLocator,
    PortalLocator,
    WorkspaceLocator,
    parse_locator,
)
from hermeto.core.package_managers.javascript.yarn.project import Project
from hermeto.core.package_managers.javascript.yarn.utils import TarballVcsUrlMap
from hermeto.core.rooted_path import RootedPath
from hermeto.core.scm import get_repo_id

log = logging.getLogger(__name__)

COMPAT_PATCHES_SUBPATH = "packages/plugin-compat/sources/patches"
COMPAT_PATCHES_REGEX = re.compile(r"builtin<compat/([^>]+)>")
YARN_REPO_URL = "https://github.com/yarnpkg/berry"


@dataclass(frozen=True)
class Package:
    """A package listed by the yarn info command.

    See the output for 'yarn info -AR --json --cache'.

    {
      "value": "{locator}"
      "children": {
        "Version": "{version}" or "0.0.0-use.local"
        "Cache": {
          "Checksum": "{cache_key}/{checksum}" or null
          "Path": "{cache_path}" or null
        }
      }
    }

    Note:
    - version will be None if yarn info reports 0.0.0-use.local (as it does for soft-link* deps).
    - checksum will be None for soft-link deps or deps that are missing the 'checksum' key in
      yarn.lock.
    - cache_path will be None for soft-link deps or, in some cases, deps that are missing the
      'checksum' key

    *soft-link = workspace, portal and link dependencies
    """

    raw_locator: str
    version: str | None
    checksum: str | None
    cache_path: str | None

    @classmethod
    def from_info_string(cls, info: str) -> Self:
        """Create a Package from the output of yarn info."""
        entry = _YarnInfoEntry.model_validate_json(info)
        locator = entry.value
        version: str | None = entry.children.version
        if version == "0.0.0-use.local":
            version = None

        cache = entry.children.cache
        if cache.checksum:
            checksum = cache.checksum.split("/", 1)[-1]
        else:
            checksum = None

        return cls(locator, version, checksum, cache.path)

    @cached_property
    def parsed_locator(self) -> Locator:
        """Parse the raw_locator, store the parsed value for later re-use and return it."""
        return parse_locator(self.raw_locator)


class _YarnInfoCache(pydantic.BaseModel):
    checksum: str | None = pydantic.Field(alias="Checksum")
    path: str | None = pydantic.Field(alias="Path")


class _YarnInfoChildren(pydantic.BaseModel):
    version: str = pydantic.Field(alias="Version")
    cache: _YarnInfoCache = pydantic.Field(alias="Cache")


class _YarnInfoEntry(pydantic.BaseModel):
    value: str
    children: _YarnInfoChildren


def resolve_packages(project: Project, workspaces: list[str] | None = None) -> list[Package]:
    """Fetch and parse package data from the 'yarn info' output.

    When *workspaces* is provided, runs ``yarn workspace $name info`` for each
    workspace and deduplicates the results. Otherwise, runs ``yarn info --all``
    to report the full dependency graph.

    This function also performs validation to ensure that the current yarn project can be
    processed.

    :param project: the project configured with the selected Yarn executable.
    :param workspaces: optional list of workspace names to scope the query to.
    :raises UnsupportedFeature: if an unsupported locator type is found in 'yarn info' output
    :raises PackageManagerError: if the 'yarn info' command fails.
    """
    if workspaces:
        packages = _resolve_workspace_packages(project, workspaces)
    else:
        packages = _resolve_all_packages(project)

    n_unsupported = 0
    for package in packages:
        try:
            _ = package.parsed_locator
        except UnsupportedFeature as e:
            log.error(e)
            n_unsupported += 1

    if n_unsupported > 0:
        raise UnsupportedFeature(
            f"Found {n_unsupported} unsupported dependencies, more details in the logs."
        )

    return packages


def _get_packages_from_yarn_info(args: list[str], project: Project) -> list[Package]:
    """Run a ``yarn info`` variant and return the parsed packages."""
    try:
        result = project.yarn(args, params={"cwd": project.source_dir})
    except PackageManagerError as e:
        if e.stderr and "isn't supported by any available resolver" in e.stderr:
            raise UnsupportedFeature(
                "Found an unsupported dependency, more details in the logs.",
                solution=dedent(
                    f"""
                    Please note that {APP_NAME} disables all Yarn plugins, which might be needed for
                    the correct processing of a dependency. This is done to avoid arbitrary code
                    execution, which would affect the accuracy of the SBOM.
                    """
                ),
            )
        raise

    # the result is not a valid json list, but a sequence of json objects separated by line breaks
    return [Package.from_info_string(info) for info in result.splitlines()]


def _resolve_all_packages(project: Project) -> list[Package]:
    # --all: report dependencies of all workspaces, not just the active workspace
    # --recursive: report transitive dependencies, not just direct ones
    # --cache: include info about the cache entry for each dependency
    return _get_packages_from_yarn_info(
        ["info", "--all", "--recursive", "--cache", "--json"], project
    )


def _resolve_workspace_packages(project: Project, workspaces: list[str]) -> list[Package]:
    seen: dict[str, Package] = {}

    for ws_name in workspaces:
        # Run info scoped to a single workspace (without --all), so yarn only reports
        # the transitive dependencies of that workspace rather than the full project.
        packages = _get_packages_from_yarn_info(
            ["workspace", ws_name, "info", "--recursive", "--cache", "--json"], project
        )
        # Deduplicate across workspaces: overlapping deps appear only once
        for pkg in packages:
            if pkg.raw_locator not in seen:
                seen[pkg.raw_locator] = pkg

    return list(seen.values())


def create_components(
    packages: list[Package],
    prod_packages: list[Package],
    project: Project,
    output_dir: RootedPath,
    tarball_vcs_url_map: TarballVcsUrlMap | None = None,
) -> list[Component]:
    """Create SBOM components for all the packages parsed from the 'yarn info' output.

    When ``tarball_vcs_url_map`` is provided, file dependencies whose locator path matches a
    key use the git vcs_url qualifier instead of the default file-path qualifier.
    """
    package_mapping: dict[Locator, Package] = {}
    patch_locators: list[PatchLocator] = []

    # The number of components with the cdx:npm:development property might be lower than the number
    # of dev locators because patches are not components themselves.
    dev_locators = {p.raw_locator for p in packages} - {pp.raw_locator for pp in prod_packages}

    # Patches are not components themselves, but they are necessary to
    # resolve pedigree for their non-patch parent package components
    for package in packages:
        if isinstance(package.parsed_locator, PatchLocator):
            patch_locators.append(package.parsed_locator)
        else:
            package_mapping[package.parsed_locator] = package

    component_resolver = _ComponentResolver(
        dev_locators, patch_locators, project, output_dir, tarball_vcs_url_map
    )
    return [component_resolver.get_component(package) for package in package_mapping.values()]


@dataclass(frozen=True)
class _ResolvedPackage:
    """A resolved package.

    Compared to the Package class:
    - has a name attribute even if the locator doesn't include a reliable name
      (the name is resolved from the package.json of the package)
    - has a reliable version (resolved from package.json when necessary)
    """

    locator: Locator
    name: str
    version: str | None
    checksum: str | None


class _CouldNotResolve(ValueError):
    """_ComponentResolver failed to resolve the name or version of a package."""


class _ComponentResolver:
    def __init__(
        self,
        dev_raw_locators: set[str],
        patch_locators: list[PatchLocator],
        project: Project,
        output_dir: RootedPath,
        tarball_vcs_url_map: TarballVcsUrlMap | None = None,
    ) -> None:
        """Initialize the component resolver."""
        self._project = project
        self._output_dir = output_dir
        self._dev_raw_locators = dev_raw_locators
        self._tarball_vcs_url_map = tarball_vcs_url_map or {}
        # Index resolved paths so FileLocators from workspace sub-packages (which may use
        # relative or unnormalized paths) still match the cloned tarball's vcs_url entry.
        self._resolved_tarball_vcs_url_map = {
            self._resolve_tarball_key(path_str): vcs_url
            for path_str, vcs_url in self._tarball_vcs_url_map.items()
        }
        self._pedigree_mapping = self._get_pedigree_mapping(patch_locators)
        self._proxy_url = get_config().yarn.proxy_url

    def _resolve_tarball_key(self, path_str: str) -> Path:
        path = Path(path_str)
        if path.is_absolute():
            return path.resolve()
        return (self._project.source_dir.path / path).resolve()

    def _lookup_tarball_vcs_url(self, locator: FileLocator, project: Project) -> str | None:
        raw_path = str(locator.relpath)
        if raw_path in self._tarball_vcs_url_map:
            return self._tarball_vcs_url_map[raw_path]

        if locator.relpath.is_absolute():
            candidate = locator.relpath.resolve()
        else:
            workspace_path = locator.locator.relpath
            candidate = (project.source_dir.path / workspace_path / locator.relpath).resolve()

        return self._resolved_tarball_vcs_url_map.get(candidate)

    def _get_pedigree_mapping(self, patch_locators: list[PatchLocator]) -> dict[Locator, Pedigree]:
        """Map locators for dependencies that get patched to their Pedigree."""
        pedigree_mapping: defaultdict[Locator, Pedigree] = defaultdict(lambda: Pedigree(patches=[]))

        if patch_locators:
            yarn_version = self._project.yarn.version

        for patch_locator in patch_locators:
            # Patches can patch other patches, so find the true parent Component
            patched_package = self._get_patched_package(patch_locator)
            pedigree = pedigree_mapping[patched_package]

            for patch in patch_locator.patches:
                patch_url = self._get_patch_url(patch_locator, patch, yarn_version)
                pedigree.patches.append(Patch(type="unofficial", diff=PatchDiff(url=patch_url)))

        return dict(pedigree_mapping)

    def _get_patch_url(
        self, patch_locator: PatchLocator, patch: Path | str, yarn_version: Version
    ) -> str:
        if isinstance(patch, Path):
            return self._get_path_patch_url(patch_locator, patch)

        return self._get_builtin_patch_url(patch, yarn_version)

    def _get_patched_package(self, patch_locator: PatchLocator) -> Locator:
        """Return the non-patch parent package for a given patch locator."""
        patched_locator = patch_locator.package
        while isinstance(patched_locator, PatchLocator):
            patched_locator = patched_locator.package

        return patched_locator

    def get_component(self, package: Package) -> Component:
        """Create an SBOM component for a yarn Package."""
        try:
            resolved_package = self._resolve_package(package)
        except _CouldNotResolve as e:
            raise PackageRejected(
                f"Failed to resolve the name and version for {package.raw_locator}: {e}",
                solution=(
                    "Please try running 'yarn install' to see if yarn makes any changes.\n"
                    f"If yarn succeeds and doesn't make any changes, please report this {APP_NAME} bug."
                ),
            ) from e

        purl = self._generate_purl_for_package(resolved_package, self._project)

        external_refs = None

        if isinstance(resolved_package.locator, NpmLocator) and self._proxy_url is not None:
            proxy_common = dict(type=PROXY_REF_TYPE, comment=PROXY_COMMENT)
            external_refs = [ExternalReference(url=str(self._proxy_url), **proxy_common)]

        property_set = PropertySet(npm_development=package.raw_locator in self._dev_raw_locators)
        return Component(
            name=resolved_package.name,
            version=resolved_package.version,
            purl=purl,
            properties=property_set.to_properties(),
            pedigree=self._pedigree_mapping.get(package.parsed_locator),
            external_references=external_refs,
        )

    def _generate_purl_for_package(self, package: _ResolvedPackage, project: Project) -> str:
        """Create a purl for a package based on its protocol.

        :param package: the resolved package to be used in the purl generation.
        :param project: the project object to resolve the configured registry url and file paths
            for file dependencies.
        """
        qualifiers = dict()
        subpath = None

        if isinstance(package.locator, NpmLocator):
            # package with NpmLocator doesn't need any qualifiers
            pass

        elif isinstance(package.locator, HttpsLocator):
            qualifiers["download_url"] = package.locator.url
            if package.checksum is not None:
                # yarn berry (hopefully still) uses sha512 for checksums
                # https://github.com/yarnpkg/berry/blob/017b94ae4eb20dea14ac673a053a1f2974b778ff/packages/yarnpkg-core/sources/hashUtils.ts#L84
                qualifiers["checksum"] = f"sha512:{package.checksum}"

        elif isinstance(package.locator, WorkspaceLocator):
            project_path = project.source_dir
            workspace_path = package.locator.relpath

            try:
                qualifiers.update(get_vcs_qualifiers(project_path.root))
            except NotAGitRepo:
                if get_config().mode != Mode.PERMISSIVE:
                    raise
            subpath = str(workspace_path)

        elif isinstance(package.locator, (FileLocator, LinkLocator, PortalLocator)):
            vcs_url = (
                self._lookup_tarball_vcs_url(package.locator, project)
                if isinstance(package.locator, FileLocator)
                else None
            )
            if vcs_url is not None:
                qualifiers["vcs_url"] = vcs_url
            else:
                project_path = project.source_dir
                workspace_path = package.locator.locator.relpath
                package_path = package.locator.relpath

                normalized = project_path.join_within_root(workspace_path, package_path)

                try:
                    qualifiers.update(get_vcs_qualifiers(project_path.root))
                except NotAGitRepo:
                    if get_config().mode != Mode.PERMISSIVE:
                        raise
                subpath = str(normalized.subpath_from_root)

        elif isinstance(package.locator, PatchLocator):
            raise _CouldNotResolve("Patches cannot be resolved into Components")
        else:
            assert_never(package.locator)

        return PackageURL(
            type="npm",
            name=package.name.lower(),
            version=package.version,
            qualifiers=qualifiers,
            subpath=subpath,
        ).to_string()

    def _resolve_package(self, package: Package) -> _ResolvedPackage:
        """Resolve the real name and version of the package."""

        def log_for_locator(msg: str, *args: Any, level: int = logging.DEBUG) -> None:
            log.log(level, f"%s: {msg}", package.raw_locator, *args)

        locator = package.parsed_locator
        checksum = package.checksum
        name = None
        version = None

        if isinstance(locator, NpmLocator):
            # npm dependencies have reliable names and versions in yarn info output
            name = self._scoped_name(locator)
            version = package.version
        elif isinstance(locator, WorkspaceLocator):
            packjson = self._project_subpath(locator.relpath, "package.json")
            log_for_locator("reading package version from %s", packjson.subpath_from_root)
            # workspace dependencies have reliable names but report '0.0.0-use.local' as the version
            name = self._scoped_name(locator)
            _, version = self._read_name_version_from_packjson(packjson)
        elif isinstance(locator, (FileLocator, HttpsLocator)):
            if not package.cache_path:
                raise _CouldNotResolve(
                    "expected a zip archive in the cache but 'yarn info' says there is none",
                )
            cache_path = self._cache_path_as_rooted(package.cache_path)
            if not cache_path.exists():
                raise _CouldNotResolve(
                    f"cache archive does not exist: {cache_path.subpath_from_root}"
                )
            log_for_locator("reading package name from %s", cache_path.subpath_from_root)
            # file and https dependencies have reliable versions but unreliable names
            name = self._read_name_from_cache(cache_path)
            version = package.version
        elif isinstance(locator, (PortalLocator, LinkLocator)):
            parent_locator = locator.locator
            packjson = self._project_subpath(
                parent_locator.relpath, locator.relpath, "package.json"
            )
            if isinstance(locator, LinkLocator) and not packjson.exists():
                # if a link dependency doesn't have a package.json, we have to rely on the locator
                name = self._scoped_name(locator)
                version = None
            else:
                # otherwise, take both the name and the version from package.json
                # (name is unreliable, version is '0.0.0-use.local')
                log_for_locator(
                    "reading package name and version from %s", packjson.subpath_from_root
                )
                name, version = self._read_name_version_from_packjson(packjson)
        elif isinstance(locator, PatchLocator):
            raise _CouldNotResolve("Patches cannot be resolved into Components")
        else:
            # This line can never be reached assuming type-checker checks are passing
            # https://typing.readthedocs.io/en/latest/source/unreachable.html#assert-never-and-exhaustiveness-checking
            assert_never(locator)

        return _ResolvedPackage(locator, name, version, checksum)

    def _read_name_from_cache(self, cache_path: RootedPath) -> str:
        with zipfile.ZipFile(cache_path) as zf:
            packjson_paths = (
                filename
                for filename in zf.namelist()
                # node_modules/@scope/name/package.json
                # node_modules/name/package.json
                if (path := Path(filename)).parts[0] == "node_modules"
                and len(path.parts) in (3, 4)
                and path.parts[-1] == "package.json"
            )
            packjson_path = next(packjson_paths, None)
            if packjson_path is None:
                raise _CouldNotResolve(f"{cache_path.subpath_from_root}: no package.json")

            packjson_content = zf.read(packjson_path)

        try:
            packjson = json.loads(packjson_content)
        except json.JSONDecodeError as e:
            raise _CouldNotResolve(
                f"{cache_path.subpath_from_root}::{packjson_path}: invalid JSON ({e})"
            ) from e

        if not (name := packjson.get("name")):
            raise _CouldNotResolve(
                f"{cache_path.subpath_from_root}::{packjson_path}: no 'name' attribute"
            )

        return name

    def _scoped_name(self, locator: NpmLocator | WorkspaceLocator | LinkLocator) -> str:
        if locator.scope:
            return f"@{locator.scope}/{locator.name}"
        return locator.name

    def _read_name_version_from_packjson(self, packjson_path: RootedPath) -> tuple[str, str | None]:
        try:
            packjson = json.loads(packjson_path.read_text())
        except FileNotFoundError as e:
            raise _CouldNotResolve(f"missing {packjson_path.subpath_from_root}") from e
        except json.JSONDecodeError as e:
            raise _CouldNotResolve(f"{packjson_path.subpath_from_root}: invalid JSON ({e})") from e

        if not (name := packjson.get("name")):
            raise _CouldNotResolve(f"{packjson_path.subpath_from_root}: no 'name' attribute")

        return name, packjson.get("version")

    def _project_subpath(self, *parts: str | Path) -> RootedPath:
        return self._project.source_dir.join_within_root(*parts)

    def _cache_path_as_rooted(self, cache_path: str) -> RootedPath:
        if Path(cache_path).is_relative_to(self._project.source_dir):
            return self._project_subpath(cache_path)
        else:
            return self._output_dir.join_within_root(cache_path)

    def _get_path_patch_url(self, patch_locator: PatchLocator, patch_path: Path) -> str:
        """Return a PURL-style VCS URL qualifier with subpath for a Patch."""
        patch_str = str(patch_path)
        pp_root = self._project.source_dir.root
        pp_join = self._project.source_dir.join_within_root
        project_relative_prefix = "~/"

        # Note that RootedPath can raise PathOutsideRoot
        if patch_path.is_absolute():
            normalized = pp_join(patch_path)
        elif patch_str.startswith(project_relative_prefix):
            project_relative_path = Path(patch_str.removeprefix(project_relative_prefix))
            normalized = pp_join(project_relative_path)
        else:
            locator = patch_locator.locator
            if locator is None:
                msg = "patch has no 'locator' property"
                raise UnsupportedFeature(f"{patch_locator}: {msg}")
            workspace_path = locator.relpath
            normalized = pp_join(workspace_path, patch_path)

        subpath_from_root = str(normalized.subpath_from_root)
        try:
            repo_url = get_repo_id(pp_root).as_vcs_url_qualifier()
        except NotAGitRepo:
            raise PackageRejected(
                "Patches *require* git repository context (regardless of mode)",
                solution="Process from a git repository or avoid using patches in permissive mode",
            )
        return f"{repo_url}#{subpath_from_root}"

    def _get_builtin_patch_url(self, patch: str, yarn_version: Version) -> str:
        """Return a PURL-style VCS URL qualifier with subpath for a builtin Patch."""
        match = re.match(COMPAT_PATCHES_REGEX, patch)
        if not match:
            raise UnsupportedFeature(f"{patch} is not a builtin patch from plugin-compat")

        patch_filename = f"{match.group(1)}.patch.ts"
        patch_subpath = Path(COMPAT_PATCHES_SUBPATH, patch_filename)
        yarn_git_tag = quote(f"@yarnpkg/cli/{yarn_version}")

        return f"git+{YARN_REPO_URL}@{yarn_git_tag}#{patch_subpath}"

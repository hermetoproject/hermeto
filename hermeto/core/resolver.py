# SPDX-License-Identifier: GPL-3.0-only
import logging
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from hermeto import APP_NAME
from hermeto.core.models.input import BackendOptions, PackageManagerType, Request
from hermeto.core.models.output import BuildConfig, RequestOutput
from hermeto.core.package_managers import (
    bundler,
    cargo,
    generic,
    gomod,
    maven,
    rpm,
)
from hermeto.core.package_managers.javascript import metayarn, npm, pnpm
from hermeto.core.package_managers.python import pip, uv
from hermeto.core.rooted_path import RootedPath
from hermeto.core.utils import copy_directory

Handler = Callable[[Request], RequestOutput]

_package_managers: dict[PackageManagerType, Handler] = {
    "bundler": bundler.fetch_bundler_source,
    "cargo": cargo.fetch_cargo_source,
    "gomod": gomod.fetch_gomod_source,
    "x-maven": maven.fetch_maven_source,
    "npm": npm.fetch_npm_source,
    "pip": pip.fetch_pip_source,
    "pnpm": pnpm.fetch_pnpm_source,
    "uv": uv.fetch_uv_source,
    "yarn": metayarn.fetch_yarn_source,
    "generic": generic.fetch_generic_source,
    "rpm": rpm.fetch_rpm_source,
}


def get_supported_backends() -> list[PackageManagerType | str]:
    """List all supported backends sorted alphabetically by name."""
    return sorted(x for x in _package_managers if not x.startswith("x-"))


def get_experimental_backends() -> list[PackageManagerType | str]:
    """List all experimental backends sorted alphabetically by name."""
    return sorted(x for x in _package_managers if x.startswith("x-"))


def validate_workspace_selection(request: Request) -> None:
    """Check workspace shorthand for the selected backends."""
    if request.yarn_packages:
        metayarn.validate_workspace_selection(request)


def resolve_packages(request: Request, *, summary: bool = False) -> RequestOutput:
    """
    Resolve all packages specified in a request.

    This function performs the operations in a working copy of the source directory in case
    a package manager that can make unwanted modifications will be used.
    """
    original_source_dir = request.source_dir

    with TemporaryDirectory(f".{APP_NAME}-source-copy", dir=original_source_dir.path) as temp_dir:
        source_backup = copy_directory(original_source_dir.path, Path(temp_dir).resolve())

        request.source_dir = RootedPath(source_backup)
        output = _resolve_packages(request, summary=summary)
        request.source_dir = original_source_dir

        # Update all project file paths that end up directly in the source repository
        for project_file in output.build_config.project_files:
            try:
                subpath = project_file.abspath.relative_to(source_backup)
                project_file.abspath = original_source_dir.path / subpath
            except ValueError:
                # '<project_file.abspath> is not in the subpath of <source_backup>', i.e the file
                # is referenced directly from the output directory and doesn't need replacing
                continue

        return output


def _resolve_packages(request: Request, *, summary: bool = False) -> RequestOutput:
    """Run all requested package managers, return their combined output."""
    progress = logging.getLogger("hermeto.progress")
    output = RequestOutput.empty()
    for backend in sorted({pkg.type for pkg in request.packages}):
        if summary:
            progress.info("Fetching %s dependencies", backend)
        try:
            result = _package_managers[backend](request)
        except Exception:
            if summary:
                progress.error("Failed to fetch %s dependencies", backend)
            raise
        if summary:
            progress.info("Fetched %s dependencies", backend)
        output += result
    return output


def inject_files_pre(
    output_dir: Path, overrides: BackendOptions, build_config: BuildConfig
) -> None:
    """Apply backend overrides in memory before writing any project files."""
    options = build_config.options or {}
    rpm.apply_overrides(output_dir, overrides, options)
    build_config.options = options


def inject_files_post(from_output_dir: Path, for_output_dir: Path, **kwargs: Any) -> None:
    """Do extra steps for package manager."""
    rpm.inject_files_post(from_output_dir, for_output_dir, **kwargs)

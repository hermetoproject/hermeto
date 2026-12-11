# SPDX-License-Identifier: GPL-3.0-only
import json

import pytest

from hermeto.core.errors import InvalidLockfileFormat, LockfileNotFound, UnsupportedFeature
from hermeto.core.package_managers.nuget.lockfile import NuGetLockfile
from hermeto.core.package_managers.nuget.models import NuGetPackage
from hermeto.core.rooted_path import RootedPath


def _write_lockfile(project_dir: RootedPath, content: object) -> None:
    project_dir.join_within_root("packages.lock.json").path.write_text(json.dumps(content))


def test_from_dir_missing_lockfile(rooted_tmp_path: RootedPath) -> None:
    with pytest.raises(LockfileNotFound):
        NuGetLockfile.from_dir(rooted_tmp_path)


def test_from_dir_malformed_json(rooted_tmp_path: RootedPath) -> None:
    rooted_tmp_path.join_within_root("packages.lock.json").path.write_text("{not json")

    with pytest.raises(InvalidLockfileFormat):
        NuGetLockfile.from_dir(rooted_tmp_path)


def test_from_dir_not_a_json_object(rooted_tmp_path: RootedPath) -> None:
    _write_lockfile(rooted_tmp_path, [])

    with pytest.raises(InvalidLockfileFormat):
        NuGetLockfile.from_dir(rooted_tmp_path)


def test_from_dir_missing_version(rooted_tmp_path: RootedPath) -> None:
    _write_lockfile(rooted_tmp_path, {"dependencies": {}})

    with pytest.raises(InvalidLockfileFormat):
        NuGetLockfile.from_dir(rooted_tmp_path)


def test_from_dir_unsupported_version(rooted_tmp_path: RootedPath) -> None:
    _write_lockfile(
        rooted_tmp_path,
        {"version": 3, "net8.0": {"framework": "net8.0", "dependencies": {}}},
    )

    with pytest.raises(UnsupportedFeature):
        NuGetLockfile.from_dir(rooted_tmp_path)


def test_resolve_packages_across_target_frameworks(rooted_tmp_path: RootedPath) -> None:
    same_version = {"type": "Direct", "resolved": "1.0.0", "contentHash": "same-hash"}
    _write_lockfile(
        rooted_tmp_path,
        {
            "version": 1,
            "dependencies": {
                "net8.0": {
                    "Same.Version": same_version,
                    "Different.Version": {
                        "type": "Transitive",
                        "resolved": "1.0.0",
                        "contentHash": "v1-hash",
                    },
                },
                "net10.0": {
                    "Same.Version": same_version,
                    "Different.Version": {
                        "type": "Transitive",
                        "resolved": "2.0.0",
                        "contentHash": "v2-hash",
                    },
                },
            },
        },
    )

    packages = NuGetLockfile.from_dir(rooted_tmp_path).resolve_packages()

    assert packages == {
        NuGetPackage("Same.Version", "1.0.0", "same-hash"),
        NuGetPackage("Different.Version", "1.0.0", "v1-hash"),
        NuGetPackage("Different.Version", "2.0.0", "v2-hash"),
    }


def test_resolve_packages_skips_projects(rooted_tmp_path: RootedPath) -> None:
    _write_lockfile(
        rooted_tmp_path,
        {
            "version": 1,
            "dependencies": {
                "net8.0": {
                    "Package": {"type": "Direct", "resolved": "1.0.0", "contentHash": "hash"},
                    "OtherProject": {"type": "Project"},
                },
            },
        },
    )

    packages = NuGetLockfile.from_dir(rooted_tmp_path).resolve_packages()

    assert packages == {NuGetPackage("Package", "1.0.0", "hash")}


@pytest.mark.parametrize(
    "dependency",
    [
        pytest.param({"resolved": "1.0.0", "contentHash": "hash"}, id="missing"),
        pytest.param({"type": "Unknown", "resolved": "1.0.0", "contentHash": "hash"}, id="unknown"),
    ],
)
def test_from_dir_invalid_dependency_type(rooted_tmp_path: RootedPath, dependency: object) -> None:
    _write_lockfile(
        rooted_tmp_path, {"version": 1, "dependencies": {"net8.0": {"Package": dependency}}}
    )

    with pytest.raises(InvalidLockfileFormat):
        NuGetLockfile.from_dir(rooted_tmp_path)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param({"version": 1}, id="missing"),
        pytest.param({"version": 1, "dependencies": []}, id="not_an_object"),
    ],
)
def test_from_dir_invalid_dependencies(rooted_tmp_path: RootedPath, content: object) -> None:
    _write_lockfile(rooted_tmp_path, content)

    with pytest.raises(InvalidLockfileFormat):
        NuGetLockfile.from_dir(rooted_tmp_path)


@pytest.mark.parametrize("missing_field", ["resolved", "contentHash"])
def test_from_dir_missing_package_field(rooted_tmp_path: RootedPath, missing_field: str) -> None:
    package = {"type": "Direct", "resolved": "1.0.0", "contentHash": "hash"}
    del package[missing_field]
    _write_lockfile(
        rooted_tmp_path, {"version": 1, "dependencies": {"net8.0": {"Package": package}}}
    )

    with pytest.raises(InvalidLockfileFormat):
        NuGetLockfile.from_dir(rooted_tmp_path)


@pytest.mark.parametrize(
    "package_id",
    [
        pytest.param("../Package", id="path_traversal"),
        pytest.param("Package?query", id="url_character"),
        pytest.param("Package..Name", id="consecutive_dots"),
        pytest.param("P" * 101, id="too_long"),
    ],
)
def test_from_dir_invalid_package_id(rooted_tmp_path: RootedPath, package_id: str) -> None:
    package = {"type": "Direct", "resolved": "1.0.0", "contentHash": "hash"}
    _write_lockfile(
        rooted_tmp_path, {"version": 1, "dependencies": {"net8.0": {package_id: package}}}
    )

    with pytest.raises(InvalidLockfileFormat):
        NuGetLockfile.from_dir(rooted_tmp_path)

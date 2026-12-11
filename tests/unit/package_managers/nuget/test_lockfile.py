# SPDX-License-Identifier: GPL-3.0-only
import pytest

from hermeto.core.errors import InvalidLockfileFormat, LockfileNotFound, UnsupportedFeature
from hermeto.core.package_managers.nuget.lockfile import Lockfile, LockfileData
from hermeto.core.package_managers.nuget.models import NuGetPackage
from hermeto.core.rooted_path import RootedPath


def test_from_file_missing_lockfile(rooted_tmp_path: RootedPath) -> None:
    with pytest.raises(LockfileNotFound):
        Lockfile.from_file(rooted_tmp_path)


def test_from_file_malformed_json(rooted_tmp_path: RootedPath) -> None:
    rooted_tmp_path.join_within_root("packages.lock.json").path.write_text("{not json")

    with pytest.raises(InvalidLockfileFormat):
        Lockfile.from_file(rooted_tmp_path)


def test_init_not_a_json_object(rooted_tmp_path: RootedPath) -> None:
    with pytest.raises(InvalidLockfileFormat):
        Lockfile(rooted_tmp_path, [])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"dependencies": {}}, id="missing"),
        pytest.param({"version": 3, "dependencies": {}}, id="version_3"),
    ],
)
def test_init_unsupported_version(rooted_tmp_path: RootedPath, data: LockfileData) -> None:
    with pytest.raises(UnsupportedFeature):
        Lockfile(rooted_tmp_path, data)


def test_resolve_packages_across_target_frameworks(rooted_tmp_path: RootedPath) -> None:
    same_version = {"type": "Direct", "resolved": "1.0.0", "contentHash": "same-hash"}
    lockfile = Lockfile(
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

    packages = lockfile.resolve_packages()

    assert packages == {
        NuGetPackage("Same.Version", "1.0.0", "same-hash"),
        NuGetPackage("Different.Version", "1.0.0", "v1-hash"),
        NuGetPackage("Different.Version", "2.0.0", "v2-hash"),
    }


def test_resolve_packages_skips_projects(rooted_tmp_path: RootedPath) -> None:
    lockfile = Lockfile(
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

    packages = lockfile.resolve_packages()

    assert packages == {NuGetPackage("Package", "1.0.0", "hash")}


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"version": 1}, id="missing"),
        pytest.param({"version": 1, "dependencies": []}, id="not_an_object"),
    ],
)
def test_resolve_packages_invalid_dependencies(
    rooted_tmp_path: RootedPath, data: LockfileData
) -> None:
    lockfile = Lockfile(rooted_tmp_path, data)

    with pytest.raises(InvalidLockfileFormat):
        lockfile.resolve_packages()


@pytest.mark.parametrize("missing_field", ["resolved", "contentHash"])
def test_resolve_packages_missing_package_field(
    rooted_tmp_path: RootedPath, missing_field: str
) -> None:
    package = {"type": "Direct", "resolved": "1.0.0", "contentHash": "hash"}
    del package[missing_field]

    lockfile = Lockfile(
        rooted_tmp_path, {"version": 1, "dependencies": {"net8.0": {"Package": package}}}
    )

    with pytest.raises(InvalidLockfileFormat):
        lockfile.resolve_packages()

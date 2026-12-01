# SPDX-License-Identifier: GPL-3.0-only
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from hermeto.core.errors import UnexpectedFormat
from hermeto.core.package_managers.javascript.yarn_classic.lockfile import Package, parse_lockfile


class TestPackageFromDict:
    def test_registry_package(self) -> None:
        package = Package.from_dict(
            "foo@^1.0.0",
            {
                "version": "1.0.0",
                "resolved": "https://registry.yarnpkg.com/foo/-/foo-1.0.0.tgz#abc",
                "integrity": "sha512-foo",
                "dependencies": {"bar": "^2.0.0"},
            },
        )
        assert package == Package(
            name="foo",
            version="1.0.0",
            url="https://registry.yarnpkg.com/foo/-/foo-1.0.0.tgz#abc",
            checksum="sha512-foo",
            dependencies={"bar": "^2.0.0"},
        )

    def test_scoped_name(self) -> None:
        assert Package.from_dict("@babel/core@^7.0.0", {"version": "7.1.0"}).name == "@babel/core"

    def test_compound_key_takes_first_name_and_resolved_version(self) -> None:
        package = Package.from_dict("foo@^1.0.0, foo@^1.1.0", {"version": "1.2.0"})
        assert (package.name, package.version, package.path) == ("foo", "1.2.0", None)

    def test_npm_alias_resolves_to_real_name(self) -> None:
        package = Package.from_dict("rightpad@npm:leftpad@^1.0.0", {"version": "1.0.0"})
        assert package.name == "leftpad"

    @pytest.mark.parametrize(
        "key, expected_path",
        [
            pytest.param("foo@file:dir/foo.tgz", "dir/foo.tgz", id="file"),
            pytest.param("foo@link:dir/foo", "dir/foo", id="link"),
            pytest.param("foo@./dir/foo.tgz", "dir/foo.tgz", id="relative_dot"),
            pytest.param("foo@../dir/foo.tgz", "../dir/foo.tgz", id="relative_parent"),
            pytest.param("foo@/abs/foo.tgz", "/abs/foo.tgz", id="absolute"),
            pytest.param("foo@^1.0.0", None, id="semver"),
        ],
    )
    def test_path_from_specifier(self, key: str, expected_path: str | None) -> None:
        assert Package.from_dict(key, {"version": "1.0.0"}).path == expected_path

    def test_missing_version_raises(self) -> None:
        with pytest.raises(UnexpectedFormat, match="no version"):
            Package.from_dict("foo@^1.0.0", {})

    def test_malformed_key_raises(self) -> None:
        with pytest.raises(UnexpectedFormat, match="malformed"):
            Package.from_dict("@", {"version": "1.0.0"})


@mock.patch("hermeto.core.package_managers.javascript.yarn_classic.lockfile.run_cmd")
def test_parse_lockfile_returns_data(mock_run_cmd: mock.Mock, tmp_path: Path) -> None:
    mock_run_cmd.return_value = '{"data": {"foo@^1.0.0": {"version": "1.0.0"}}}'
    assert parse_lockfile(tmp_path) == {"foo@^1.0.0": {"version": "1.0.0"}}


@mock.patch("hermeto.core.package_managers.javascript.yarn_classic.lockfile.run_cmd")
def test_parse_lockfile_maps_failure_to_value_error(
    mock_run_cmd: mock.Mock, tmp_path: Path
) -> None:
    mock_run_cmd.side_effect = subprocess.CalledProcessError(1, "node", stderr="SyntaxError")
    with pytest.raises(ValueError, match="SyntaxError"):
        parse_lockfile(tmp_path)


def test_parse_lockfile_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        parse_lockfile(tmp_path / "does-not-exist")

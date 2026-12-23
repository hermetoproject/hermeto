# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from packageurl import PackageURL

from hermeto.core.constants import Mode
from hermeto.core.errors import NotAGitRepo, PathOutsideRoot
from hermeto.core.models.input import Request
from hermeto.core.package_managers.cargo.resolver import (
    CargoPackage,
    _generate_sbom_components,
    _resolve_main_package,
)
from hermeto.core.rooted_path import RootedPath


def write_cargo_toml(rooted_path: RootedPath, content: str) -> None:
    (rooted_path.path / "Cargo.toml").write_text(content)


def write_cargo_lock(rooted_path: RootedPath, content: str) -> None:
    (rooted_path.path / "Cargo.lock").write_text(content)


@pytest.mark.parametrize(
    "cargo_toml, expected_name, expected_version",
    [
        pytest.param(
            """
            [package]
            name = "my-project"
            version = "1.2.3"
            """,
            "my-project",
            "1.2.3",
            id="standard_package",
        ),
        pytest.param(
            """
            [workspace]
            members = ["a", "b", "c"]

            [workspace.package]
            version = "1.2.3"
            """,
            None,
            "1.2.3",
            id="virtual_workspace_with_version",
        ),
        pytest.param(
            """
            [workspace]
            members = ["a", "b", "c"]
            """,
            None,
            None,
            id="virtual_workspace_without_version",
        ),
        pytest.param(
            """
            [package]
            name = "my-project"
            version.workspace = true

            [workspace.package]
            version = "1.2.3"
            """,
            "my-project",
            "1.2.3",
            id="package_inherits_workspace_version",
        ),
        pytest.param(
            """
            [package]
            name = "my-project"
            version = { workspace = true }

            [workspace.package]
            version = "1.2.3"
            """,
            "my-project",
            "1.2.3",
            id="package_inherits_workspace_version_inline_table",
        ),
        pytest.param(
            """
            [package]
            name = "my-project"
            version.workspace = true
            """,
            "my-project",
            None,
            id="package_inherits_version_from_a_workspace_elsewhere",
        ),
    ],
)
def test_resolve_main_package(
    rooted_tmp_path: RootedPath,
    cargo_toml: str,
    expected_name: str | None,
    expected_version: str | None,
) -> None:
    write_cargo_toml(rooted_tmp_path, cargo_toml)
    name, version = _resolve_main_package(rooted_tmp_path)
    assert name == (expected_name or rooted_tmp_path.path.name)
    assert version == expected_version


@pytest.mark.parametrize(
    "pkg, expected_purl",
    [
        pytest.param(
            {
                "name": "foo",
                "version": "0.1.0",
            },
            "pkg:cargo/foo@0.1.0",
            id="simple_package",
        ),
        pytest.param(
            {
                "name": "foo",
                "version": "0.1.0",
                "source": "registry+https://github.com/rust-lang/crates.io-index",
                "checksum": "abc123",
            },
            "pkg:cargo/foo@0.1.0?checksum=abc123",
            id="package_with_registry_source_and_checksum",
        ),
        pytest.param(
            {
                "name": "foo",
                "version": "0.1.0",
                "source": "git+https://github.com/rust-random/rand?rev=abc123#abc123",
            },
            "pkg:cargo/foo@0.1.0?vcs_url=git%2Bhttps://github.com/rust-random/rand%40abc123",
            id="package_with_git_source",
        ),
        pytest.param(
            {
                "name": "foo",
                "version": "0.1.0",
                "source": "registry+https://my-registry.example.com/index",
            },
            "pkg:cargo/foo@0.1.0?repository_url=https://my-registry.example.com/index",
            id="package_with_alternate_registry",
        ),
        pytest.param(
            {
                "name": "foo",
                "version": "0.1.0",
                "source": "registry+https://my-crates.io-mirror.example.com/index",
                "checksum": "abc123",
            },
            "pkg:cargo/foo@0.1.0?checksum=abc123",
            id="package_with_crates_io_in_subdomain_no_repository_url",
        ),
    ],
)
def test_cargo_package_purl_generation(pkg: dict[str, Any], expected_purl: str) -> None:
    package = CargoPackage(**pkg)
    assert package.purl.to_string() == expected_purl


_MINIMAL_CARGO_TOML = """[package]
name = "my-crate"
version = "0.1.0"
"""

_MINIMAL_CARGO_LOCK = """version = 3

[[package]]
name = "my-crate"
version = "0.1.0"
"""


def _make_request(source_dir: Path, output_dir: Path) -> Request:
    """Build a minimal cargo Request for the given directories."""
    output_dir.mkdir(parents=True, exist_ok=True)
    return Request(
        source_dir=source_dir,
        output_dir=output_dir,
        packages=[{"type": "cargo", "path": "."}],
    )


@mock.patch("hermeto.core.package_managers.cargo.resolver.get_config")
@mock.patch("hermeto.core.package_managers.cargo.resolver.get_repo_id")
def test_generate_sbom_components_permissive_no_git_vcs_url_is_none(
    mock_get_repo_id: mock.Mock,
    mock_get_config: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """PERMISSIVE mode + NotAGitRepo: no exception raised and vcs_url absent from PURL."""
    mock_get_config.return_value.mode = Mode.PERMISSIVE
    mock_get_repo_id.side_effect = NotAGitRepo("not a git repo")

    write_cargo_toml(rooted_tmp_path, _MINIMAL_CARGO_TOML)
    write_cargo_lock(rooted_tmp_path, _MINIMAL_CARGO_LOCK)

    output_dir = rooted_tmp_path.path / "output"
    request = _make_request(rooted_tmp_path.path, output_dir)

    # Must not raise; vcs_url should be absent from the component PURL
    components = _generate_sbom_components(rooted_tmp_path, request)

    assert len(components) == 1
    assert "vcs_url" not in components[0].purl


@mock.patch("hermeto.core.package_managers.cargo.resolver.get_config")
@mock.patch("hermeto.core.package_managers.cargo.resolver.get_repo_id")
def test_generate_sbom_components_permissive_with_git_vcs_url_populated(
    mock_get_repo_id: mock.Mock,
    mock_get_config: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """PERMISSIVE mode + git repo present: vcs_url is populated in the component PURL."""
    mock_get_config.return_value.mode = Mode.PERMISSIVE
    fake_vcs_url = "git+https://github.com/example/my-crate@abc1234"
    mock_get_repo_id.return_value.as_vcs_url_qualifier.return_value = fake_vcs_url

    write_cargo_toml(rooted_tmp_path, _MINIMAL_CARGO_TOML)
    write_cargo_lock(rooted_tmp_path, _MINIMAL_CARGO_LOCK)

    output_dir = rooted_tmp_path.path / "output"
    request = _make_request(rooted_tmp_path.path, output_dir)

    components = _generate_sbom_components(rooted_tmp_path, request)

    assert len(components) == 1
    # The PURL serializer percent-encodes the vcs_url value; just verify the qualifier key is present.
    assert "vcs_url=" in components[0].purl


@mock.patch("hermeto.core.package_managers.cargo.resolver.get_config")
@mock.patch("hermeto.core.package_managers.cargo.resolver.get_repo_id")
def test_generate_sbom_components_strict_source_inside_output_no_git_no_raise(
    mock_get_repo_id: mock.Mock,
    mock_get_config: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """STRICT mode + source_dir inside output_dir + NotAGitRepo: short-circuit suppresses error."""
    mock_get_config.return_value.mode = Mode.STRICT
    mock_get_repo_id.side_effect = NotAGitRepo("not a git repo")

    # Place cargo files inside a subdirectory of the output dir to trigger the short-circuit.
    output_dir = rooted_tmp_path.path / "output"
    package_dir_path = output_dir / "src"
    package_dir_path.mkdir(parents=True)
    package_dir = RootedPath(package_dir_path)

    write_cargo_toml(package_dir, _MINIMAL_CARGO_TOML)
    write_cargo_lock(package_dir, _MINIMAL_CARGO_LOCK)

    # source_dir IS inside output_dir -- the pip->cargo sdist scenario
    request = Request(
        source_dir=package_dir_path,
        output_dir=output_dir,
        packages=[{"type": "cargo", "path": "."}],
    )

    # Must not raise even though mode is STRICT
    components = _generate_sbom_components(package_dir, request)

    assert len(components) == 1
    assert "vcs_url" not in components[0].purl


@mock.patch("hermeto.core.package_managers.cargo.resolver.get_config")
@mock.patch("hermeto.core.package_managers.cargo.resolver.get_repo_id")
def test_generate_sbom_components_strict_mode_raises_without_git_repo(
    mock_get_repo_id: mock.Mock,
    mock_get_config: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """STRICT mode + NotAGitRepo + source NOT inside output_dir: exception propagates."""
    mock_get_config.return_value.mode = Mode.STRICT
    mock_get_repo_id.side_effect = NotAGitRepo("not a git repo")

    write_cargo_toml(rooted_tmp_path, _MINIMAL_CARGO_TOML)
    write_cargo_lock(rooted_tmp_path, _MINIMAL_CARGO_LOCK)

    # output_dir is separate from source_dir to avoid the short-circuit path
    output_dir = rooted_tmp_path.path.parent / "output"
    request = _make_request(rooted_tmp_path.path, output_dir)

    with pytest.raises(NotAGitRepo):
        _generate_sbom_components(rooted_tmp_path, request)


def _app_with_local_dependency(dependency_path: str) -> dict[str, Any]:
    """Cargo files for a package `app` that depends on a local package `utils`."""
    return {
        "Cargo.toml": {
            "package": {"name": "app", "version": "0.1.0"},
            "dependencies": {"utils": {"path": dependency_path}},
        },
        "Cargo.lock": {
            "package": [
                {"name": "app", "version": "0.1.0"},
                {"name": "utils", "version": "0.2.0"},
            ],
        },
    }


@mock.patch("hermeto.core.package_managers.cargo.resolver.get_repo_id")
@mock.patch("hermeto.core.package_managers.cargo.resolver._parse_toml_project_file")
def test_generate_sbom_components_local_package_subpath_is_relative_to_the_repository(
    mock_parse_toml: mock.Mock,
    mock_get_repo_id: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """The subpath goes with a vcs_url, so it must start at the root of the repository."""
    cargo_files = _app_with_local_dependency("../utils")
    mock_parse_toml.side_effect = lambda path: cargo_files[path.name]
    mock_get_repo_id.return_value.as_vcs_url_qualifier.return_value = (
        "git+https://github.com/example/repo@abc1234"
    )
    request = _make_request(rooted_tmp_path.path, rooted_tmp_path.path / "output")

    components = _generate_sbom_components(rooted_tmp_path.join_within_root("rust/app"), request)

    purls = {c.name: PackageURL.from_string(c.purl) for c in components}
    assert purls["utils"].subpath == "rust/utils"


@mock.patch("hermeto.core.package_managers.cargo.resolver.get_repo_id")
@mock.patch("hermeto.core.package_managers.cargo.resolver._parse_toml_project_file")
def test_generate_sbom_components_local_package_outside_the_repository_raises(
    mock_parse_toml: mock.Mock,
    mock_get_repo_id: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """With a vcs_url, a local dependency outside the repository has no valid subpath."""
    cargo_files = _app_with_local_dependency("../outside")
    mock_parse_toml.side_effect = lambda path: cargo_files[path.name]
    mock_get_repo_id.return_value.as_vcs_url_qualifier.return_value = (
        "git+https://github.com/example/repo@abc1234"
    )
    request = _make_request(rooted_tmp_path.path, rooted_tmp_path.path / "output")

    with pytest.raises(PathOutsideRoot):
        _generate_sbom_components(rooted_tmp_path, request)

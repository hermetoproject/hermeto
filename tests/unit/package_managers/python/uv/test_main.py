# SPDX-License-Identifier: GPL-3.0-only
import textwrap
from pathlib import Path
from unittest import mock

import pytest

from hermeto.core.checksum import ChecksumInfo
from hermeto.core.constants import Mode
from hermeto.core.errors import (
    MissingChecksum,
    NotAGitRepo,
    PackageRejected,
)
from hermeto.core.models.input import PythonBinaryFilters
from hermeto.core.models.output import ProjectFile
from hermeto.core.models.property_semantics import PropertySet
from hermeto.core.package_managers.python.uv.main import (
    _download_dependencies,
    _download_git_package,
    _generate_dependency_component,
    _generate_dependency_components,
    _generate_environment_variables,
    _generate_purl_main_package,
    _get_project_vcs_qualifiers,
    _get_pyproject_metadata,
    _rewrite_lockfile,
    _select_package_artifacts,
    _SelectedUvPackage,
    adjust_source_urls_to_proxy,
    halt_if_collected_wheels_diverged_from_expectations,
    reject_package_if_requested_wheels_were_missing_on_proxy,
)
from hermeto.core.package_managers.python.uv.models import (
    ArtifactSdist,
    ArtifactWheel,
    PackageSource,
    PackageSourceGit,
    PackageSourceLocal,
    PackageSourceRegistry,
    PackageSourceUrl,
    UvLock,
    UvPackage,
    load_lockfile_document,
)
from hermeto.core.rooted_path import RootedPath
from tests.common_utils import GIT_REF

SDIST = ArtifactSdist(url="https://example.org/example-1.0.0.tar.gz", hash="sha256:1234")
URL_SOURCE = "https://example.org/downloads/example-1.0.0.tar.gz"
GIT_TARBALL = "flask-gitcommit-7ef2946f5e6e1e573bb9796d47b09a3c0a94f973.tar.gz"
WHEEL_URL = "https://example.org/example-1.0.0-py3-none-any.whl"


def make_package(
    source: PackageSource,
    sdist: ArtifactSdist | None = None,
    wheels: list[ArtifactWheel] | None = None,
) -> UvPackage:
    return UvPackage(
        name="example", version="1.0.0", source=source, sdist=sdist, wheels=wheels or []
    )


def write_pyproject_toml(rooted_path: RootedPath, content: str) -> None:
    (rooted_path.path / "pyproject.toml").write_text(textwrap.dedent(content))


@mock.patch("hermeto.core.package_managers.python.uv.main.clone_as_tarball")
def test_download_git_package(mock_clone: mock.Mock, rooted_tmp_path: RootedPath) -> None:
    source = PackageSourceGit(kind="git", location="https://github.com/org/repo?rev=main#0123abcd")
    _download_git_package(make_package(source), source, rooted_tmp_path)
    mock_clone.assert_called_once_with(
        "https://github.com/org/repo",
        "0123abcd",
        to_path=rooted_tmp_path.join_within_root("example-gitcommit-0123abcd.tar.gz").path,
        subpath=None,
    )


@mock.patch("hermeto.core.package_managers.python.uv.main.clone_as_tarball")
def test_download_git_package_skips_existing_tarball(
    mock_clone: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    """the tarball already exists, so it should be skipped"""
    (rooted_tmp_path.path / "example-gitcommit-0123abcd.tar.gz").touch()
    source = PackageSourceGit(kind="git", location="https://github.com/org/repo?rev=main#0123abcd")
    _download_git_package(make_package(source), source, rooted_tmp_path)
    mock_clone.assert_not_called()


@mock.patch("hermeto.core.package_managers.python.uv.main.clone_as_tarball")
def test_download_git_package_passes_subdirectory_to_clone(
    mock_clone: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    subdirectory = "libs/example"
    source = PackageSourceGit(
        kind="git", location=f"https://github.com/org/repo?subdirectory={subdirectory}#0123abcd"
    )

    _download_git_package(make_package(source), source, rooted_tmp_path)

    assert mock_clone.call_args.kwargs["subpath"] == subdirectory


@mock.patch("hermeto.core.package_managers.python.uv.main.clone_as_tarball")
@mock.patch("hermeto.core.package_managers.python.uv.main.must_match_any_checksum")
@mock.patch("hermeto.core.package_managers.python.uv.main.async_download_files")
def test_download_dependencies(
    mock_download: mock.Mock,
    mock_checksum: mock.Mock,
    mock_clone: mock.Mock,
    rooted_tmp_path: RootedPath,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hashed_registry_package = UvPackage(
        name="registry-pkg",
        version="1.0.0",
        source=PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
        sdist=ArtifactSdist(
            url="https://example.org/registry-pkg-1.0.0.tar.gz", hash="sha256:1234"
        ),
    )
    unhashed_registry_package = UvPackage(
        name="unhashed-pkg",
        version="2.0.0",
        source=PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
        sdist=ArtifactSdist(url="https://example.org/unhashed-pkg-2.0.0.tar.gz"),
    )
    git_package = UvPackage(
        name="git-pkg",
        version="3.0.0",
        source=PackageSourceGit(kind="git", location="https://github.com/org/repo#0123abcd"),
    )
    local_package = UvPackage(
        name="local-pkg",
        version="4.0.0",
        source=PackageSourceLocal(kind="editable", location="."),
    )

    _download_dependencies(
        rooted_tmp_path,
        _select_package_artifacts(
            [hashed_registry_package, unhashed_registry_package, git_package, local_package]
        ),
        "legit:auth",
    )

    deps_dir = rooted_tmp_path.path / "deps" / "uv"
    mock_download.assert_awaited_once_with(
        {
            "https://example.org/registry-pkg-1.0.0.tar.gz": deps_dir / "registry-pkg-1.0.0.tar.gz",
            "https://example.org/unhashed-pkg-2.0.0.tar.gz": deps_dir / "unhashed-pkg-2.0.0.tar.gz",
        },
        mock.ANY,
        headers={
            "https://example.org/registry-pkg-1.0.0.tar.gz": {"Authorization": "legit:auth"},
            "https://example.org/unhashed-pkg-2.0.0.tar.gz": {"Authorization": "legit:auth"},
        },
    )
    mock_checksum.assert_called_once_with(
        deps_dir / "registry-pkg-1.0.0.tar.gz", [ChecksumInfo("sha256", "1234")]
    )
    mock_clone.assert_called_once()
    assert "Missing checksum for unhashed-pkg==2.0.0" in caplog.text


@mock.patch("hermeto.core.package_managers.python.uv.main.must_match_any_checksum")
@mock.patch("hermeto.core.package_managers.python.uv.main.async_download_files")
def test_download_dependencies_skips_existing_files(
    mock_download: mock.Mock,
    mock_checksum: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    deps_dir = rooted_tmp_path.path / "deps" / "uv"
    deps_dir.mkdir(parents=True)
    (deps_dir / "registry-pkg-1.0.0.tar.gz").touch()

    package = UvPackage(
        name="registry-pkg",
        version="1.0.0",
        source=PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
        sdist=ArtifactSdist(
            url="https://example.org/registry-pkg-1.0.0.tar.gz", hash="sha256:1234"
        ),
    )
    _download_dependencies(rooted_tmp_path, _select_package_artifacts([package]))

    mock_download.assert_not_called()
    mock_checksum.assert_called_once_with(
        deps_dir / "registry-pkg-1.0.0.tar.gz", [ChecksumInfo("sha256", "1234")]
    )


def test_select_package_artifacts_keeps_only_filter_selected_artifacts() -> None:
    """Selected packages retain the original package and its filtered artifacts."""
    sdist = ArtifactSdist(url="https://example.org/example-1.0.0.tar.gz", hash="sha256:1234")
    linux_wheel = ArtifactWheel(
        url=("https://example.org/example-1.0.0-cp312-cp312-manylinux_2_17_x86_64.whl"),
        hash="sha256:5678",
    )
    macos_wheel = ArtifactWheel(
        url="https://example.org/example-1.0.0-cp312-cp312-macosx_11_0_arm64.whl",
        hash="sha256:abcd",
    )
    package = make_package(
        PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
        sdist=sdist,
        wheels=[linux_wheel, macos_wheel],
    )

    selected = _select_package_artifacts(
        [package], PythonBinaryFilters(os="linux", arch="x86_64", py_version=312)
    )

    assert selected == [_SelectedUvPackage(package=package, artifacts=[linux_wheel, sdist])]


def test_select_package_artifacts_mixes_filtered_and_unfiltered_packages() -> None:
    """Only named packages use the only-binary policy."""
    source = PackageSourceRegistry(kind="registry", location="https://pypi.org/simple")
    cffi_sdist = ArtifactSdist(url="https://example.org/cffi-1.0.0.tar.gz", hash="sha256:1234")
    cffi_wheel = ArtifactWheel(
        url="https://example.org/cffi-1.0.0-cp312-cp312-manylinux_2_17_x86_64.whl",
        hash="sha256:5678",
    )
    anyio_sdist = ArtifactSdist(url="https://example.org/anyio-1.0.0.tar.gz", hash="sha256:abcd")
    anyio_wheel = ArtifactWheel(
        url="https://example.org/anyio-1.0.0-cp312-cp312-manylinux_2_17_x86_64.whl",
        hash="sha256:ef01",
    )
    cffi = UvPackage(
        name="cffi", version="1.0.0", source=source, sdist=cffi_sdist, wheels=[cffi_wheel]
    )
    anyio = UvPackage(
        name="anyio", version="1.0.0", source=source, sdist=anyio_sdist, wheels=[anyio_wheel]
    )

    selected = _select_package_artifacts(
        [cffi, anyio], PythonBinaryFilters(packages="cffi", py_version=312)
    )

    assert selected == [
        _SelectedUvPackage(package=cffi, artifacts=[cffi_wheel]),
        _SelectedUvPackage(package=anyio, artifacts=[anyio_sdist]),
    ]


def test_download_dependencies_artifact_without_url_should_not_happen(
    rooted_tmp_path: RootedPath,
) -> None:
    """Selected artifacts always record a URL, so only a faked one reaches the guard."""
    source = PackageSourceRegistry(kind="registry", location="https://pypi.org/simple")
    selected_package = _SelectedUvPackage(
        package=make_package(source, sdist=SDIST),
        artifacts=[ArtifactSdist(hash="sha256:1234")],
    )

    with pytest.raises(RuntimeError):
        _download_dependencies(rooted_tmp_path, [selected_package])


@pytest.mark.parametrize(
    "pyproject, expected_metadata, expected_log",
    [
        pytest.param(
            """
            [project]
            name = "example"
            version = "1.0.0"
            """,
            ("example", "1.0.0"),
            None,
            id="name_and_version_both_declared",
        ),
        pytest.param(
            """
            [project]
            name = "example"
            """,
            ("example", None),
            "Could not resolve version",
            id="undeclared_version_is_reported_as_none",
        ),
    ],
)
def test_get_pyproject_metadata(
    pyproject: str,
    expected_metadata: tuple[str, str | None],
    expected_log: str | None,
    rooted_tmp_path: RootedPath,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_pyproject_toml(rooted_tmp_path, pyproject)

    assert _get_pyproject_metadata(rooted_tmp_path) == expected_metadata
    if expected_log is None:
        assert "Could not resolve version" not in caplog.text
    else:
        assert expected_log in caplog.text


def test_get_pyproject_metadata_missing_name(rooted_tmp_path: RootedPath) -> None:
    write_pyproject_toml(rooted_tmp_path, "[project]\n")
    with pytest.raises(PackageRejected):
        _get_pyproject_metadata(rooted_tmp_path)


@mock.patch("hermeto.core.scm.GitRepo")
def test_get_project_vcs_qualifiers(mock_git_repo: mock.Mock, rooted_tmp_path: RootedPath) -> None:
    mocked_repo = mock.Mock()
    mocked_repo.remote.return_value.url = "ssh://git@github.com/my-org/my-repo"
    mocked_repo.head.commit.hexsha = GIT_REF
    mock_git_repo.return_value = mocked_repo

    qualifiers = _get_project_vcs_qualifiers(rooted_tmp_path)

    assert qualifiers == {"vcs_url": f"git+ssh://git@github.com/my-org/my-repo@{GIT_REF}"}


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
def test_get_project_vcs_qualifiers_permissive_mode_without_git_repo(
    mock_get_config: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    """rooted_tmp_path is not a git repo, so get_vcs_qualifiers genuinely raises NotAGitRepo."""
    mock_get_config.return_value.mode = Mode.PERMISSIVE

    assert _get_project_vcs_qualifiers(rooted_tmp_path) is None


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
def test_get_project_vcs_qualifiers_strict_mode_raises_without_git_repo(
    mock_get_config: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    mock_get_config.return_value.mode = Mode.STRICT

    with pytest.raises(NotAGitRepo):
        _get_project_vcs_qualifiers(rooted_tmp_path)


@pytest.mark.parametrize(
    "subpath, vcs_qualifiers, expected_purl",
    [
        pytest.param(".", None, "pkg:pypi/foo@1.0.0", id="no_qualifiers_no_subpath"),
        pytest.param(
            "path/to/package",
            None,
            "pkg:pypi/foo@1.0.0#path/to/package",
            id="no_qualifiers_with_subpath",
        ),
        pytest.param(
            ".",
            {"vcs_url": f"git+ssh://git@github.com/my-org/my-repo@{GIT_REF}"},
            f"pkg:pypi/foo@1.0.0?vcs_url=git%2Bssh://git%40github.com/my-org/my-repo%40{GIT_REF}",
            id="qualifiers_no_subpath",
        ),
        pytest.param(
            "path/to/package",
            {"vcs_url": f"git+ssh://git@github.com/my-org/my-repo@{GIT_REF}"},
            f"pkg:pypi/foo@1.0.0?vcs_url=git%2Bssh://git%40github.com/my-org/my-repo%40{GIT_REF}"
            "#path/to/package",
            id="qualifiers_with_subpath",
        ),
    ],
)
def test_generate_purl_main_package(
    subpath: str,
    vcs_qualifiers: dict[str, str] | None,
    expected_purl: str,
    rooted_tmp_path: RootedPath,
) -> None:
    purl = _generate_purl_main_package(
        "foo", "1.0.0", rooted_tmp_path.join_within_root(subpath), vcs_qualifiers
    )

    assert purl == expected_purl


@pytest.mark.parametrize(
    "package, expected_purl",
    [
        pytest.param(
            make_package(
                PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
                sdist=SDIST,
            ),
            "pkg:pypi/example@1.0.0",
            id="registry_source_uses_the_registry_purl",
        ),
        pytest.param(
            make_package(
                PackageSourceGit(
                    kind="git", location=f"https://github.com/org/repo?rev=main#{GIT_REF}"
                )
            ),
            f"pkg:pypi/example@1.0.0?vcs_url=git%2Bhttps://github.com/org/repo%40{GIT_REF}",
            id="git_source_uses_the_vcs_url_purl",
        ),
        pytest.param(
            make_package(PackageSourceLocal(kind="directory", location="libs/vendored-lib")),
            "pkg:pypi/example@1.0.0#libs/vendored-lib",
            id="local_source_uses_the_subpath_purl",
        ),
    ],
)
def test_generate_dependency_component_purl(
    package: UvPackage, expected_purl: str, rooted_tmp_path: RootedPath
) -> None:
    """Every source kind has to reach its own PackageSource.purl implementation."""
    package._proxy_url = "https://legit.proxy.url"
    component = _generate_dependency_component(
        package, package.artifacts_to_download(), rooted_tmp_path, None, "uv.lock"
    )

    assert component.purl == expected_purl


@pytest.mark.parametrize(
    "package, expected",
    [
        pytest.param(
            make_package(
                PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
                sdist=SDIST,
            ),
            frozenset(),
            id="registry_sdist_whose_index_published_a_hash",
        ),
        pytest.param(
            make_package(
                PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
                sdist=ArtifactSdist(url="https://example.org/example-1.0.0.tar.gz"),
            ),
            frozenset({"uv.lock"}),
            id="registry_sdist_whose_index_published_no_hash",
        ),
        pytest.param(
            make_package(PackageSourceUrl(kind="url", location=URL_SOURCE), sdist=SDIST),
            frozenset(),
            id="url_source_always_carries_a_hash",
        ),
        pytest.param(
            make_package(
                PackageSourceGit(
                    kind="git", location=f"https://github.com/org/repo?rev=main#{GIT_REF}"
                )
            ),
            frozenset({"uv.lock"}),
            id="git_source_records_no_hash_like_pips_vcs_deps",
        ),
    ],
)
def test_generate_dependency_component_missing_hash_property(
    package: UvPackage, expected: frozenset[str], rooted_tmp_path: RootedPath
) -> None:
    component = _generate_dependency_component(
        package, package.artifacts_to_download(), rooted_tmp_path, None, "uv.lock"
    )

    props = PropertySet.from_properties(component.properties)
    assert props.missing_hash_in_file == expected


@pytest.mark.parametrize("kind", ["path", "directory", "editable", "virtual"])
def test_generate_dependency_component_local_has_no_missing_hash(
    kind: str, rooted_tmp_path: RootedPath
) -> None:
    """Nothing is fetched for an in-tree source, so there is no checksum to miss."""
    package = make_package(PackageSourceLocal(kind=kind, location="libs/vendored-lib"))

    component = _generate_dependency_component(
        package, package.artifacts_to_download(), rooted_tmp_path, None, "uv.lock"
    )

    props = PropertySet.from_properties(component.properties)
    assert props.missing_hash_in_file == frozenset()


@pytest.mark.parametrize(
    "package, expected",
    [
        pytest.param(
            make_package(
                PackageSourceUrl(kind="url", location=WHEEL_URL),
                wheels=[ArtifactWheel(url=WHEEL_URL, hash="sha256:5678")],
            ),
            True,
            id="url_wheel",
        ),
        pytest.param(
            make_package(
                PackageSourceUrl(kind="url", location="https://example.org/example-1.0.0.tar.gz"),
                sdist=ArtifactSdist(hash="sha256:1234"),
            ),
            False,
            id="url_sdist",
        ),
        pytest.param(
            make_package(
                PackageSourceLocal(kind="path", location="dist/example-1.0.0-py3-none-any.whl"),
                wheels=[
                    ArtifactWheel(filename="example-1.0.0-py3-none-any.whl", hash="sha256:5678")
                ],
            ),
            True,
            id="path_wheel",
        ),
        pytest.param(
            make_package(
                PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
                sdist=SDIST,
            ),
            False,
            id="registry_sdist",
        ),
        pytest.param(
            make_package(
                PackageSourceGit(
                    kind="git", location=f"https://github.com/org/repo?rev=main#{GIT_REF}"
                )
            ),
            False,
            id="git",
        ),
    ],
)
def test_generate_dependency_component_binary_property(
    package: UvPackage, expected: bool, rooted_tmp_path: RootedPath
) -> None:
    """A dependency pinned to a wheel is marked binary, like pip marks its own."""
    component = _generate_dependency_component(
        package, package.artifacts_to_download(), rooted_tmp_path, None, "uv.lock"
    )

    assert PropertySet.from_properties(component.properties).uv_package_binary is expected


def test_generate_dependency_components_excludes_root_entry(
    rooted_tmp_path: RootedPath,
) -> None:
    root_entry = UvPackage(
        name="root-app", version="0.1.0", source=PackageSourceLocal(kind="editable", location=".")
    )
    dep = make_package(
        PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"), sdist=SDIST
    )
    components = _generate_dependency_components(
        _select_package_artifacts([root_entry, dep]), rooted_tmp_path, None
    )

    assert len(components) == 1
    assert components[0].purl == "pkg:pypi/example@1.0.0"


@pytest.mark.parametrize(
    ("has_binary_filter", "expects_no_binary"),
    [
        pytest.param(False, True, id="source_only"),
        pytest.param(True, False, id="binary_filter"),
    ],
)
def test_generate_environment_variables(has_binary_filter: bool, expects_no_binary: bool) -> None:
    environment_variables = _generate_environment_variables(has_binary_filter)
    names = {environment_variable.name for environment_variable in environment_variables}

    assert ("UV_NO_BINARY" in names) is expects_no_binary


REWRITE_LOCKFILE = """\
version = 1
revision = 2
requires-python = ">=3.12"

# retained-comment
[[package]]
name = "myproject"
version = "0.1.0"
source = { virtual = "." }
dependencies = [{ name = "anyio" }]

[[package]]
name = "anyio"
version = "4.13.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://files.pythonhosted.org/packages/aa/anyio-4.13.0.tar.gz", hash = "sha256:aaaa", size = 231622, upload-time = "2026-03-24T12:59:09.671Z" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/bb/anyio-4.13.0-py3-none-any.whl", hash = "sha256:bbbb", size = 114353 },
]

[[package]]
name = "flask"
version = "3.2.0.dev0"
source = { git = "https://github.com/pallets/flask?rev=main#7ef2946f5e6e1e573bb9796d47b09a3c0a94f973" }

[[package]]
name = "httpx"
version = "0.28.1"
source = { url = "https://example.com/dist/httpx-0.28.1.tar.gz" }
sdist = { hash = "sha256:cccc" }
"""


def rewrite_lockfile(
    rooted_tmp_path: RootedPath,
    lockfile: str = REWRITE_LOCKFILE,
    binary_filter: PythonBinaryFilters | None = None,
) -> ProjectFile | None:
    rooted_tmp_path.join_within_root("uv.lock").path.write_text(lockfile)
    doc = load_lockfile_document(rooted_tmp_path)
    lock = UvLock.from_toml(doc, rooted_tmp_path.join_within_root("uv.lock").path)
    selected_packages = _select_package_artifacts(lock.packages, binary_filter)
    return _rewrite_lockfile(doc, rooted_tmp_path, selected_packages)


@pytest.mark.parametrize(
    "expected",
    [
        pytest.param(
            'url = "file://${output_dir}/deps/uv/anyio-4.13.0.tar.gz"',
            id="registry_sdist_url_points_at_the_deps_dir",
        ),
        pytest.param('hash = "sha256:aaaa"', id="registry_hash_survives_the_rewrite"),
        pytest.param("size = 231622", id="registry_size_survives_the_rewrite"),
        pytest.param(
            'upload-time = "2026-03-24T12:59:09.671Z"',
            id="registry_upload_time_survives_the_rewrite",
        ),
        pytest.param(
            f'path = "${{output_dir}}/deps/uv/{GIT_TARBALL}"',
            id="git_source_replaced_by_the_cloned_tarball",
        ),
        pytest.param(
            'source = { path = "${output_dir}/deps/uv/httpx-0.28.1.tar.gz" }',
            id="url_source_replaced_keeping_uvs_brace_padding",
        ),
        pytest.param(
            'sdist = { hash = "sha256:cccc" }', id="hash_only_distribution_entry_is_untouched"
        ),
        pytest.param("# retained-comment", id="unmodelled_comment_survives"),
        pytest.param("revision = 2", id="unmodelled_revision_survives"),
        pytest.param('requires-python = ">=3.12"', id="unmodelled_requires_python_survives"),
        pytest.param('dependencies = [{ name = "anyio" }]', id="unmodelled_dep_edges_survive"),
        pytest.param('source = { virtual = "." }', id="local_source_is_left_alone"),
    ],
)
def test_rewrite_lockfile_template_contains(expected: str, rooted_tmp_path: RootedPath) -> None:
    """Each param is one line the rewrite must produce or leave alone.

    The redirects prove the edits landed; the rest prove they stayed surgical,
    since the raw tomlkit document carries what the lossy UvLock model drops.
    """
    project_file = rewrite_lockfile(rooted_tmp_path)
    assert project_file is not None
    assert expected in project_file.template


@pytest.mark.parametrize(
    "forbidden",
    [
        pytest.param("github.com/pallets/flask", id="git_remote_no_longer_reachable"),
        pytest.param("https://example.com", id="url_source_host_no_longer_reachable"),
        pytest.param("anyio-4.13.0-py3-none-any.whl", id="source_only_prunes_wheels"),
    ],
)
def test_rewrite_lockfile_template_drops(forbidden: str, rooted_tmp_path: RootedPath) -> None:
    """Every remote reference has to be gone, or the offline install would still hit the network."""
    project_file = rewrite_lockfile(rooted_tmp_path)
    assert project_file is not None
    assert forbidden not in project_file.template


def test_rewrite_lockfile_removes_unselected_registry_wheels(rooted_tmp_path: RootedPath) -> None:
    """An explicitly excluded package must not leave an unfetched wheel in uv.lock."""
    project_file = rewrite_lockfile(
        rooted_tmp_path,
        binary_filter=PythonBinaryFilters(packages="!anyio"),
    )
    assert project_file is not None
    assert "anyio-4.13.0-py3-none-any.whl" not in project_file.template


def test_rewrite_lockfile_keeps_selected_registry_wheels(rooted_tmp_path: RootedPath) -> None:
    """Compatible preferred wheels remain available for the offline uv install."""
    project_file = rewrite_lockfile(rooted_tmp_path, binary_filter=PythonBinaryFilters())
    assert project_file is not None
    wheel_url = 'url = "file://${output_dir}/deps/uv/anyio-4.13.0-py3-none-any.whl"'
    assert wheel_url in project_file.template


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
def test_rewrite_lockfile_allows_proxy_replaced_wheel_url(
    mock_get_config: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    """The parsed proxy URL differs from the original raw lockfile URL."""
    rooted_tmp_path.join_within_root("uv.lock").path.write_text(REWRITE_LOCKFILE)
    doc = load_lockfile_document(rooted_tmp_path)
    lock = UvLock.from_toml(doc, rooted_tmp_path.join_within_root("uv.lock").path)
    anyio = next(package for package in lock.packages if package.name == "anyio")
    anyio.wheels[0].url = "https://proxy.example.org/anyio-4.13.0-py3-none-any.whl"
    mock_get_config.return_value.uv.proxy_url = "https://proxy.example.org"

    project_file = _rewrite_lockfile(
        doc, rooted_tmp_path, _select_package_artifacts(lock.packages, PythonBinaryFilters())
    )

    assert project_file is not None
    wheel_url = 'url = "file://${output_dir}/deps/uv/anyio-4.13.0-py3-none-any.whl"'
    assert wheel_url in project_file.template


def test_rewrite_lockfile_removes_sdist_for_only_binary_package(
    rooted_tmp_path: RootedPath,
) -> None:
    """Only-binary packages must not retain an unfetched sdist in uv.lock."""
    project_file = rewrite_lockfile(
        rooted_tmp_path,
        binary_filter=PythonBinaryFilters(packages="anyio"),
    )
    assert project_file is not None
    assert "anyio-4.13.0.tar.gz" not in project_file.template


def test_rewrite_lockfile_abspath(rooted_tmp_path: RootedPath) -> None:
    project_file = rewrite_lockfile(rooted_tmp_path)
    assert project_file is not None
    assert project_file.abspath == rooted_tmp_path.path / "uv.lock"


def test_rewrite_lockfile_all_local_returns_none(rooted_tmp_path: RootedPath) -> None:
    all_local = textwrap.dedent(
        """\
        version = 1

        [[package]]
        name = "myproject"
        version = "0.1.0"
        source = { editable = "." }
        """
    )
    assert rewrite_lockfile(rooted_tmp_path, all_local) is None


def test_rewrite_lockfile_url_source_without_distribution_is_rejected(
    rooted_tmp_path: RootedPath,
) -> None:
    """Artifact selection rejects this before lockfile rewriting."""
    no_distribution = textwrap.dedent(
        """\
        version = 1

        [[package]]
        name = "httpx"
        version = "0.28.1"
        source = { url = "https://example.com/httpx-0.28.1.tar.gz" }
        """
    )
    with pytest.raises(MissingChecksum):
        rewrite_lockfile(rooted_tmp_path, no_distribution)


def test_rewrite_lockfile_resolves_output_dir(rooted_tmp_path: RootedPath) -> None:
    project_file = rewrite_lockfile(rooted_tmp_path)
    assert project_file is not None
    resolved = project_file.resolve_content(Path("/hermeto-output"))
    assert "file:///hermeto-output/deps/uv/anyio-4.13.0.tar.gz" in resolved
    assert 'path = "/hermeto-output/deps/uv/httpx-0.28.1.tar.gz"' in resolved


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
@mock.patch("hermeto.core.package_managers.python.uv.main.get_packages_available_on_proxy")
def test_sources_get_correctly_adjusted_when_proxy_is_configured(
    mock_get_packages_from_proxy: mock.Mock,
    mock_get_config: mock.Mock,
) -> None:
    expected_proxy = "https://fakeproxy.com"
    available_package = mock.Mock()
    available_package.url = expected_proxy
    available_package.digests = {"sha256": "1234"}
    mock_get_packages_from_proxy.return_value = [available_package]
    mock_get_config.return_value.uv.proxy_url = expected_proxy
    package = UvPackage(
        name="registry-pkg",
        version="1.0.0",
        source=PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
        sdist=ArtifactSdist(
            url="https://example.org/registry-pkg-1.0.0.tar.gz", hash="sha256:1234"
        ),
    )

    adjust_source_urls_to_proxy([package])

    assert package.sdist is not None, "Sdist was unexpectedly removed from package"
    assert package.sdist.url == expected_proxy, "Sdist URL was not updated correctly"
    assert len(package.wheels) == 0, "A stray wheel self-attached to package during URL adjustment"


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
@mock.patch("hermeto.core.package_managers.python.uv.main.get_packages_available_on_proxy")
def test_package_wheels_get_removed_when_not_found_on_proxy(
    mock_get_packages_from_proxy: mock.Mock,
    mock_get_config: mock.Mock,
) -> None:
    present_sha = "5678"
    absent_sha = "1234"
    expected_proxy = "https://fakeproxy.com"
    available_package = mock.Mock()
    available_package.url = expected_proxy
    available_package.digests = {"sha256": present_sha}
    mock_get_packages_from_proxy.return_value = [available_package]
    mock_get_config.return_value.uv.proxy_url = expected_proxy
    package = UvPackage(
        name="registry-pkg",
        version="1.0.0",
        source=PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
        sdist=ArtifactSdist(
            url="https://example.org/registry-pkg-1.0.0.tar.gz", hash=f"sha256:{present_sha}"
        ),
        wheels=[
            ArtifactWheel(filename="example-1.0.0-py3-none-any.whl", hash=f"sha256:{absent_sha}"),
        ],
    )

    adjust_source_urls_to_proxy([package])

    assert package.sdist is not None, "Sdist was unexpectedly removed from package"
    assert package.sdist.url == expected_proxy, "Sdist URL was not updated correctly"
    assert len(package.wheels) == 0, "A wheel was not removed during proxy URL adjustment"


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
@mock.patch("hermeto.core.package_managers.python.uv.main.get_packages_available_on_proxy")
def test_package_sdist_get_removed_when_not_found_on_proxy(
    mock_get_packages_from_proxy: mock.Mock,
    mock_get_config: mock.Mock,
) -> None:
    present_sha = "5678"
    absent_sha = "1234"
    expected_proxy = "https://fakeproxy.com"
    available_package = mock.Mock()
    available_package.url = expected_proxy
    available_package.digests = {"sha256": present_sha}
    mock_get_packages_from_proxy.return_value = [available_package]
    mock_get_config.return_value.uv.proxy_url = expected_proxy
    package = UvPackage(
        name="registry-pkg",
        version="1.0.0",
        source=PackageSourceRegistry(kind="registry", location="https://pypi.org/simple"),
        sdist=ArtifactSdist(
            url="https://example.org/registry-pkg-1.0.0.tar.gz", hash=f"sha256:{absent_sha}"
        ),
        wheels=[
            ArtifactWheel(filename="example-1.0.0-py3-none-any.whl", hash=f"sha256:{present_sha}"),
        ],
    )

    adjust_source_urls_to_proxy([package])

    assert package.sdist is None, "Sdist was not removed from package"
    assert len(package.wheels) == 1, "Unexpected number of wheels after proxy URL adjustment"


def test_halt_on_divergence_halts_on_url_divergence_when_proxy_not_defined() -> None:
    package = make_package(
        PackageSourceUrl(kind="url", location=WHEEL_URL),
        wheels=[ArtifactWheel(url=WHEEL_URL, hash="sha256:5678")],
    )
    raw_package = {"wheels": [{"url": "https://random.url", "hash": "sha256:5678"}]}
    with pytest.raises(RuntimeError):
        halt_if_collected_wheels_diverged_from_expectations(raw_package, package)


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
def test_halt_on_divergence_does_not_halt_on_url_divergence_when_proxy_defined(
    mock_get_config: mock.Mock,
) -> None:
    expected_proxy = "https://expected.proxy.org"
    mock_get_config.return_value.uv.proxy_url = expected_proxy
    package = make_package(
        PackageSourceUrl(kind="url", location=WHEEL_URL),
        wheels=[ArtifactWheel(url=WHEEL_URL, hash="sha256:5678")],
    )
    raw_package = {"wheels": [{"url": "https://random.url", "hash": "sha256:5678"}]}

    halt_if_collected_wheels_diverged_from_expectations(raw_package, package)

    assert True, "This assertion cannot be reached if halt_... misbehaves"


@mock.patch("hermeto.core.package_managers.python.uv.main.get_config")
def test_package_with_artifacts_missing_on_proxy_rejected(
    mock_get_config: mock.Mock,
) -> None:
    expected_proxy = "https://expected.proxy.org"
    mock_get_config.return_value.uv.proxy_url = expected_proxy
    package = make_package(
        PackageSourceUrl(kind="url", location=WHEEL_URL),
        wheels=[],
    )
    raw_package = {"wheels": [{"url": "https://random.url", "hash": "sha256:5678"}]}
    with pytest.raises(PackageRejected):
        reject_package_if_requested_wheels_were_missing_on_proxy(raw_package, package)

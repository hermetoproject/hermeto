# SPDX-License-Identifier: GPL-3.0-only
import json
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from itertools import zip_longest
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import semver
from more_itertools import first_true

from hermeto.core.constants import Mode
from hermeto.core.errors import (
    FetchError,
    PackageManagerError,
    PackageRejected,
    UnexpectedFormat,
    UnsupportedFeature,
)
from hermeto.core.models.input import Request
from hermeto.core.models.output import (
    Component,
    EnvironmentVariable,
)
from hermeto.core.package_managers.javascript.yarn import fetch_yarn_source
from hermeto.core.package_managers.javascript.yarn.main import (
    GitDep,
    _build_clone_url,
    _build_vcs_url,
    _clone_and_resolve_git_deps,
    _configure_yarn_version,
    _git_deps_from_lockfile,
    _hide_dev_dependencies,
    _resolve_yarn_project,
    _set_yarnrc_configuration,
    _strip_workspace_scripts,
    _yarn_workspace_dirs,
)
from hermeto.core.package_managers.javascript.yarn.project import (
    PackageJson,
    Project,
    YarnRc,
    _verify_yarnrc_paths,
)
from hermeto.core.package_managers.javascript.yarn_toolchain import Yarn
from hermeto.core.rooted_path import RootedPath


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_hide_dev_dependencies_uses_selected_yarn(
    mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    yarn_bin = Path("/cache/yarn/4.6.0/yarn.js")
    (rooted_tmp_path.path / "package.json").write_text("{}")
    (rooted_tmp_path.path / "yarn.lock").write_text("")
    project = Project(
        rooted_tmp_path,
        YarnRc(rooted_tmp_path.join_within_root(".yarnrc.yml"), {}),
        PackageJson.from_dir(rooted_tmp_path.path),
    )
    project.yarn = Yarn(yarn_bin, install_dir=yarn_bin.parent)

    with _hide_dev_dependencies(project):
        mock_run_cmd.assert_called_once_with(
            cmd=["node", str(yarn_bin), "install", "--mode", "update-lockfile"],
            params={"cwd": rooted_tmp_path, "env": mock.ANY},
        )


@pytest.fixture(scope="module")
def yarn_env_variables() -> list[EnvironmentVariable]:
    return [
        EnvironmentVariable(name="YARN_ENABLE_GLOBAL_CACHE", value="false"),
        EnvironmentVariable(name="YARN_ENABLE_IMMUTABLE_CACHE", value="false"),
        EnvironmentVariable(name="YARN_ENABLE_MIRROR", value="true"),
        EnvironmentVariable(name="YARN_GLOBAL_FOLDER", value="${output_dir}/deps/yarn"),
    ]


class YarnVersions(Enum):
    YARN_V1 = semver.VersionInfo(1, 0, 0)
    YARN_V2 = semver.VersionInfo(2, 0, 0)

    YARN_V3_RC1 = semver.VersionInfo(3, 0, 0, prerelease="rc1")
    YARN_V3 = semver.VersionInfo(3, 0, 0)
    YARN_V36_RC1 = semver.VersionInfo(3, 6, 0, prerelease="rc1")

    YARN_V4_RC1 = semver.VersionInfo(4, 0, 0, prerelease="rc1")
    YARN_V4 = semver.VersionInfo(4, 0, 0)

    YARN_V5_RC1 = semver.VersionInfo(5, 0, 0, prerelease="rc1")
    YARN_V5 = semver.VersionInfo(5, 0, 0)

    @classmethod
    def supported(cls) -> list["YarnVersions"]:
        return [cls.YARN_V3, cls.YARN_V36_RC1, cls.YARN_V4, cls.YARN_V4_RC1]

    @classmethod
    def unsupported(cls) -> list["YarnVersions"]:
        return sorted(
            set(cls.__members__.values()).difference(set(cls.supported())),
            key=lambda v: v.value,
        )


@pytest.mark.parametrize(
    "yarn_path_version, package_manager_version",
    [
        pytest.param(YarnVersions.YARN_V3.value, None, id="valid-yarnpath-no-packagemanager"),
        pytest.param(YarnVersions.YARN_V36_RC1.value, None, id="minor-version-with-prerelease"),
        pytest.param(None, YarnVersions.YARN_V3.value, id="no-yarnpath-valid-packagemanager"),
        pytest.param(
            YarnVersions.YARN_V3.value,
            YarnVersions.YARN_V3.value,
            id="matching-yarnpath-and-packagemanager",
        ),
        pytest.param(
            semver.VersionInfo(3, 0, 0),
            semver.VersionInfo(
                3, 0, 0, build="sha224.953c8233f7a92884eee2de69a1b92d1f2ec1655e66d08071ba9a02fa"
            ),
            id="matching-yarnpath-and-packagemanager-with-build",
        ),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.Yarn._install")
def test_configure_yarn_version(
    mock_install_yarn: mock.Mock,
    mock_run_cmd: mock.Mock,
    rooted_tmp_path: RootedPath,
    yarn_path_version: semver.version.Version | None,
    package_manager_version: semver.version.Version | None,
) -> None:
    package_json_path = rooted_tmp_path.path / "package.json"
    package_data: dict[str, Any] = {"name": "test-project", "private": True}
    if package_manager_version is not None:
        package_data["packageManager"] = f"yarn@{package_manager_version}"
    original_contents = json.dumps(package_data) + "\n"
    package_json_path.write_text(original_contents)

    yarn_rc = YarnRc(rooted_tmp_path.join_within_root(".yarnrc.yml"), {})
    if yarn_path_version is not None:
        yarn_rc["yarnPath"] = f".yarn/releases/yarn-{yarn_path_version}.cjs"
    project = Project(
        rooted_tmp_path,
        yarn_rc,
        PackageJson.from_file(package_json_path),
    )
    expected_version = yarn_path_version or package_manager_version
    assert expected_version is not None
    mock_run_cmd.return_value = f"{expected_version.replace(build=None)}\n"
    mock_install_yarn.return_value = Yarn(Path("/fake/yarn.js"), install_dir=Path("/fake"))

    _configure_yarn_version(project)

    expected_package_data = package_data | {
        "packageManager": f"yarn@{package_manager_version or yarn_path_version}"
    }
    assert json.loads(package_json_path.read_text()) == expected_package_data
    assert project.package_json == expected_package_data
    if package_manager_version is not None:
        assert package_json_path.read_text() == original_contents
    assert project.yarn.version == expected_version.replace(build=None)
    assert project.yarn.binary == Path("/fake/yarn.js")


@mock.patch(
    "hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd", return_value="4.5.2\n"
)
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.Yarn._install")
def test_configure_yarn_version_does_not_store_unverified_release(
    mock_install: mock.Mock,
    mock_run_cmd: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    project = Project(
        rooted_tmp_path,
        YarnRc(rooted_tmp_path.join_within_root(".yarnrc.yml"), {}),
        PackageJson(rooted_tmp_path.path / "package.json", {"packageManager": "yarn@4.6.0"}),
    )
    mock_install.return_value = Yarn(
        rooted_tmp_path.path / "yarn.js", install_dir=rooted_tmp_path.path
    )

    with pytest.raises(PackageManagerError):
        _configure_yarn_version(project)

    with pytest.raises(RuntimeError):
        _ = project.yarn


@pytest.mark.parametrize("yarn_path", [None, ".yarn/releases/yarn-4.6.0.cjs"])
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.Yarn._install")
def test_configure_yarn_version_preserves_package_manager_checksum(
    mock_install: mock.Mock,
    mock_run_cmd: mock.Mock,
    rooted_tmp_path: RootedPath,
    yarn_path: str | None,
) -> None:
    spec = "yarn@4.6.0+sha224." + "a" * 56
    project = Project(
        rooted_tmp_path,
        YarnRc(rooted_tmp_path.join_within_root(".yarnrc.yml"), {"yarnPath": yarn_path}),
        PackageJson(rooted_tmp_path.path / "package.json", {"packageManager": spec}),
    )
    mock_install.return_value = Yarn(Path("/fake/yarn.js"), install_dir=Path("/fake"))
    mock_run_cmd.return_value = "4.6.0\n"

    _configure_yarn_version(project)

    mock_install.assert_called_once()
    # Semver equality ignores build metadata, so compare the full string.
    assert str(mock_install.call_args.args[0]) == spec.removeprefix("yarn@")
    assert project.package_json["packageManager"] == spec


@pytest.mark.parametrize(
    "version, workspaces",
    [
        ("3.6.1", None),
        ("3.6.1", []),
        ("4.0.0-0", ["app"]),
        ("4.0.0-alpha.1", ["app"]),
        ("4.0.0-rc.1", ["app"]),
        ("4.0.0-rc1", ["app"]),
        ("4.6.0", ["app"]),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.Yarn._install")
def test_configure_yarn_version_accepts_supported_workspace_requests(
    mock_install: mock.Mock,
    mock_run_cmd: mock.Mock,
    rooted_tmp_path: RootedPath,
    version: str,
    workspaces: list[str] | None,
) -> None:
    spec = f"yarn@{version}+sha224." + "a" * 56
    project = Project(
        rooted_tmp_path,
        YarnRc(rooted_tmp_path.join_within_root(".yarnrc.yml"), {}),
        PackageJson(rooted_tmp_path.path / "package.json", {"packageManager": spec}),
    )
    yarn_bin = rooted_tmp_path.path / "yarn.js"
    mock_install.return_value = Yarn(yarn_bin, install_dir=yarn_bin.parent)
    mock_run_cmd.return_value = version + "\n"

    _configure_yarn_version(project, workspaces=workspaces)

    assert project.yarn.version == semver.Version.parse(version)
    assert project.yarn.binary == yarn_bin
    mock_install.assert_called_once()
    assert str(mock_install.call_args.args[0]) == spec.removeprefix("yarn@")
    mock_run_cmd.assert_called_once_with(
        cmd=["node", str(yarn_bin), "--version"],
        params={"cwd": rooted_tmp_path, "env": mock.ANY},
    )


@pytest.mark.parametrize(
    "yarn_path_version, package_manager_version, expected_error",
    [
        pytest.param(
            None,
            None,
            PackageRejected(
                "Unable to determine the yarn version to use to process the request",
                solution="Ensure that either yarnPath is defined in .yarnrc or that packageManager is defined in package.json",
            ),
            id="no-yarnpath-no-packagemanager",
        ),
        pytest.param(
            None,
            UnexpectedFormat("some error about packageManager formatting"),
            UnexpectedFormat("some error about packageManager formatting"),
            id="exception-parsing-packagemanager",
        ),
        pytest.param(
            semver.VersionInfo(3, 0, 1),
            semver.VersionInfo(3, 0, 0),
            PackageRejected(
                "Mismatch between the yarn versions specified by yarnPath (yarn@3.0.1) and packageManager (yarn@3.0.0)",
                solution="Ensure that the yarnPath version in .yarnrc and the packageManager version in package.json agree",
            ),
            id="yarnpath-packagemanager-mismatch",
        ),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn.main.get_semver_from_package_manager")
@mock.patch("hermeto.core.package_managers.javascript.yarn.main.get_semver_from_yarn_path")
def test_configure_yarn_version_fail(
    mock_yarn_path_semver: mock.Mock,
    mock_package_manager_semver: mock.Mock,
    yarn_path_version: semver.version.Version | None,
    package_manager_version: semver.version.Version | None | Exception,
    expected_error: Exception,
) -> None:
    mock_project = mock.Mock()
    mock_project.yarn_rc = mock.MagicMock()
    mock_project.package_json = mock.MagicMock()
    mock_yarn_path_semver.return_value = yarn_path_version
    mock_package_manager_semver.side_effect = [package_manager_version]

    with pytest.raises(type(expected_error)):
        _configure_yarn_version(mock_project)


YARN_VERSIONS = [yarn_version.value for yarn_version in YarnVersions.unsupported()]


@pytest.mark.parametrize(
    "package_manager_version, yarn_path_version",
    [
        pytest.param(
            pkg_mgr_version,
            yarn_path_version,
            id=f"package_manager,yarn_path-({str(pkg_mgr_version)}, {str(yarn_path_version)})",
        )
        for pkg_mgr_version, yarn_path_version in zip_longest(YARN_VERSIONS, YARN_VERSIONS[:1])
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn.main.get_semver_from_package_manager")
@mock.patch("hermeto.core.package_managers.javascript.yarn.main.get_semver_from_yarn_path")
def test_yarn_unsupported_version_fail(
    mock_yarn_path_semver: mock.Mock,
    mock_package_manager_semver: mock.Mock,
    package_manager_version: semver.version.Version | None | Exception,
    yarn_path_version: semver.version.Version,
) -> None:
    mock_project = mock.Mock()
    mock_project.yarn_rc = mock.MagicMock()
    mock_project.package_json = mock.MagicMock()
    mock_yarn_path_semver.return_value = None
    mock_package_manager_semver.return_value = package_manager_version

    with pytest.raises(PackageRejected):
        _configure_yarn_version(mock_project)


@pytest.mark.parametrize(
    "yarn_rc_content, yarn_version",
    [
        pytest.param("", "3.0.0", id="empty_yarn_rc"),
        pytest.param("", "3.9.0-rc.1", id="yarn_v3_prerelease"),
        pytest.param("", "4.0.0", id="yarn_v4"),
        pytest.param("", "4.0.0-0", id="yarn_v4_first_prerelease"),
        pytest.param("", "4.0.0-alpha.1", id="yarn_v4_alpha"),
        pytest.param("", "4.0.0-rc1", id="yarn_v4_rc1"),
        pytest.param("", "4.0.0-rc.1", id="yarn_v4_rc_dot_1"),
        pytest.param("", "5.0.0-rc.1", id="future_yarn_prerelease"),
        pytest.param("", "5.0.0", id="future_yarn_major"),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn.project.YarnRc.write")
def test_set_yarnrc_configuration(
    mock_write: mock.Mock,
    yarn_rc_content: str,
    yarn_version: str,
    rooted_tmp_path: RootedPath,
) -> None:
    yarn_rc_path = rooted_tmp_path.join_within_root(".yarnrc.yml")
    with open(yarn_rc_path, "w") as f:
        f.write(yarn_rc_content)
    yarn_rc = YarnRc.from_file(yarn_rc_path)

    project = Project(
        rooted_tmp_path, yarn_rc, PackageJson(rooted_tmp_path.path / "package.json", {})
    )
    project.yarn = mock.Mock(spec=Yarn, version=semver.Version.parse(yarn_version))
    output_dir = rooted_tmp_path.join_within_root("output")

    _set_yarnrc_configuration(project, output_dir)

    expected_data = {
        "checksumBehavior": "throw",
        "enableGlobalCache": True,
        "enableImmutableInstalls": True,
        "enableMirror": False,
        "enableScripts": False,
        "enableStrictSsl": True,
        "enableTelemetry": False,
        "globalFolder": f"{output_dir}/deps/yarn",
        "ignorePath": True,
        "unsafeHttpWhitelist": [],
        "pnpMode": "strict",
    }

    if project.yarn.version.major >= 4:
        expected_data["enableConstraintsChecks"] = False

    assert yarn_rc.data == expected_data
    mock_write.assert_called_once()


@pytest.mark.parametrize(
    "opt_path",
    [
        pytest.param("/custom/path", id="installStatePath"),
        pytest.param("/custom/path", id="patchFolder"),
        pytest.param("/custom/path", id="pnpDataPath"),
        pytest.param("/custom/path", id="pnpUnpluggedFolder"),
        pytest.param("/custom/path", id="virtualFolder"),
    ],
)
def test_verify_yarnrc_paths_fail(
    request: pytest.FixtureRequest, tmp_path: Path, opt_path: str
) -> None:
    source_dir = RootedPath(tmp_path)
    project = mock.Mock()
    project.source_dir = source_dir
    project.yarn_rc = YarnRc(
        source_dir.join_within_root(".yarnrc.yml"), {request.node.callspec.id: opt_path}
    )

    with pytest.raises(PackageRejected):
        _verify_yarnrc_paths(project)


class TestYarnWorkspaces:
    @pytest.fixture
    def yarn_project(self, rooted_tmp_path: RootedPath) -> Project:
        project = Project(
            rooted_tmp_path,
            YarnRc(rooted_tmp_path.join_within_root(".yarnrc.yml"), {}),
            PackageJson(rooted_tmp_path.path / "package.json", {}),
        )
        project.yarn = Yarn(
            Path("/cache/yarn/4.6.0/yarn.js"), install_dir=Path("/cache/yarn/4.6.0")
        )
        return project

    @pytest.mark.parametrize(
        "package_manager, yarn_path",
        [
            ("yarn@3.6.1", None),
            (None, ".yarn/releases/yarn-3.6.1.cjs"),
            ("yarn@3.6.1+sha224." + "a" * 56, ".yarn/releases/yarn-3.6.1.cjs"),
        ],
    )
    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.Yarn._install")
    def test_workspace_focus_rejected_for_yarn_v3(
        self,
        mock_install: mock.Mock,
        mock_run_cmd: mock.Mock,
        rooted_tmp_path: RootedPath,
        package_manager: str | None,
        yarn_path: str | None,
    ) -> None:
        """Reject unsupported workspace focus before downloading or executing Yarn."""
        mock_install.side_effect = FetchError("Yarn release is unavailable")
        project = Project(
            rooted_tmp_path,
            YarnRc(rooted_tmp_path.join_within_root(".yarnrc.yml"), {"yarnPath": yarn_path}),
            PackageJson(rooted_tmp_path.path / "package.json", {"packageManager": package_manager}),
        )

        with pytest.raises(PackageRejected):
            _resolve_yarn_project(project, rooted_tmp_path, Mode.STRICT, workspaces=["app"])

        mock_install.assert_not_called()
        mock_run_cmd.assert_not_called()
        assert not project.package_json.path.exists()

    @mock.patch("hermeto.core.package_managers.javascript.yarn.main._yarn_workspace_dirs")
    def test_strip_workspace_scripts(
        self,
        mock_yarn_workspace_dirs: mock.Mock,
        rooted_tmp_path: RootedPath,
        yarn_project: Project,
    ) -> None:
        """Scripts are removed from workspace package.json files reported by Yarn."""
        root_json = rooted_tmp_path.join_within_root("package.json")
        root_json.path.write_text(json.dumps({"name": "root", "workspaces": ["packages/app"]}))

        pkg_a_dir = rooted_tmp_path.join_within_root("packages", "app")
        pkg_a_dir.path.mkdir(parents=True)
        pkg_a_json = pkg_a_dir.join_within_root("package.json")
        pkg_a_json.path.write_text(
            json.dumps({"name": "app", "scripts": {"build": "tsc", "postinstall": "echo hi"}})
        )

        pkg_b_dir = rooted_tmp_path.join_within_root("packages", "unrelated")
        pkg_b_dir.path.mkdir(parents=True)
        pkg_b_json = pkg_b_dir.join_within_root("package.json")
        pkg_b_json.path.write_text(
            json.dumps({"name": "unrelated", "scripts": {"postinstall": "echo bad"}})
        )

        mock_yarn_workspace_dirs.return_value = [pkg_a_dir.path]
        _strip_workspace_scripts(yarn_project)

        data_a = json.loads(pkg_a_json.path.read_text())
        assert "scripts" not in data_a

        # Packages not known to Yarn must not be modified.
        data_b = json.loads(pkg_b_json.path.read_text())
        assert data_b["scripts"] == {"postinstall": "echo bad"}

    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    def test_workspace_dirs(
        self, mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath, yarn_project: Project
    ) -> None:
        locations = [".", "packages/shared", "packages/shared/nested/child"]
        for location in locations:
            workspace_dir = rooted_tmp_path.path / location
            workspace_dir.mkdir(parents=True, exist_ok=True)
            Path(workspace_dir, "package.json").write_text("{}")

        workspaces_ndjson = [
            json.dumps({"location": loc, "name": f"wsp-{i}"}) for i, loc in enumerate(locations)
        ]

        # extra newlines in the NDJSON are intentional to test whitespace stripping
        mock_run_cmd.return_value = "\n\n  \n".join(workspaces_ndjson) + "\n"

        assert _yarn_workspace_dirs(yarn_project) == [
            rooted_tmp_path.path / location for location in locations
        ]

    @pytest.mark.parametrize(
        "output",
        [
            pytest.param('{"location": "."}\ninvalid json', id="malformed-json"),
            pytest.param("{}", id="location-missing"),
            pytest.param('{"location": ""}', id="location-empty"),
        ],
    )
    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    def test_invalid_cmd_output(
        self,
        mock_run_cmd: mock.Mock,
        rooted_tmp_path: RootedPath,
        yarn_project: Project,
        output: str,
    ) -> None:
        rooted_tmp_path.join_within_root("package.json").write_text("{}")
        mock_run_cmd.return_value = output

        with pytest.raises(RuntimeError):
            _yarn_workspace_dirs(yarn_project)

    @mock.patch("hermeto.core.utils.shutil.which", return_value="/usr/bin/node")
    @mock.patch("hermeto.core.utils.subprocess.run")
    def test_execution_environment(
        self,
        mock_subprocess_run: mock.Mock,
        mock_which: mock.Mock,
        monkeypatch: pytest.MonkeyPatch,
        rooted_tmp_path: RootedPath,
        yarn_project: Project,
    ) -> None:
        """The listing must use the Yarn toolchain's minimal env, not the parent's."""
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        monkeypatch.setenv("FOO", "foo")
        rooted_tmp_path.join_within_root("package.json").write_text("{}")
        mock_subprocess_run.return_value.stdout = '{"location": "."}\n'

        _yarn_workspace_dirs(yarn_project)

        mock_which.assert_called_once_with("node")
        mock_subprocess_run.assert_called_once()

        args, kwargs = mock_subprocess_run.call_args
        assert args == (
            ["/usr/bin/node", str(yarn_project.yarn.binary), "workspaces", "list", "--json"],
        )
        assert "PATH" in kwargs["env"] and "FOO" not in kwargs["env"]
        assert kwargs["env"]["YARN_IGNORE_PATH"] == "true"
        assert kwargs["env"]["NODE_USE_SYSTEM_CA"] == "1"

    @pytest.fixture
    def _workspace_escape_dirs(self, rooted_tmp_path: RootedPath) -> tuple[Project, RootedPath]:
        project_dir = rooted_tmp_path.re_root("project")
        outside_dir = rooted_tmp_path.join_within_root("outside")
        project_dir.mkdir()
        outside_dir.mkdir()
        outside_dir.join_within_root("package.json").write_text("{}")
        project = Project(
            project_dir,
            YarnRc(project_dir.join_within_root(".yarnrc.yml"), {}),
            PackageJson(project_dir.path / "package.json", {}),
        )
        project.yarn = Yarn(
            Path("/cache/yarn/4.6.0/yarn.js"), install_dir=Path("/cache/yarn/4.6.0")
        )
        return project, outside_dir

    @pytest.mark.parametrize(
        "is_absolute", [True, False], ids=["absolute-traversal", "relative-traversal"]
    )
    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    def test_workspace_path_escape(
        self,
        mock_run_cmd: mock.Mock,
        _workspace_escape_dirs: tuple[Project, RootedPath],
        rooted_tmp_path: RootedPath,
        is_absolute: bool,
    ) -> None:
        project, outside_dir = _workspace_escape_dirs
        location = "../outside" if not is_absolute else str(rooted_tmp_path.path / "outside")
        mock_run_cmd.return_value = json.dumps({"location": location})

        with pytest.raises(PackageRejected):
            _yarn_workspace_dirs(project)

    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    def test_workspace_symlink_escape_workspace(
        self,
        mock_run_cmd: mock.Mock,
        _workspace_escape_dirs: tuple[Project, RootedPath],
    ) -> None:
        project, outside_dir = _workspace_escape_dirs

        Path(project.source_dir.path, "workspace").symlink_to(
            outside_dir.path, target_is_directory=True
        )
        mock_run_cmd.return_value = '{"location": "workspace"}'

        with pytest.raises(PackageRejected):
            _yarn_workspace_dirs(project)

    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    def test_workspace_symlink_escape_manifest(
        self,
        mock_run_cmd: mock.Mock,
        _workspace_escape_dirs: tuple[Project, RootedPath],
    ) -> None:
        project, outside_dir = _workspace_escape_dirs
        workspace_dir = Path(project.source_dir.path, "workspace")
        workspace_dir.mkdir()

        Path(workspace_dir, "package.json").symlink_to(Path(outside_dir.path, "package.json"))
        mock_run_cmd.return_value = '{"location": "workspace"}'

        with pytest.raises(PackageRejected):
            _yarn_workspace_dirs(project)

    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    def test_strip_workspace_scripts_nested(
        self, mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath, yarn_project: Project
    ) -> None:
        # type annotation to prevent mypy from inferring ws_metadata as object and complain later
        manifests: dict[str, dict[str, str | list[str]]] = {
            ".": {"name": "root", "workspaces": ["packages/*"]},
            "packages/shared": {"name": "shared", "workspaces": ["nested/*"]},
            "packages/shared/nested/child": {"name": "child"},
        }

        for ws_location, ws_metadata in manifests.items():
            workspace_dir = Path(rooted_tmp_path.path, ws_location)
            workspace_dir.mkdir(parents=True, exist_ok=True)

            with open(Path(workspace_dir, "package.json"), "w") as fd:
                manifest_str = json.dumps(ws_metadata | {"scripts": {"postinstall": "exit 1"}})
                fd.write(manifest_str)

        mock_run_cmd.return_value = "\n".join(
            json.dumps({"location": ws_location}) for ws_location in manifests
        )

        _strip_workspace_scripts(yarn_project)

        for ws_location, ws_metadata in manifests.items():
            manifest_path = Path(rooted_tmp_path.path, ws_location, "package.json")
            expected_metadata = ws_metadata
            actual_metadata = json.loads(manifest_path.read_text())

            assert expected_metadata == actual_metadata


# --- Tests for git dependency support ---


@pytest.mark.parametrize(
    "input_request",
    [pytest.param([{"type": "yarn", "path": "."}], id="single_package")],
    indirect=["input_request"],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn.main._resolve_yarn_project")
@mock.patch("hermeto.core.package_managers.javascript.yarn.project.Project.from_source_dir")
def test_fetch_yarn_source_git_dep_annotation(
    mock_project_from_source_dir: mock.Mock,
    mock_resolve_yarn: mock.Mock,
    input_request: Request,
    yarn_env_variables: list[EnvironmentVariable],
) -> None:
    mock_project = mock.Mock()
    mock_project_from_source_dir.return_value = mock_project

    components = [
        Component(
            name="foo",
            purl="pkg:npm/foo@1.0.0?vcs_url=git+https://github.com/owner/foo.git@abc123",
            version="1.0.0",
        )
    ]
    git_deps = [GitDep(name="foo", clone_url="https://github.com/owner/foo.git", ref="abc123")]
    mock_resolve_yarn.return_value = (components, [], git_deps)

    output = fetch_yarn_source(input_request)

    git_ann = first_true(
        output.annotations,
        pred=lambda a: a.text == "hermeto:permissive-mode:yarn:using-git-dependencies",
    )
    assert git_ann is not None
    assert components[0].bom_ref in git_ann.subjects


@contextmanager
def _make_project(
    package_json_data: dict[str, Any] | None = None,
) -> Iterator[tuple[Project, mock.Mock, mock.Mock]]:
    """Build an in-memory Project with ``.write()`` stubbed on package.json and yarnrc.

    Yields ``(project, package_json_write, yarn_rc_write)``.
    """
    source_dir = RootedPath("/fake/project")
    yarn_rc = YarnRc(source_dir.join_within_root(".yarnrc.yml"), {})
    package_json = PackageJson(
        source_dir.join_within_root("package.json").path,
        package_json_data or {"name": "test-project", "version": "1.0.0"},
    )
    project = Project(source_dir=source_dir, yarn_rc=yarn_rc, package_json=package_json)
    with (
        mock.patch.object(project.package_json, "write") as mock_pj_write,
        mock.patch.object(project.yarn_rc, "write") as mock_yarn_write,
    ):
        yield project, mock_pj_write, mock_yarn_write


# A comprehensive lockfile that exercises multiple code paths in one test:
# HTTPS git dep, SSH git dep, scoped git dep, npm dep (skipped), __metadata (skipped).
MIXED_LOCKFILE = {
    "__metadata": {"version": 8, "cacheKey": "10c0"},
    "lodash@npm:4.17.21": {
        "version": "4.17.21",
        "resolution": "lodash@npm:4.17.21",
    },
    "bitbucket-without-deps@https://bitbucket.org/org/repo.git#commit=9e164b97": {
        "version": "1.0.0",
        "resolution": "bitbucket-without-deps@https://bitbucket.org/org/repo.git#commit=9e164b97",
    },
    "github-without-deps@git@github.com:org/repo.git#commit=2f0ce1d7": {
        "version": "1.0.0",
        "resolution": "github-without-deps@git@github.com:org/repo.git#commit=2f0ce1d7",
    },
    "@databricks/json-bigint@https://github.com/databricks/json-bigint.git#commit=a1defaf9": {
        "version": "0.2.3",
        "resolution": "@databricks/json-bigint@https://github.com/databricks/json-bigint.git#commit=a1defaf9",
    },
}


class TestParseLockfileGitDeps:
    def test_parses_mixed_lockfile(self) -> None:
        result = _git_deps_from_lockfile(MIXED_LOCKFILE)

        # Should find 3 git deps (HTTPS, SSH, scoped) and skip __metadata + npm
        assert len(result) == 3

        by_name = {d.name: d for d in result}

        # HTTPS git dep
        assert by_name["bitbucket-without-deps"].clone_url == ("https://bitbucket.org/org/repo.git")
        assert by_name["bitbucket-without-deps"].ref == "9e164b97"

        # SSH (SCP-style) git dep
        assert by_name["github-without-deps"].clone_url == ("git@github.com:org/repo.git")
        assert by_name["github-without-deps"].ref == "2f0ce1d7"

        # Scoped git dep
        assert by_name["@databricks/json-bigint"].clone_url == (
            "https://github.com/databricks/json-bigint.git"
        )
        assert by_name["@databricks/json-bigint"].ref == "a1defaf9"

    def test_empty_lockfile(self) -> None:
        assert _git_deps_from_lockfile({}) == []

    @pytest.mark.parametrize(
        "lockfile",
        [
            {
                "ccto-wo-deps@patch:ccto-wo-deps@git@github.com%3Acachito-testing/cachito-npm-without-deps.git%23commit=2f0ce1d7b1f8b35572d919428b965285a69583f6#./.yarn/patches/ccto-wo-deps-git@github.com-e0fce8c89c.patch::version=1.0.0&hash=51a91f&locator=berryscary%40workspace%3A.": {
                    "version": "1.0.0",
                    "resolution": "ccto-wo-deps@patch:ccto-wo-deps@git@github.com%3Acachito-testing/cachito-npm-without-deps.git%23commit=2f0ce1d7b1f8b35572d919428b965285a69583f6#./.yarn/patches/ccto-wo-deps-git@github.com-e0fce8c89c.patch::version=1.0.0&hash=51a91f&locator=berryscary%40workspace%3A.",
                },
            },
            {
                "npm-lifecycle-scripts@https://github.com/chmeliik/js-lifecycle-scripts.git#workspace=my-workspace&commit=0e786c88d5aca79a68428dadaed4b096bf2ae3e0": {
                    "version": "1.0.0",
                    "resolution": "npm-lifecycle-scripts@https://github.com/chmeliik/js-lifecycle-scripts.git#workspace=my-workspace&commit=0e786c88d5aca79a68428dadaed4b096bf2ae3e0",
                },
            },
        ],
        ids=["patched-git", "workspace-git"],
    )
    def test_rejects_unsupported_git_deps(self, lockfile: dict) -> None:
        with pytest.raises(UnsupportedFeature):
            _git_deps_from_lockfile(lockfile)

    def test_ignores_patches_of_non_git_deps(self) -> None:
        lockfile = {
            "left-pad@patch:left-pad@npm%3A1.3.0#./.yarn/patches/left-pad.patch"
            "::version=1.3.0&hash=abc123&locator=berryscary%40workspace%3A.": {
                "version": "1.3.0",
                "resolution": (
                    "left-pad@patch:left-pad@npm%3A1.3.0#./.yarn/patches/left-pad.patch"
                    "::version=1.3.0&hash=abc123&locator=berryscary%40workspace%3A."
                ),
            },
        }

        assert _git_deps_from_lockfile(lockfile) == []

    def test_extracts_plain_git_despite_npm_patches(self) -> None:
        lockfile = {
            "foo@https://github.com/owner/foo.git#commit=abc123": {
                "version": "1.0.0",
                "resolution": "foo@https://github.com/owner/foo.git#commit=abc123",
            },
            "left-pad@patch:left-pad@npm%3A1.3.0#./.yarn/patches/left-pad.patch"
            "::version=1.3.0&hash=abc123&locator=berryscary%40workspace%3A.": {
                "version": "1.3.0",
                "resolution": (
                    "left-pad@patch:left-pad@npm%3A1.3.0#./.yarn/patches/left-pad.patch"
                    "::version=1.3.0&hash=abc123&locator=berryscary%40workspace%3A."
                ),
            },
        }

        result = _git_deps_from_lockfile(lockfile)
        assert len(result) == 1
        assert result[0].name == "foo"


@pytest.mark.parametrize(
    "protocol, source, expected",
    [
        ("https", "//github.com/owner/repo.git", "https://github.com/owner/repo.git"),
        ("git@github.com", "cachito-testing/repo.git", "git@github.com:cachito-testing/repo.git"),
        ("git+ssh", "//git@github.com/owner/repo.git", "ssh://git@github.com/owner/repo.git"),
        ("git+https", "//github.com/owner/repo.git", "https://github.com/owner/repo.git"),
    ],
)
def test_build_clone_url(protocol: str, source: str, expected: str) -> None:
    assert _build_clone_url(protocol, source) == expected


def test_build_clone_url_invalid() -> None:
    with pytest.raises(PackageRejected, match="Cannot construct clone URL"):
        _build_clone_url(None, "//github.com/owner/repo.git")


@pytest.mark.parametrize(
    "clone_url, ref, expected",
    [
        (
            "https://github.com/owner/foo.git",
            "abc123",
            "git+https://github.com/owner/foo.git@abc123",
        ),
        (
            "git@github.com:owner/bar.git",
            "def456",
            "git+ssh://git@github.com/owner/bar.git@def456",
        ),
        (
            "ssh://git@github.com/owner/baz.git",
            "abc999",
            "git+ssh://git@github.com/owner/baz.git@abc999",
        ),
    ],
)
def test_build_vcs_url(clone_url: str, ref: str, expected: str) -> None:
    dep = GitDep(name="pkg", clone_url=clone_url, ref=ref)
    assert _build_vcs_url(dep) == expected


class TestCloneAndResolveGitDeps:
    @mock.patch("hermeto.core.package_managers.javascript.yarn.main.clone_repo_pack_archive")
    def test_clones_writes_relative_resolutions_and_dedupes(self, mock_clone: mock.Mock) -> None:
        output_dir = RootedPath("/fake/output")
        tarball = output_dir.join_within_root(
            "deps/yarn/github.com/owner/my-dep/my-dep-external-gitcommit-abc123.tgz"
        )
        mock_clone.return_value = tarball

        git_deps: list[GitDep] = [
            GitDep(
                name="my-dep",
                clone_url="https://github.com/owner/my-dep.git",
                ref="abc123",
            ),
            GitDep(
                name="my-dep-alias",
                clone_url="https://github.com/owner/my-dep.git",
                ref="abc123",
            ),
        ]

        with _make_project() as (project, mock_pj_write, _):
            project_files, tarball_vcs_url_map = _clone_and_resolve_git_deps(
                project, git_deps, output_dir
            )

            # clone_repo_pack_archive called only once for the deduped source
            mock_clone.assert_called_once()
            tarball_path = str(tarball.path)
            assert "my-dep-external-gitcommit-abc123.tgz" in tarball_path

            # Verify package.json resolutions were updated in memory
            resolutions = project.package_json.data["resolutions"]
            for name in ("my-dep", "my-dep-alias"):
                assert name in resolutions
                assert resolutions[name].startswith("file:")
            mock_pj_write.assert_called_once()

            # Verify ProjectFile template uses ${output_dir}
            assert len(project_files) == 1
            pf_template = json.loads(project_files[0].template)
            assert "${output_dir}" in pf_template["resolutions"]["my-dep"]
            assert "${output_dir}" in pf_template["resolutions"]["my-dep-alias"]

            assert len(tarball_vcs_url_map) == 1
            assert tarball_path in tarball_vcs_url_map
            assert (
                tarball_vcs_url_map[tarball_path]
                == "git+https://github.com/owner/my-dep.git@abc123"
            )

    def test_rejects_name_collision(self) -> None:
        output_dir = RootedPath("/fake/output")

        git_deps: list[GitDep] = [
            GitDep(name="my-dep", clone_url="https://github.com/owner/repo-a.git", ref="aaa"),
            GitDep(name="my-dep", clone_url="https://github.com/owner/repo-b.git", ref="bbb"),
        ]

        with (
            _make_project() as (project, _, _),
            pytest.raises(PackageRejected),
        ):
            _clone_and_resolve_git_deps(project, git_deps, output_dir)

    @mock.patch("hermeto.core.package_managers.javascript.yarn.main.clone_repo_pack_archive")
    def test_dedupes_alternate_url_spellings(self, mock_clone: mock.Mock) -> None:
        """https and SSH URLs for the same host/ns/repo/ref share one tarball and vcs_url."""
        output_dir = RootedPath("/fake/output")
        tarball = output_dir.join_within_root(
            "deps/yarn/github.com/owner/my-dep/my-dep-external-gitcommit-abc123.tgz"
        )
        mock_clone.return_value = tarball

        git_deps: list[GitDep] = [
            GitDep(
                name="my-dep",
                clone_url="https://github.com/owner/my-dep.git",
                ref="abc123",
            ),
            GitDep(
                name="my-dep-ssh",
                clone_url="git@github.com:owner/my-dep.git",
                ref="abc123",
            ),
        ]

        with _make_project() as (project, _, _):
            _, tarball_vcs_url_map = _clone_and_resolve_git_deps(project, git_deps, output_dir)

            mock_clone.assert_called_once()
            tarball_path = str(tarball.path)
            assert tarball_vcs_url_map == {
                tarball_path: "git+https://github.com/owner/my-dep.git@abc123",
            }
            resolutions = project.package_json.data["resolutions"]
            assert "my-dep" in resolutions
            assert "my-dep-ssh" in resolutions


class TestSetYarnrcConfigurationGitDeps:
    def test_immutable_installs_always_true(self) -> None:
        output_dir = RootedPath("/fake/output")

        with _make_project() as (project, _, mock_yarn_write):
            project.yarn = mock.Mock(spec=Yarn, version=semver.Version.parse("4.0.0"))
            _set_yarnrc_configuration(project, output_dir)

            assert project.yarn_rc["enableImmutableInstalls"] is True
            mock_yarn_write.assert_called_once()


class TestResolveYarnProjectGitDepsStrictMode:
    @mock.patch("hermeto.core.package_managers.javascript.yarn.main._parse_lockfile_git_deps")
    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
    @mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.Yarn._install")
    @mock.patch(
        "hermeto.core.package_managers.javascript.yarn.main.get_semver_from_package_manager"
    )
    @mock.patch("hermeto.core.package_managers.javascript.yarn.main.get_semver_from_yarn_path")
    def test_rejects_git_deps_in_strict_mode(
        self,
        mock_yarn_path: mock.Mock,
        mock_pkg_mgr: mock.Mock,
        mock_install_yarn: mock.Mock,
        mock_run_cmd: mock.Mock,
        mock_parse_git_deps: mock.Mock,
    ) -> None:
        mock_yarn_path.return_value = semver.Version.parse("4.0.0")
        mock_pkg_mgr.return_value = semver.Version.parse("4.0.0")
        mock_install_yarn.return_value = Yarn(Path("/fake/yarn.js"), install_dir=Path("/fake"))
        mock_run_cmd.return_value = "4.0.0\n"
        mock_parse_git_deps.return_value = [
            GitDep(
                name="my-dep",
                clone_url="https://github.com/owner/my-dep.git",
                ref="abc123",
            )
        ]

        output_dir = RootedPath("/fake/output")

        with (
            _make_project() as (project, _, _),
            pytest.raises(PackageRejected),
        ):
            _resolve_yarn_project(project, output_dir, Mode.STRICT)

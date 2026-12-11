# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import git
import pytest

from hermeto.core.errors import (
    PackageRejected,
    UnexpectedFormat,
)
from hermeto.core.models.input import Request
from hermeto.core.models.sbom import (
    PROXY_COMMENT,
    PROXY_REF_TYPE,
    Component,
    ExternalReference,
)
from hermeto.core.package_managers.gomod.go import (
    Go,
    GoWork,
)
from hermeto.core.package_managers.gomod.local import LocalModuleResolver, ResolvedLocalModule
from hermeto.core.package_managers.gomod.main import (
    Module,
    ModuleID,
    Package,
    ParsedModule,
    ParsedOrigin,
    ParsedPackage,
    StandardPackage,
    _create_modules_from_parsed_data,
    _create_packages_from_parsed_data,
    _deduplicate_resolved_modules,
    _disable_telemetry,
    _get_local_module_dir,
    _get_proxy_for_module,
    _parse_go_sum,
    _parse_main_modules,
    _parse_vendor,
    _resolve_gomod,
    _validate_local_modules,
    _vendor_change_list,
)
from hermeto.core.rooted_path import PathOutsideRoot, RootedPath
from hermeto.core.scm import GitSourceLocation, RepoID
from tests.common_utils import GIT_REF, write_file_tree

GO_CMD_PATH = "/usr/bin/go"
# GitPython Diff change type identifiers
# See: https://gitpython.readthedocs.io/en/stable/reference.html#git.diff.Diff.change_type
DIFF_ADDED = "A"
DIFF_MODIFIED = "M"


@pytest.fixture(scope="module", autouse=True)
def mock_which_go() -> Iterator[None]:
    """Make shutil.which return GO_CMD_PATH for all the tests in this file.

    Whenever we execute a command, we use shutil.which to look for it first. To ensure
    that these tests don't depend on the state of the developer's machine, the returned
    go path must be mocked.
    """
    with mock.patch("shutil.which") as mock_which:
        mock_which.return_value = GO_CMD_PATH
        yield


@pytest.fixture(autouse=True)
def mock_go_release() -> Iterator[mock.MagicMock]:
    with mock.patch("hermeto.core.package_managers.gomod.go.Go._get_release") as _mock:
        # Using a side_effect instead of return_value because return_value always takes precedence
        # and we would not be able to override this easily.
        _mock.side_effect = lambda: "go1.21.0"
        yield _mock


@pytest.fixture
def gomod_input_packages() -> list[dict[str, str]]:
    return [{"type": "gomod"}]


@pytest.fixture
def gomod_request(tmp_path: Path, gomod_input_packages: list[dict[str, str]]) -> Request:
    # Create folder in the specified path, otherwise Request validation would fail
    for package in gomod_input_packages:
        if "path" in package:
            (tmp_path / package["path"]).mkdir(exist_ok=True)

    return Request(
        source_dir=tmp_path,
        output_dir=tmp_path / "output",
        packages=gomod_input_packages,
    )


@pytest.mark.parametrize(
    "symlinked_file",
    [
        "go.mod",
        "go.sum",
        "vendor/modules.txt",
        "some-package/foo.go",
        "vendor/github.com/foo/bar/main.go",
    ],
)
def test_resolve_gomod_suspicious_symlinks(symlinked_file: str, gomod_request: Request) -> None:
    tmp_path = gomod_request.source_dir.path
    tmp_path.joinpath(symlinked_file).parent.mkdir(parents=True, exist_ok=True)
    tmp_path.joinpath(symlinked_file).symlink_to("/foo")
    go_work = mock.Mock(spec=GoWork)

    app_dir = gomod_request.source_dir

    with pytest.raises(PathOutsideRoot):
        _resolve_gomod(app_dir, gomod_request, tmp_path, Go(), go_work)


@pytest.mark.parametrize(
    "go_sum_content, expect_modules",
    [
        (None, set()),
        ("", set()),
        (
            textwrap.dedent(
                """
                github.com/creack/pty v1.1.18 h1:n56/Zwd5o6whRC5PMGretI4IdRLlmBXYNjScPaBgsbY=

                github.com/davecgh/go-spew v1.1.0/go.mod h1:J7Y8YcW2NihsgmVo/mv3lAwl/skON4iLHjSsI+c5H38=

                github.com/davecgh/go-spew v1.1.1 h1:vj9j/u1bqnvCEfJOwUhtlOARqs3+rkHYY13jYWTU97c=
                github.com/davecgh/go-spew v1.1.1/go.mod h1:J7Y8YcW2NihsgmVo/mv3lAwl/skON4iLHjSsI+c5H38=

                github.com/moby/term v0.0.0-20221205130635-1aeaba878587 h1:HfkjXDfhgVaN5rmueG8cL8KKeFNecRCXFhaJ2qZ5SKA=
                github.com/moby/term v0.0.0-20221205130635-1aeaba878587/go.mod h1:8FzsFHVUBGZdbDsJw/ot+X+d5HLUbvklYLJ9uGfcI3Y=
                """
            ),
            {
                ("github.com/creack/pty", "v1.1.18"),  # has the .zip checksum => include it
                # ("github.com/davecgh/go-spew", "v1.1.0"),  # only the .mod checksum => exclude it
                ("github.com/davecgh/go-spew", "v1.1.1"),
                ("github.com/moby/term", "v0.0.0-20221205130635-1aeaba878587"),
            },
        ),
    ],
)
def test_parse_go_sum(
    go_sum_content: str | None,
    expect_modules: set[ModuleID],
    rooted_tmp_path: RootedPath,
) -> None:
    go_sum_file = rooted_tmp_path.join_within_root("go.sum")

    if go_sum_content is not None:
        go_sum_file.path.write_text(go_sum_content)

    parsed_modules = _parse_go_sum(go_sum_file)
    assert frozenset(expect_modules) == parsed_modules


def test_parse_broken_go_sum(rooted_tmp_path: RootedPath, caplog: pytest.LogCaptureFixture) -> None:
    go_sum_content = textwrap.dedent(
        """\
        github.com/creack/pty v1.1.18 h1:n56/Zwd5o6whRC5PMGretI4IdRLlmBXYNjScPaBgsbY=
        github.com/davecgh/go-spew v1.1.0/go.mod
        github.com/davecgh/go-spew v1.1.1 h1:vj9j/u1bqnvCEfJOwUhtlOARqs3+rkHYY13jYWTU97c=
        github.com/davecgh/go-spew v1.1.1/go.mod h1:J7Y8YcW2NihsgmVo/mv3lAwl/skON4iLHjSsI+c5H38=
        github.com/moby/term v0.0.0-20221205130635-1aeaba878587 h1:HfkjXDfhgVaN5rmueG8cL8KKeFNecRCXFhaJ2qZ5SKA=
        github.com/moby/term v0.0.0-20221205130635-1aeaba878587/go.mod h1:8FzsFHVUBGZdbDsJw/ot+X+d5HLUbvklYLJ9uGfcI3Y=
        """
    )
    expect_modules = frozenset([("github.com/creack/pty", "v1.1.18")])

    submodule = rooted_tmp_path.join_within_root("submodule")
    submodule.path.mkdir()
    go_sum_file = submodule.join_within_root("go.sum")
    go_sum_file.path.write_text(go_sum_content)

    assert _parse_go_sum(go_sum_file) == expect_modules
    assert caplog.messages == [
        "submodule/go.sum:2: malformed line, skipping the rest of the file: 'github.com/davecgh/go-spew v1.1.0/go.mod'",
    ]


@pytest.mark.parametrize(
    "project_path, stream, expected_modules",
    (
        pytest.param(
            "/home/my-projects/simple-project",
            textwrap.dedent(
                """
                {
                    "Path": "github.com/my-org/simple-project",
                    "Main": true,
                    "Dir": "/home/my-projects/simple-project",
                    "GoMod": "/home/my-projects/simple-project/go.mod",
                    "GoVersion": "1.19"
                }
                """
            ),
            [
                ParsedModule(
                    path="github.com/my-org/simple-project",
                    main=True,
                    dir="/home/my-projects/simple-project",
                ),
            ],
            id="no_workspaces",
        ),
        pytest.param(
            "/home/my-projects/project-with-workspaces",
            textwrap.dedent(
                """
                {
                    "Path": "github.com/my-org/project-with-workspaces",
                    "Main": true,
                    "Dir": "/home/my-projects/project-with-workspaces",
                    "GoMod": "/home/my-projects/project-with-workspaces/go.mod",
                    "GoVersion": "1.19"
                }
                {
                    "Path": "github.com/my-org/work",
                    "Main": true,
                    "Dir": "/home/my-projects/project-with-workspaces/work",
                    "GoMod": "/home/my-projects/project-with-workspaces/work/go.mod"
                }
                {
                    "Path": "github.com/my-org/space",
                    "Main": true,
                    "Dir": "/home/my-projects/project-with-workspaces/space",
                    "GoMod": "/home/my-projects/project-with-workspaces/space/go.mod"
                }
                """
            ),
            [
                ParsedModule(
                    path="github.com/my-org/project-with-workspaces",
                    main=True,
                    dir="/home/my-projects/project-with-workspaces",
                ),
                ParsedModule(
                    path="github.com/my-org/work",
                    main=True,
                    dir="/home/my-projects/project-with-workspaces/work",
                ),
                ParsedModule(
                    path="github.com/my-org/space",
                    main=True,
                    dir="/home/my-projects/project-with-workspaces/space",
                ),
            ],
            id="with_workspaces",
        ),
    ),
)
def test_parse_main_modules(
    project_path: str, stream: str, expected_modules: list[ParsedModule]
) -> None:
    go = mock.Mock(spec=Go, return_value=stream)

    assert _parse_main_modules(go, {}, RootedPath(project_path)) == expected_modules


def test_parse_main_modules_rejects_module_outside_its_workspace(
    rooted_tmp_path: RootedPath,
) -> None:
    # go.work lists only "member", so Go does not report the module in "not-a-member" at all
    member_dir = rooted_tmp_path.join_within_root("member")
    go = mock.Mock(
        spec=Go,
        return_value=json.dumps(
            {"Path": "example.com/member", "Main": True, "Dir": str(member_dir)}
        ),
    )

    with pytest.raises(PackageRejected):
        _parse_main_modules(go, {}, rooted_tmp_path.join_within_root("not-a-member"))


@pytest.mark.parametrize("has_workspaces", (False, True))
def test_create_modules_from_parsed_data(
    has_workspaces: bool,
    rooted_tmp_path: RootedPath,
) -> None:
    main_module_dir = rooted_tmp_path.join_within_root("target-module")

    source = GitSourceLocation(RepoID("https://github.com/org/repo.git", GIT_REF), rooted_tmp_path)
    local_module_resolver = mock.Mock(spec=LocalModuleResolver)
    local_module_resolver.resolve.return_value = ResolvedLocalModule("v1.5.0", source)

    go_work = None
    replacement_base = main_module_dir

    parsed_modules = [
        # simple module
        ParsedModule(
            path="golang.org/a/standard-module",
            version="v0.0.0-20190311183353-d8887717615a",
        ),
        # replaced module
        ParsedModule(
            path="github.com/a-neat-org/useful-module",
            version="v1.0.0",
            replace=ParsedModule(
                path="github.com/another-org/useful-module",
                version="v2.0.0",
            ),
        ),
        # locally replaced module, child folder
        ParsedModule(
            path="github.com/some-org/this-other-module",
            version="v0.0.1",
            replace=ParsedModule(
                path="./local-path",
            ),
        ),
        # locally replaced module, sibling folder
        ParsedModule(
            path="github.com/some-org/yet-another-module",
            version="v0.1.0",
            replace=ParsedModule(
                path="../sibling-path",
            ),
        ),
    ]

    modules_in_go_sum = frozenset(
        [
            ("golang.org/a/standard-module", "v0.0.0-20190311183353-d8887717615a"),
            # another-org/useful-module is missing
        ]
    )

    expect_modules = [
        Module(
            name="golang.org/a/standard-module",
            version="v0.0.0-20190311183353-d8887717615a",
            original_name="golang.org/a/standard-module",
        ),
        Module(
            name="github.com/another-org/useful-module",
            version="v2.0.0",
            original_name="github.com/a-neat-org/useful-module",
            missing_hash_in_file=Path("target-module/go.sum"),
        ),
        Module(
            name="github.com/some-org/this-other-module",
            version="v1.5.0",
            original_name="github.com/some-org/this-other-module",
            source=source,
        ),
        Module(
            name="github.com/some-org/yet-another-module",
            version="v1.5.0",
            original_name="github.com/some-org/yet-another-module",
            source=source,
        ),
    ]

    if has_workspaces:
        go_work = mock.MagicMock(spec=GoWork)
        go_work.__bool__.return_value = True
        go_work_path = rooted_tmp_path.join_within_root("workspace_dir/go.work")
        type(go_work).rooted_path = mock.PropertyMock(return_value=go_work_path)
        replacement_base = rooted_tmp_path.join_within_root("workspace_dir")
        expect_modules[1] = Module(
            name="github.com/another-org/useful-module",
            version="v2.0.0",
            original_name="github.com/a-neat-org/useful-module",
            missing_hash_in_file=Path("workspace_dir/go.work.sum"),
        )

    modules = _create_modules_from_parsed_data(
        main_module_dir,
        parsed_modules,
        modules_in_go_sum,
        local_module_resolver,
        go_work,
    )

    assert modules == expect_modules
    assert local_module_resolver.resolve.call_args_list == [
        mock.call(
            "github.com/some-org/this-other-module",
            replacement_base.join_within_root("local-path"),
        ),
        mock.call(
            "github.com/some-org/yet-another-module",
            replacement_base.join_within_root("../sibling-path"),
        ),
    ]


@pytest.mark.parametrize(
    ("module", "expected_component"),
    [
        pytest.param(
            Module(
                name="github.com/another-org/nice-repo",
                version="v0.0.1",
                original_name="github.com/my-org/nice-repo",
                proxy=["https://goproxy.corp.example.com"],
            ),
            Component(
                name="github.com/another-org/nice-repo",
                version="v0.0.1",
                purl="pkg:golang/github.com/another-org/nice-repo@v0.0.1?type=module",
                external_references=[
                    ExternalReference(
                        url="https://goproxy.corp.example.com",
                        type=PROXY_REF_TYPE,
                        comment=PROXY_COMMENT,
                    )
                ],
            ),
            id="proxied-dependency",
        ),
        pytest.param(
            Module(
                name="example.com/project",
                version="v1.5.0",
                original_name="example.com/project",
                source=GitSourceLocation(
                    RepoID("https://github.com/acme/project.git", GIT_REF),
                    RootedPath("/source-repo"),
                ),
            ),
            Component(
                name="example.com/project",
                version="v1.5.0",
                purl=(
                    "pkg:golang/example.com/project@v1.5.0?"
                    f"type=module&vcs_url=git%2Bhttps://github.com/acme/project.git%40{GIT_REF}"
                ),
            ),
            id="local-module-with-distinct-repository",
        ),
    ],
)
def test_module_to_component(module: Module, expected_component: Component) -> None:
    assert module.to_component() == expected_component


@pytest.mark.parametrize(
    ("module", "relative_path", "expected_purl"),
    [
        pytest.param(
            Module(
                name="example.com/local-library",
                version="v2.0.0",
                original_name="example.com/local-library",
                source=GitSourceLocation(
                    RepoID("https://github.com/acme/application.git", GIT_REF),
                    RootedPath("/source-repo"),
                ),
            ),
            "",
            (
                "pkg:golang/example.com/local-library@v2.0.0?"
                f"type=package&vcs_url=git%2Bhttps://github.com/acme/application.git%40{GIT_REF}"
            ),
            id="local-module-root-package",
        ),
        pytest.param(
            Module(
                name="example.com/local-library",
                version="v2.0.0",
                original_name="example.com/local-library",
                source=GitSourceLocation(
                    RepoID("https://github.com/acme/application.git", GIT_REF),
                    RootedPath("/source-repo").join_within_root("local-library"),
                ),
            ),
            "sub",
            (
                "pkg:golang/example.com/local-library/sub@v2.0.0?"
                "type=package&vcs_url=git%2Bhttps://github.com/acme/application.git%40"
                f"{GIT_REF}%23local-library/sub"
            ),
            id="local-subpackage",
        ),
    ],
)
def test_package_purl(module: Module, relative_path: str, expected_purl: str) -> None:
    assert Package(relative_path=relative_path, module=module).purl == expected_purl


@pytest.mark.parametrize(
    "proxy_url, has_origin, expected_proxies",
    [
        ("https://goproxy.corp.example.com,direct", True, None),
        ("https://proxy.golang.org,direct", False, None),
        ("https://goproxy.corp.example.com,direct", False, ["https://goproxy.corp.example.com"]),
        (
            "https://goproxy.corp.example.com,https://proxy.golang.org,direct",
            False,
            ["https://goproxy.corp.example.com", "https://proxy.golang.org"],
        ),
    ],
)
@mock.patch("hermeto.core.package_managers.gomod.main.get_config")
def test_get_proxy_for_module(
    mock_config: mock.Mock,
    proxy_url: str,
    has_origin: bool,
    expected_proxies: list[str] | None,
) -> None:
    mock_config.return_value.gomod.proxy_url = proxy_url
    origin = (
        ParsedOrigin(vcs="git", url="https://github.com/org/repo", hash="abc123")
        if has_origin
        else None
    )
    module = ParsedModule(path="github.com/org/repo", version="v1.0.0", origin=origin)

    assert _get_proxy_for_module(module) == expected_proxies


def test_create_packages_from_parsed_data() -> None:
    # modules as they'd be resolved from _create_modules_from_parsed_data
    modules = [
        Module(
            name="github.com/my-org/my-repo",
            version="v1.5.0",
            original_name="github.com/my-org/my-repo",
        ),
        Module(
            name="github.com/my-org/my-repo/child-module",
            version="v1.0.1",
            original_name="github.com/my-org/my-repo/child-module",
        ),
        Module(
            name="github.com/stretchr/testify",
            version="v1.7.1",
            original_name="github.com/stretchr/testify",
        ),
        Module(
            name="github.com/release-engineering/retrodep/v2",
            version="v2.0.0",
            original_name="github.com/containerbuildsystem/retrodep/v2",
        ),
    ]

    parsed_packages = [
        # std pkg
        ParsedPackage(
            import_path="internal/cpu",
            standard=True,
        ),
        # normal pkg
        ParsedPackage(
            import_path="github.com/stretchr/testify/assert",
            module=ParsedModule(path="github.com/stretchr/testify", version="v1.7.1"),
        ),
        # main module package
        ParsedPackage(
            import_path="github.com/my-org/my-repo",
            module=ParsedModule(path="github.com/my-org/my-repo", version="v1.5.0"),
        ),
        # package from a replaced module
        ParsedPackage(
            import_path="github.com/containerbuildsystem/retrodep/v2",
            module=ParsedModule(
                path="github.com/containerbuildsystem/retrodep/v2", version="v2.0.0"
            ),
        ),
        # package from a child module, with module reference missing
        ParsedPackage(
            import_path="github.com/my-org/my-repo/child-module/child-pkg",
        ),
    ]

    expect_packages = [
        StandardPackage(name="internal/cpu"),
        Package(
            relative_path="assert",
            module=Module(
                name="github.com/stretchr/testify",
                version="v1.7.1",
                original_name="github.com/stretchr/testify",
            ),
        ),
        Package(
            relative_path="",
            module=Module(
                name="github.com/my-org/my-repo",
                version="v1.5.0",
                original_name="github.com/my-org/my-repo",
            ),
        ),
        Package(
            relative_path="",
            module=Module(
                name="github.com/release-engineering/retrodep/v2",
                version="v2.0.0",
                original_name="github.com/containerbuildsystem/retrodep/v2",
            ),
        ),
        Package(
            relative_path="child-pkg",
            module=Module(
                name="github.com/my-org/my-repo/child-module",
                version="v1.0.1",
                original_name="github.com/my-org/my-repo/child-module",
            ),
        ),
    ]

    packages = _create_packages_from_parsed_data(modules, parsed_packages)

    assert packages == expect_packages


def test_deduplicate_resolved_modules() -> None:
    # as reported by "go list -deps all"
    package_modules = [
        # local replacement
        ParsedModule(
            path="github.com/my-org/local-replacement",
            version="v1.0.0",
            replace=ParsedModule(path="./local-folder"),
        ),
        # dependency replacement
        ParsedModule(
            path="github.com/my-org/my-dep",
            version="v2.0.0",
            replace=ParsedModule(path="github.com/another-org/another-dep", version="v2.0.1"),
        ),
        # common dependency
        ParsedModule(
            path="github.com/awesome-org/neat-dep",
            version="v2.0.1",
        ),
    ]

    # as reported by "go mod download -json"
    downloaded_modules = [
        # duplicate of dependency replacement
        ParsedModule(
            path="github.com/another-org/another-dep",
            version="v2.0.1",
        ),
        # duplicate of common dependency
        ParsedModule(
            path="github.com/awesome-org/neat-dep",
            version="v2.0.1",
        ),
    ]

    dedup_modules = _deduplicate_resolved_modules(package_modules, downloaded_modules)

    expect_dedup_modules = {
        ParsedModule(
            path="github.com/my-org/local-replacement",
            version="v1.0.0",
            replace=ParsedModule(path="./local-folder"),
        ),
        ParsedModule(
            path="github.com/my-org/my-dep",
            version="v2.0.0",
            replace=ParsedModule(path="github.com/another-org/another-dep", version="v2.0.1"),
        ),
        ParsedModule(
            path="github.com/awesome-org/neat-dep",
            version="v2.0.1",
        ),
    }

    assert set(dedup_modules) == expect_dedup_modules


def test_validate_local_replacements(tmpdir: Path) -> None:
    app_path = RootedPath(tmpdir).join_within_root("subpath")

    modules = [
        ParsedModule(
            path="example.org/foo", version="v1.0.0", replace=ParsedModule(path="./another-foo")
        ),
        ParsedModule(
            path="example.org/foo", version="v1.0.0", replace=ParsedModule(path="../sibling-foo")
        ),
    ]

    _validate_local_modules(modules, app_path)


def test_invalid_local_replacements(tmpdir: Path) -> None:
    app_path = RootedPath(tmpdir)

    modules = [
        ParsedModule(
            path="example.org/foo", version="v1.0.0", replace=ParsedModule(path="../outside-repo")
        ),
    ]

    with pytest.raises(PathOutsideRoot):
        _validate_local_modules(modules, app_path)


class TestGetLocalModuleDir:
    def test_main_module(self, rooted_tmp_path: RootedPath) -> None:
        app_dir = rooted_tmp_path.join_within_root("workspace/app")
        module_dir = rooted_tmp_path.join_within_root("elsewhere/member")
        module = ParsedModule(path="example.com/member", main=True, dir=str(module_dir))

        assert _get_local_module_dir(module, app_dir, None) == module_dir

    def test_local_replacement_uses_go_dir(self, rooted_tmp_path: RootedPath) -> None:
        app_dir = rooted_tmp_path.join_within_root("workspace/app")
        go_work = GoWork(rooted_tmp_path.join_within_root("workspace/go.work"), {})
        replacement_dir = rooted_tmp_path.join_within_root("elsewhere/foo")
        module = ParsedModule(
            path="example.org/foo",
            replace=ParsedModule(path="./foo", dir=str(replacement_dir)),
        )

        assert _get_local_module_dir(module, app_dir, go_work) == replacement_dir

    def test_vendored_local_replacement_in_workspace(self, rooted_tmp_path: RootedPath) -> None:
        app_dir = rooted_tmp_path.join_within_root("workspace/app")
        go_work = GoWork(rooted_tmp_path.join_within_root("workspace/go.work"), {})
        module = ParsedModule(path="example.org/foo", replace=ParsedModule(path="../foo"))

        local_dir = _get_local_module_dir(module, app_dir, go_work)

        assert local_dir == rooted_tmp_path.join_within_root("foo")

    @pytest.mark.parametrize(
        "module",
        [
            pytest.param(
                ParsedModule(path="example.org/foo", version="v1.0.0"),
                id="downloaded-module",
            ),
            pytest.param(
                ParsedModule(
                    path="example.org/foo",
                    version="v1.0.0",
                    replace=ParsedModule(path="example.org/bar", version="v1.2.3"),
                ),
                id="versioned-replacement",
            ),
        ],
    )
    def test_non_local_module(self, module: ParsedModule, rooted_tmp_path: RootedPath) -> None:
        assert _get_local_module_dir(module, rooted_tmp_path, None) is None


@pytest.mark.parametrize(
    "file_content, expect_error_msg",
    [
        ("#invalid-line", "vendor/modules.txt: unexpected format: '#invalid-line'"),
        ("# main-module", "vendor/modules.txt: unexpected module line format: '# main-module'"),
        (
            "github.com/x/package",
            "vendor/modules.txt: package has no parent module: github.com/x/package",
        ),
    ],
)
def test_parse_vendor_unexpected_format(
    file_content: str, expect_error_msg: str, rooted_tmp_path: RootedPath
) -> None:
    vendor = rooted_tmp_path.join_within_root("vendor")
    vendor.path.mkdir()
    vendor.join_within_root("modules.txt").path.write_text(file_content)

    with pytest.raises(UnexpectedFormat, match=expect_error_msg):
        _parse_vendor(rooted_tmp_path)


@pytest.mark.parametrize("subpath", ["", "some/app/"])
@pytest.mark.parametrize(
    "vendor_before, vendor_changes, expect_changed, expect_change_type, expect_changed_path",
    [
        pytest.param({}, {}, False, None, None, id="no_vendoring"),
        pytest.param(
            {"vendor": {"modules.txt": "foo v1.0.0\n"}}, {}, False, None, None, id="no_changes"
        ),
        pytest.param(
            {},
            {"vendor": {"modules.txt": "foo v1.0.0\n"}},
            True,
            DIFF_ADDED,
            "vendor/modules.txt",
            id="modules_txt_added",
        ),
        pytest.param(
            {"vendor": {"modules.txt": "foo v1.0.0\n"}},
            {"vendor": {"modules.txt": "foo v2.0.0\n"}},
            True,
            DIFF_MODIFIED,
            "vendor/modules.txt",
            id="modules_txt_changes",
        ),
        pytest.param(
            {},
            {"vendor": {"some_file": "foo"}},
            True,
            DIFF_ADDED,
            "vendor/some_file",
            id="a_file_was_added",
        ),
        # multiple changes in vendor/
        pytest.param(
            {"vendor": {"some_file": "foo"}},
            {"vendor": {"some_file": "bar", "other_file": "baz"}},
            True,
            DIFF_MODIFIED,
            "vendor/some_file",
            id="multiple_changes",
        ),
        # vendor/ was added but only contains empty dirs => will be ignored
        pytest.param(
            {},
            {"vendor": {"empty_dir": {}}},
            False,
            None,
            None,
            id="vendor_empty_dirs",
        ),
        # change will be tracked even if vendor/ is .gitignore'd
        pytest.param(
            {".gitignore": "vendor/"},
            {"vendor": {"some_file": "foo"}},
            True,
            DIFF_ADDED,
            "vendor/some_file",
            id="file_added_in_gitignored_vendor_dir",
        ),
    ],
)
def test_vendor_changed(
    subpath: str,
    vendor_before: dict[str, Any],
    vendor_changes: dict[str, Any],
    expect_changed: bool,
    expect_change_type: str | None,
    expect_changed_path: str | None,
    rooted_tmp_path_repo: RootedPath,
) -> None:
    """Test _vendor_changed detects modifications, additions, and no-ops in vendor/. directory"""
    repo = git.Repo(rooted_tmp_path_repo)

    app_dir = rooted_tmp_path_repo.join_within_root(subpath)
    os.makedirs(app_dir, exist_ok=True)
    write_file_tree(vendor_before, app_dir)
    # Accessing index is costly
    index = repo.index
    index.add([app_dir.join_within_root(path) for path in vendor_before])
    index.commit("before vendoring", skip_hooks=True)

    write_file_tree(vendor_changes, app_dir, exist_ok=True)

    vendor_change_list = _vendor_change_list(app_dir)

    assert bool(vendor_change_list) == expect_changed

    change_types = {d.change_type for d in vendor_change_list}
    paths = {d.a_path or d.b_path for d in vendor_change_list}

    if expect_changed:
        assert expect_change_type in change_types
        assert f"{subpath}{expect_changed_path}" in paths

    # For multi-file case, verify both changes are returned
    if vendor_changes.get("vendor", {}).get("other_file"):
        assert DIFF_ADDED in change_types
        assert f"{subpath}vendor/other_file" in paths

    # The _vendor_change_list function should reset the `git add` => added files should not be tracked
    assert not repo.git.diff("--diff-filter", DIFF_ADDED)


@pytest.mark.parametrize(
    "GOTELEMETRY, telemetry_disable",
    [
        pytest.param("", False, id="telemetry_not_set"),
        pytest.param("off", False, id="telemetry_disabled"),
        pytest.param("local", True, id="telemetry_enabled"),
    ],
)
@mock.patch("hermeto.core.package_managers.gomod.go.run_cmd")
def test_disable_telemetry(
    mock_run_cmd: mock.Mock,
    GOTELEMETRY: str,
    telemetry_disable: bool,
) -> None:
    mock_run_cmd.side_effect = [GOTELEMETRY, None]

    go = Go()
    cmd = [go.binary, "telemetry", "off"]
    params = {"env": {"GOTOOLCHAIN": "auto"}}
    _disable_telemetry(go, params)

    if not telemetry_disable:
        assert mock_run_cmd.call_count == 1
    else:
        assert mock_run_cmd.call_count == 2
        mock_run_cmd.assert_called_with(cmd, params)

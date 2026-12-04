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
from packageurl import PackageURL

from hermeto.core.constants import Mode
from hermeto.core.errors import (
    FetchError,
    NotAGitRepo,
    UnexpectedFormat,
)
from hermeto.core.models.input import Request
from hermeto.core.models.sbom import (
    PROXY_COMMENT,
    PROXY_REF_TYPE,
    Component,
    ExternalReference,
    Sbom,
)
from hermeto.core.package_managers.gomod.go import (
    Go,
    GoWork,
)
from hermeto.core.package_managers.gomod.main import (
    Module,
    ModuleDict,
    ModuleID,
    ModuleVersionResolver,
    Package,
    ParsedModule,
    ParsedOrigin,
    ParsedPackage,
    StandardPackage,
    _canonicalize_local_modules,
    _create_main_module_from_parsed_data,
    _create_modules_from_parsed_data,
    _create_packages_from_parsed_data,
    _deduplicate_resolved_modules,
    _disable_telemetry,
    _get_proxy_for_module,
    _get_repository_name,
    _parse_go_sum,
    _parse_local_modules,
    _parse_vendor,
    _process_modules_json_stream,
    _resolve_gomod,
    _validate_local_replacements,
    _vendor_change_list,
)
from hermeto.core.rooted_path import PathOutsideRoot, RootedPath
from hermeto.core.scm import GitRepo, RepoID
from hermeto.core.utils import GIT_PRISTINE_ENV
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
    version_resolver = mock.Mock(spec=ModuleVersionResolver)
    go_work = mock.Mock(spec=GoWork)

    app_dir = gomod_request.source_dir

    with pytest.raises(PathOutsideRoot):
        _resolve_gomod(app_dir, gomod_request, tmp_path, version_resolver, Go(), go_work)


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
            (
                {
                    "Path": "github.com/my-org/simple-project",
                    "Main": True,
                    "Dir": "/home/my-projects/simple-project",
                    "GoMod": "/home/my-projects/simple-project/go.mod",
                    "GoVersion": "1.19",
                },
                [],
            ),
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
            (
                {
                    "Path": "github.com/my-org/project-with-workspaces",
                    "Main": True,
                    "Dir": "/home/my-projects/project-with-workspaces",
                    "GoMod": "/home/my-projects/project-with-workspaces/go.mod",
                    "GoVersion": "1.19",
                },
                [
                    {
                        "Path": "github.com/my-org/work",
                        "Main": True,
                        "Dir": "/home/my-projects/project-with-workspaces/work",
                        "GoMod": "/home/my-projects/project-with-workspaces/work/go.mod",
                    },
                    {
                        "Path": "github.com/my-org/space",
                        "Main": True,
                        "Dir": "/home/my-projects/project-with-workspaces/space",
                        "GoMod": "/home/my-projects/project-with-workspaces/space/go.mod",
                    },
                ],
            ),
            id="with_workspaces",
        ),
    ),
)
def test_process_modules_json_stream(
    project_path: str,
    stream: str,
    expected_modules: tuple[ModuleDict, list[ModuleDict]],
) -> None:
    app_dir = RootedPath(project_path)
    result = _process_modules_json_stream(app_dir, stream)

    assert result == expected_modules


@pytest.mark.parametrize("has_workspaces", (False, True))
@mock.patch("hermeto.core.package_managers.gomod.main.ModuleVersionResolver")
@mock.patch("hermeto.core.package_managers.gomod.main.get_repo_id")
@mock.patch("hermeto.core.package_managers.gomod.main.GitRepo", autospec=True)
def test_create_modules_from_parsed_data(
    mock_git_repo: mock.Mock,
    mock_get_repo_id: mock.Mock,
    mock_version_resolver: mock.Mock,
    has_workspaces: bool,
    rooted_tmp_path: RootedPath,
) -> None:
    main_module_dir = rooted_tmp_path.join_within_root("target-module")
    mock_version_resolver.get_golang_version.return_value = "v1.5.0"

    mock_get_repo_id.return_value = None

    go_work = None

    main_module = Module(
        name="github.com/my-org/my-repo/target-module",
        version="v1.5.0",
        original_name="github.com/my-org/my-repo/target-module",
        real_path="github.com/my-org/my-repo/target-module",
        main=True,
        local_replace=False,
    )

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
            real_path="golang.org/a/standard-module",
        ),
        Module(
            name="github.com/another-org/useful-module",
            version="v2.0.0",
            original_name="github.com/a-neat-org/useful-module",
            real_path="github.com/another-org/useful-module",
            missing_hash_in_file=Path("target-module/go.sum"),
        ),
        Module(
            name="github.com/some-org/this-other-module",
            version="v1.5.0",
            original_name="github.com/some-org/this-other-module",
            real_path="github.com/my-org/my-repo/target-module/local-path",
            local_replace=True,
        ),
        Module(
            name="github.com/some-org/yet-another-module",
            version="v1.5.0",
            original_name="github.com/some-org/yet-another-module",
            real_path="github.com/my-org/my-repo/sibling-path",
            local_replace=True,
        ),
    ]

    if has_workspaces:
        go_work = mock.MagicMock(spec=GoWork)
        go_work.__bool__.return_value = True
        go_work_path = rooted_tmp_path.join_within_root("workspace_dir/go.work")
        type(go_work).rooted_path = mock.PropertyMock(return_value=go_work_path)
        expect_modules[1] = Module(
            name="github.com/another-org/useful-module",
            version="v2.0.0",
            original_name="github.com/a-neat-org/useful-module",
            real_path="github.com/another-org/useful-module",
            missing_hash_in_file=Path("workspace_dir/go.work.sum"),
        )

    modules = _create_modules_from_parsed_data(
        main_module,
        main_module_dir,
        parsed_modules,
        modules_in_go_sum,
        mock_version_resolver,
        go_work,
    )

    assert modules == expect_modules


def test_module_to_component() -> None:
    expected_component = Component(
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
    )

    component = Module(
        name="github.com/another-org/nice-repo",
        version="v0.0.1",
        original_name="github.com/my-org/nice-repo",
        real_path="github.com/another-org/nice-repo",
        proxy=["https://goproxy.corp.example.com"],
    ).to_component()

    assert component == expected_component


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
            real_path="github.com/my-org/my-repo",
            main=True,
        ),
        Module(
            name="github.com/my-org/my-repo/child-module",
            version="v1.0.1",
            original_name="github.com/my-org/my-repo/child-module",
            real_path="github.com/my-org/my-repo/child-module",
        ),
        Module(
            name="github.com/stretchr/testify",
            version="v1.7.1",
            original_name="github.com/stretchr/testify",
            real_path="github.com/stretchr/testify",
        ),
        Module(
            name="github.com/release-engineering/retrodep/v2",
            version="v2.0.0",
            original_name="github.com/containerbuildsystem/retrodep/v2",
            real_path="github.com/release-engineering/retrodep/v2",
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
                real_path="github.com/stretchr/testify",
            ),
        ),
        Package(
            relative_path="",
            module=Module(
                name="github.com/my-org/my-repo",
                version="v1.5.0",
                original_name="github.com/my-org/my-repo",
                real_path="github.com/my-org/my-repo",
                main=True,
            ),
        ),
        Package(
            relative_path="",
            module=Module(
                name="github.com/release-engineering/retrodep/v2",
                version="v2.0.0",
                original_name="github.com/containerbuildsystem/retrodep/v2",
                real_path="github.com/release-engineering/retrodep/v2",
            ),
        ),
        Package(
            relative_path="child-pkg",
            module=Module(
                name="github.com/my-org/my-repo/child-module",
                version="v1.0.1",
                original_name="github.com/my-org/my-repo/child-module",
                real_path="github.com/my-org/my-repo/child-module",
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


@pytest.mark.parametrize(
    "module_suffix, ref, expected, subpath",
    (
        # First commit with no tag
        (
            "",
            "78510c591e2be635b010a52a7048b562bad855a3",
            "v0.0.0-20191107200220-78510c591e2b",
            None,
        ),
        # No prior tag at all
        (
            "",
            "5a6e50a1f0e3ce42959d98b3c3a2619cb2516531",
            "v0.0.0-20191107202433-5a6e50a1f0e3",
            None,
        ),
        # Only a non-semver tag (v1)
        (
            "",
            "7911d393ab186f8464884870fcd0213c36ecccaf",
            "v0.0.0-20191107202444-7911d393ab18",
            None,
        ),
        # Directly maps to a semver tag (v1.0.0)
        ("", "d1b74311a7bf590843f3b58bf59ab047a6f771ae", "v1.0.0", None),
        # One commit after a semver tag (v1.0.0)
        (
            "",
            "e92462c73bbaa21540f7385e90cb08749091b66f",
            "v1.0.1-0.20191107202936-e92462c73bba",
            None,
        ),
        # A semver tag (v2.0.0) without the corresponding go.mod bump, which happens after a v1.0.0
        # semver tag
        (
            "",
            "61fe6324077c795fc81b602ee27decdf4a4cf908",
            "v1.0.1-0.20191107202953-61fe6324077c",
            None,
        ),
        # A semver tag (v2.1.0) after the go.mod file was bumped
        ("/v2", "39006a0b5b0654a299cc43f71e0dc1aa50c2bc72", "v2.1.0", None),
        # A pre-release semver tag (v2.2.0-alpha)
        ("/v2", "0b3468852566617379215319c0f4dfe7f5948a8f", "v2.2.0-alpha", None),
        # Two commits after a pre-release semver tag (v2.2.0-alpha)
        (
            "/v2",
            "863073fae6efd5e04bb972a05db0b0706ec8276e",
            "v2.2.0-alpha.0.20191107204050-863073fae6ef",
            None,
        ),
        # Directly maps to a semver non-annotated tag (v2.2.0)
        ("/v2", "709b220511038f443fe1b26ac09c3e6c06c9f7c7", "v2.2.0", None),
        # A non-semver tag (random-tag)
        (
            "/v2",
            "37cea8ddd9e6b6b81c7cfbc3223ce243c078388a",
            "v2.2.1-0.20191107204245-37cea8ddd9e6",
            None,
        ),
        # The go.mod file is bumped but there is no versioned commit
        (
            "/v2",
            "6c7249e8c989852f2a0ee0900378d55d8e1d7fe0",
            "v2.0.0-20191108212303-6c7249e8c989",
            None,
        ),
        # Three semver annotated tags on the same commit
        ("/v2", "a77e08ced4d6ae7d9255a1a2e85bd3a388e61181", "v2.2.5", None),
        # A non-annotated semver tag and an annotated semver tag
        ("/v2", "bf2707576336626c8bbe4955dadf1916225a6a60", "v2.3.3", None),
        # Two non-annotated semver tags
        ("/v2", "729d0e6d60317bae10a71fcfc81af69a0f6c07be", "v2.4.1", None),
        # Two semver tags, with one having the wrong major version and the other with the correct
        # major version
        ("/v2", "3decd63971ed53a5b7ff7b2ca1e75f3915e99cf2", "v2.5.0", None),
        # A semver tag that is incorrectly lower then the preceding semver tag
        ("/v2", "0dd249ad59176fee9b5451c2f91cc859e5ddbf45", "v2.0.1", None),
        # A commit after the incorrect lower semver tag
        (
            "/v2",
            "2883f3ddbbc811b112ff1fe51ba2ee7596ddbf24",
            "v2.5.1-0.20191118190931-2883f3ddbbc8",
            None,
        ),
        # Newest semver tag is applied to a submodule, but the root module is being processed
        (
            "/v2",
            "f3ee3a4a394fb44b055ed5710b8145e6e98c0d55",
            "v2.5.1-0.20211209210936-f3ee3a4a394f",
            None,
        ),
        # Submodule has a semver tag applied to it
        ("/v2", "f3ee3a4a394fb44b055ed5710b8145e6e98c0d55", "v2.5.1", "submodule"),
        # A commit after a submodule tag
        (
            "/v2",
            "cc6c9f554c0982786ff9e077c2b37c178e46828c",
            "v2.5.2-0.20211223131312-cc6c9f554c09",
            "submodule",
        ),
        # A commit with multiple tags in different submodules
        ("/v2", "5401bdd8a8ebfcccd2eea9451d407a5fdae6fc76", "v2.5.3", "submodule"),
        # Malformed semver tag, root module being processed
        ("/v2", "4a481f0bae82adef3ea6eae3d167af6e74499cb2", "v2.6.0", None),
        # Malformed semver tag, submodule being processed
        ("/v2", "4a481f0bae82adef3ea6eae3d167af6e74499cb2", "v2.6.0", "submodule"),
    ),
)
def test_get_golang_version(
    golang_repo_path: Path,
    module_suffix: str,
    ref: str,
    expected: str,
    subpath: str | None,
) -> None:
    module_name = f"github.com/mprahl/test-golang-pseudo-versions{module_suffix}"

    module_dir = RootedPath(golang_repo_path)
    repo = GitRepo(golang_repo_path)
    repo.git.checkout(ref)
    version_resolver = ModuleVersionResolver(repo, repo.commit(ref))

    if subpath:
        module_dir = module_dir.join_within_root(subpath)

    version = version_resolver.get_golang_version(module_name, module_dir)
    assert version == expected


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

    _validate_local_replacements(modules, app_path)


def test_invalid_local_replacements(tmpdir: Path) -> None:
    app_path = RootedPath(tmpdir)

    modules = [
        ParsedModule(
            path="example.org/foo", version="v1.0.0", replace=ParsedModule(path="../outside-repo")
        ),
    ]

    with pytest.raises(PathOutsideRoot):
        _validate_local_replacements(modules, app_path)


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
    "input_url",
    (
        "ssh://github.com/hermetoproject/integration-tests",
        "ssh://username@github.com/hermetoproject/integration-tests",
        "github.com:hermetoproject/integration-tests.git",
        "username@github.com:hermetoproject/integration-tests.git/",
        "https://github.com/hermetoproject/integration-tests",
        "https://github.com/hermetoproject/integration-tests.git",
        "https://github.com/hermetoproject/integration-tests.git/",
    ),
)
@mock.patch("hermeto.core.scm.GitRepo")
def test_get_repository_name(mock_git_repo: Any, input_url: str) -> None:
    expected_url = "github.com/hermetoproject/integration-tests"

    mocked_repo = mock.Mock()
    mocked_repo.remote.return_value.url = input_url
    mocked_repo.head.commit.hexsha = GIT_REF
    mock_git_repo.return_value = mocked_repo

    resolved_url = _get_repository_name(RootedPath("/my-folder/cloned-repo"))

    assert resolved_url == expected_url


@mock.patch("hermeto.core.package_managers.gomod.main.get_repo_id")
@mock.patch("hermeto.core.package_managers.gomod.main.get_config")
def test_get_repository_name_permissive_mode(
    mock_get_config: mock.Mock,
    mock_get_repo_id: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """Test that _get_repository_name returns None in PERMISSIVE mode when not a git repo."""
    mock_get_repo_id.side_effect = NotAGitRepo("Not a git repo", solution="N/A")
    mock_get_config.return_value.mode = Mode.PERMISSIVE

    result = _get_repository_name(rooted_tmp_path)

    assert result is None


@mock.patch("hermeto.core.package_managers.gomod.main.get_repo_id")
@mock.patch("hermeto.core.package_managers.gomod.main.get_config")
def test_get_repository_name_strict_mode_raises_without_git_repo(
    mock_get_config: mock.Mock,
    mock_get_repo_id: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """Test that _get_repository_name re-raises NotAGitRepo in STRICT mode."""
    mock_get_repo_id.side_effect = NotAGitRepo("Not a git repo", solution="N/A")
    mock_get_config.return_value.mode = Mode.STRICT

    with pytest.raises(NotAGitRepo):
        _get_repository_name(rooted_tmp_path)


@mock.patch("hermeto.core.package_managers.gomod.main.get_repo_id")
@mock.patch("hermeto.core.package_managers.gomod.main.get_config")
def test_get_repository_name_permissive_mode_with_git_repo(
    mock_get_config: mock.Mock,
    mock_get_repo_id: mock.Mock,
    rooted_tmp_path_repo: RootedPath,
) -> None:
    """Test that _get_repository_name returns repo name in PERMISSIVE mode when git repo is available."""
    repo = git.Repo(rooted_tmp_path_repo)
    repo.create_remote("origin", "https://github.com/org/repo.git")

    repo_id = RepoID("https://github.com/org/repo.git", repo.head.commit.hexsha)
    mock_get_repo_id.return_value = repo_id
    mock_get_config.return_value.mode = Mode.PERMISSIVE

    result = _get_repository_name(rooted_tmp_path_repo)

    assert result == "github.com/org/repo"


def test_create_main_module_from_parsed_data_repo_name_none(
    rooted_tmp_path: RootedPath,
) -> None:
    """PERMISSIVE mode without a git repo: resolved_path falls back to the module path."""
    parsed_main_module = ParsedModule(path="example.com/org/myapp", version="v1.2.3")
    main_module_dir = rooted_tmp_path  # subpath_from_root == "."

    module = _create_main_module_from_parsed_data(
        main_module_dir=main_module_dir,
        repo_name=None,
        parsed_main_module=parsed_main_module,
    )

    assert module.real_path == "example.com/org/myapp"
    assert module.name == "example.com/org/myapp"
    assert module.version == "v1.2.3"


@pytest.fixture
def repo_remote_with_tag(rooted_tmp_path: RootedPath) -> tuple[RootedPath, RootedPath]:
    """
    Return the Paths to two Repos, with the first configured as the remote of the second.

    There are different git tags applied to the first and second commits of the README file
    """
    local_repo_path = rooted_tmp_path.join_within_root("local")
    remote_repo_path = rooted_tmp_path.join_within_root("remote")
    readme_file_path = remote_repo_path.join_within_root("README.md")

    local_repo_path.path.mkdir()
    remote_repo_path.path.mkdir()
    remote_repo = git.Repo.init(remote_repo_path)

    with open(readme_file_path, "wb"):
        pass
    remote_repo.index.add([readme_file_path])
    initial_commit = remote_repo.index.commit("Add README")

    with open(readme_file_path, "w") as f:
        f.write("This is a README")
    remote_repo.index.add([readme_file_path])
    remote_repo.index.commit("Update README")

    git.Repo.clone_from(remote_repo_path, local_repo_path)

    remote_repo.create_tag("v1.0.0", ref=initial_commit, env=GIT_PRISTINE_ENV)
    remote_repo.create_tag("v2.0.0", env=GIT_PRISTINE_ENV)

    return remote_repo_path, local_repo_path


def test_fetch_tags(repo_remote_with_tag: tuple[RootedPath, RootedPath]) -> None:
    _, local_repo_path = repo_remote_with_tag
    assert git.Repo(local_repo_path).tags == []
    version_resolver = ModuleVersionResolver.from_repo_path(local_repo_path)
    assert version_resolver._commit_tags == ["v2.0.0"]
    assert version_resolver._all_tags == ["v1.0.0", "v2.0.0"]


def test_fetch_tags_fail(repo_remote_with_tag: tuple[RootedPath, RootedPath]) -> None:
    # The remote_repo itself has no remote configured, so will fail when fetching tags
    remote_repo_path, _ = repo_remote_with_tag
    with pytest.raises(FetchError):
        ModuleVersionResolver.from_repo_path(remote_repo_path)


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


@pytest.fixture
def main_module_with_fork_origin() -> Module:
    """Main module where git origin differs from go.mod path (fork scenario)."""
    return Module(
        name="github.com/release-engineering/retrodep/v2",
        version="v2.0.0",
        original_name="github.com/release-engineering/retrodep/v2",
        real_path="git.example.invalid/hermeto-tests/scenario",
        main=True,
        repo_id=RepoID("git.example.invalid/hermeto-tests/scenario", "abc123"),
    )


class TestPurlUsesModulePath:
    """PURL name must come from go.mod, not git origin URL."""

    def test_main_module_purl(self, main_module_with_fork_origin: Module) -> None:
        purl = main_module_with_fork_origin.purl
        name_part = purl.split("?")[0]
        assert name_part == "pkg:golang/github.com/release-engineering/retrodep/v2@v2.0.0"
        assert "type=module" in purl
        assert "vcs_url=" in purl

    def test_package_purl(self, main_module_with_fork_origin: Module) -> None:
        package = Package(relative_path="cmd/retrodep", module=main_module_with_fork_origin)
        purl = package.purl
        name_part = purl.split("?")[0]
        assert (
            name_part == "pkg:golang/github.com/release-engineering/retrodep/v2/cmd/retrodep@v2.0.0"
        )
        assert "type=package" in purl

    def test_local_replacement_unaffected(self) -> None:
        """Regression: local replacement PURLs must still use real_path."""
        local_module = Module(
            name="github.com/some-org/replaced-dep",
            version="v1.0.0",
            original_name="github.com/some-org/replaced-dep",
            real_path="git.example.invalid/hermeto-tests/scenario/vendor/replaced-dep",
            local_replace=True,
            repo_id=RepoID("git.example.invalid/hermeto-tests/scenario", "abc123"),
        )
        purl = local_module.purl
        name_part = purl.split("?")[0]
        assert (
            name_part
            == "pkg:golang/git.example.invalid/hermeto-tests/scenario/vendor/replaced-dep@v1.0.0"
        )
        assert "some-org" not in name_part


@pytest.mark.parametrize("main_first", [True, False])
def test_main_module_and_local_reference_share_purls(
    main_module_with_fork_origin: Module, main_first: bool
) -> None:
    main_module = main_module_with_fork_origin
    local_reference = main_module._replace(
        name="example.com/local-alias/v2",
        original_name="example.com/local-alias/v2",
        main=False,
        local_replace=True,
    )
    modules = [main_module, local_reference] if main_first else [local_reference, main_module]
    main_modules = {(main_module.real_path, main_module.version, main_module.repo_id): main_module}

    canonical_modules = _canonicalize_local_modules(modules, main_modules)
    packages = _create_packages_from_parsed_data(
        canonical_modules,
        [
            ParsedPackage(
                import_path=f"{module.original_name}/utils",
                module=ParsedModule(path=module.original_name),
            )
            for module in modules
        ],
    )
    sbom = Sbom(
        components=[module.to_component() for module in canonical_modules]
        + [package.to_component() for package in packages]
    )

    assert len(sbom.components) == 2
    assert {component.purl for component in sbom.components} == {
        main_module.purl,
        Package("utils", main_module).purl,
    }


@pytest.mark.parametrize(
    "include_main_module, changes",
    [
        pytest.param(False, {}, id="dependency-only"),
        pytest.param(True, {"real_path": "example.com/other-module"}, id="different-path"),
        pytest.param(True, {"version": "v2.0.1"}, id="different-version"),
        pytest.param(
            True,
            {"repo_id": RepoID("https://example.com/other.git", "abc123")},
            id="different-origin",
        ),
        pytest.param(
            True,
            {"repo_id": RepoID("git.example.invalid/hermeto-tests/scenario", "def456")},
            id="different-revision",
        ),
        pytest.param(True, {"repo_id": None}, id="missing-provenance"),
        pytest.param(True, {"local_replace": False}, id="not-local"),
    ],
)
def test_unrelated_module_keeps_its_purl(
    main_module_with_fork_origin: Module, include_main_module: bool, changes: dict[str, Any]
) -> None:
    main_module = main_module_with_fork_origin
    local_reference = main_module._replace(main=False, local_replace=True)._replace(**changes)
    main_modules = (
        {(main_module.real_path, main_module.version, main_module.repo_id): main_module}
        if include_main_module
        else {}
    )

    [result] = _canonicalize_local_modules([local_reference], main_modules)

    assert result.purl == local_reference.purl
    assert Package("utils", result).purl == Package("utils", local_reference).purl


def test_same_named_main_modules_keep_distinct_purls(rooted_tmp_path_repo: RootedPath) -> None:
    repo = GitRepo(rooted_tmp_path_repo)
    with repo:
        repo.create_remote("origin", "https://example.com/repo.git")
        for directory in ("a", "b"):
            write_file_tree(
                {directory: {"go.mod": "module example.com/lib\n", "lib.go": f"// {directory}\n"}},
                rooted_tmp_path_repo.path,
            )
        repo.index.add(["a", "b"])
        repo.index.commit("Add different modules with the same name")
        resolver = ModuleVersionResolver(repo, repo.head.commit)

        modules = []
        for directory in ("a", "b"):
            module_dir = rooted_tmp_path_repo.join_within_root(directory)
            version = resolver.get_golang_version("example.com/lib", module_dir)
            modules.append(
                _create_main_module_from_parsed_data(
                    module_dir,
                    "example.com/repo",
                    ParsedModule(path="example.com/lib", version=version),
                )
            )

        assert modules[0].version == modules[1].version
        sbom = Sbom(
            components=[module.to_component() for module in modules]
            + [Package("utils", module).to_component() for module in modules]
        )
        assert len(sbom.components) == 4
        assert {
            PackageURL.from_string(component.purl).subpath for component in sbom.components
        } == {
            "a",
            "b",
        }


@pytest.mark.parametrize("reverse_order", [False, True])
def test_workspace_references_use_the_target_source(
    rooted_tmp_path_repo: RootedPath, reverse_order: bool
) -> None:
    repo = GitRepo(rooted_tmp_path_repo)
    with repo:
        repo.create_remote("origin", "https://example.com/repo.git")
        names = {
            "hello": "example.com/hello",
            "hi/hiii": "example.com/target",
            "hello/hi/hiii": "example.com/unrelated",
        }
        for directory, name in names.items():
            module_dir = rooted_tmp_path_repo.join_within_root(directory)
            module_dir.mkdir(parents=True, exist_ok=True)
            module_dir.join_within_root("go.mod").write_text(f"module {name}\n")
        resolver = ModuleVersionResolver(repo, repo.head.commit)
        go_work = GoWork(
            rooted_tmp_path_repo.join_within_root("go.work"),
            {"use": [{"disk_path": f"./{directory}"} for directory in names]},
        )
        go = mock.Mock(
            return_value="\n".join(
                json.dumps({"Path": name, "Dir": str(rooted_tmp_path_repo.path / directory)})
                for directory, name in names.items()
            )
        )
        main_modules = {}
        project_modules = []
        for directory in reversed(names) if reverse_order else names:
            module_dir = rooted_tmp_path_repo.join_within_root(directory)
            parsed_main, parsed_workspace = _parse_local_modules(
                go_work, go, {}, module_dir, resolver
            )
            main_module = _create_main_module_from_parsed_data(
                module_dir, "example.com/repo", parsed_main
            )
            main_modules[(main_module.real_path, main_module.version, main_module.repo_id)] = (
                main_module
            )
            project_modules.append(
                [main_module]
                + _create_modules_from_parsed_data(
                    main_module, module_dir, parsed_workspace, frozenset(), resolver, go_work
                )
            )

        canonical_projects = [
            _canonicalize_local_modules(modules, main_modules) for modules in project_modules
        ]
        components = [module.to_component() for modules in canonical_projects for module in modules]
        for modules in canonical_projects:
            packages = _create_packages_from_parsed_data(
                modules,
                [ParsedPackage(import_path=module.original_name) for module in modules],
            )
            assert {module.name for module in modules} == set(names.values())
            assert {package.name for package in packages} == set(names.values())
            components.extend(package.to_component() for package in packages)

        sbom = Sbom(components=components)
        assert len(sbom.components) == 6
        assert {
            PackageURL.from_string(component.purl).subpath for component in sbom.components
        } == set(names)


def test_symlinked_local_reference_matches_requested_module(
    rooted_tmp_path_repo: RootedPath,
) -> None:
    repo = GitRepo(rooted_tmp_path_repo)
    with repo:
        repo.create_remote("origin", "https://example.com/repo.git")
        write_file_tree({"app": {}, "deps": {"lib": {}}}, rooted_tmp_path_repo.path)
        (rooted_tmp_path_repo.path / "app/alias").symlink_to(
            "../deps/lib", target_is_directory=True
        )
        importer_dir = rooted_tmp_path_repo.join_within_root("app")
        target_dir = rooted_tmp_path_repo.join_within_root("deps/lib")
        resolver = ModuleVersionResolver(repo, repo.head.commit)
        importer = _create_main_module_from_parsed_data(
            importer_dir, "example.com/repo", ParsedModule(path="example.com/app", version="v1.0.0")
        )
        target = _create_main_module_from_parsed_data(
            target_dir,
            "example.com/repo",
            ParsedModule(
                path="example.com/lib",
                version=resolver.get_golang_version("example.com/lib", target_dir),
            ),
        )
        [local] = _create_modules_from_parsed_data(
            importer,
            importer_dir,
            [ParsedModule(path="example.com/alias", replace=ParsedModule(path="./alias"))],
            frozenset(),
            resolver,
            None,
        )

        [canonical] = _canonicalize_local_modules(
            [local], {(target.real_path, target.version, target.repo_id): target}
        )
        assert canonical.purl == target.purl
        assert Package("utils", canonical).purl == Package("utils", target).purl
        assert PackageURL.from_string(canonical.purl).subpath == "deps/lib"


def test_local_replacement_uses_go_directory(rooted_tmp_path_repo: RootedPath) -> None:
    repo = GitRepo(rooted_tmp_path_repo)
    with repo:
        repo.create_remote("origin", "https://example.com/repo.git")
        write_file_tree({"app": {}, "dep": {}}, rooted_tmp_path_repo.path)
        importer_dir = rooted_tmp_path_repo.join_within_root("app")
        target_dir = rooted_tmp_path_repo.join_within_root("dep")
        resolver = ModuleVersionResolver(repo, repo.head.commit)
        importer = _create_main_module_from_parsed_data(
            importer_dir, "example.com/repo", ParsedModule(path="example.com/app", version="v1.0.0")
        )
        target = _create_main_module_from_parsed_data(
            target_dir,
            "example.com/repo",
            ParsedModule(
                path="example.com/dep",
                version=resolver.get_golang_version("example.com/dep", target_dir),
            ),
        )
        # This replacement is declared in go.work above app, rather than in app/go.mod.
        parsed = ParsedModule.model_validate(
            {"Path": "example.com/dep", "Replace": {"Path": "./dep", "Dir": str(target_dir)}}
        )
        _validate_local_replacements([parsed], importer_dir)
        [local] = _create_modules_from_parsed_data(
            importer, importer_dir, [parsed], frozenset(), resolver, None
        )

        [canonical] = _canonicalize_local_modules(
            [local], {(target.real_path, target.version, target.repo_id): target}
        )
        assert canonical.purl == target.purl
        assert Package("utils", canonical).purl == Package("utils", target).purl


@pytest.mark.parametrize("directory", ["submodule", "submodule/lib"])
def test_local_reference_uses_submodule_provenance(
    repo_with_submodule: git.Repo, directory: str
) -> None:
    repo = GitRepo(repo_with_submodule.working_dir)
    repo.create_remote("origin", "https://example.com/parent.git")
    submodule_repo = repo.submodule("submodule").module()
    submodule_repo.remote().set_url("https://example.com/child.git")
    source_dir = RootedPath(repo.working_dir)
    target_dir = source_dir.join_within_root(directory)
    target_dir.mkdir(exist_ok=True)
    resolver = ModuleVersionResolver(repo, repo.head.commit)
    importer = _create_main_module_from_parsed_data(
        source_dir, "example.com/parent", ParsedModule(path="example.com/app", version="v1.0.0")
    )
    target = _create_main_module_from_parsed_data(
        target_dir,
        "example.com/parent",
        ParsedModule(
            path="example.com/lib",
            version=resolver.get_golang_version("example.com/lib", target_dir),
        ),
    )
    [local] = _create_modules_from_parsed_data(
        importer,
        source_dir,
        [ParsedModule(path="example.com/lib", replace=ParsedModule(path=f"./{directory}"))],
        frozenset(),
        resolver,
        None,
    )

    assert local.repo_id == RepoID(
        "https://example.com/child.git", submodule_repo.head.commit.hexsha
    )
    [canonical] = _canonicalize_local_modules(
        [local], {(target.real_path, target.version, target.repo_id): target}
    )
    assert canonical.purl == target.purl
    assert Package("utils", canonical).purl == Package("utils", target).purl
    expected_subpath = "lib" if directory.endswith("/lib") else None
    assert PackageURL.from_string(canonical.purl).subpath == expected_subpath
    submodule_repo.close()
    repo.close()

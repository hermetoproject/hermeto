# SPDX-License-Identifier: GPL-3.0-only
import json
import re
import zipfile
from pathlib import Path
from subprocess import CalledProcessError
from typing import Any, NamedTuple
from unittest import mock
from urllib.parse import quote

import pytest
from semver import Version

from hermeto.core.constants import Mode
from hermeto.core.errors import (
    NotAGitRepo,
    PackageRejected,
    UnsupportedFeature,
)
from hermeto.core.models.property_semantics import PropertySet
from hermeto.core.models.sbom import Component, Patch, PatchDiff, Pedigree
from hermeto.core.package_managers.javascript.yarn.locators import (
    Locator,
    NpmLocator,
    PatchLocator,
    WorkspaceLocator,
    parse_locator,
)
from hermeto.core.package_managers.javascript.yarn.project import PackageJson, Project, YarnRc
from hermeto.core.package_managers.javascript.yarn.resolver import (
    Package,
    _ComponentResolver,
    _ResolvedPackage,
    create_components,
    resolve_packages,
)
from hermeto.core.package_managers.javascript.yarn_toolchain import Yarn
from hermeto.core.rooted_path import RootedPath
from hermeto.core.scm import RepoID

MOCK_REPO_ID = RepoID("https://github.com/org/project.git", "fffffff")
MOCK_REPO_VCS_URL = quote("git+https://github.com/org/project.git@fffffff", safe="://")
MOCK_YARN_BIN = Path("/cache/yarn/4.6.0/yarn.js")


def mock_yarn_info_output(yarn_info_outputs: list[dict[str, Any]]) -> str:
    yarn_info_string_output = "\n".join(
        json.dumps(obj, separators=(",", ":")) for obj in yarn_info_outputs
    )
    return yarn_info_string_output + "\n"


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_resolve_packages_unsupported_resolver(
    mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    """Unsupported resolver errors are raised as UnsupportedFeature for all packages."""
    mock_run_cmd.side_effect = CalledProcessError(
        1,
        ["node", str(MOCK_YARN_BIN), "info"],
        output="foo@exec:./gen.js: isn't supported by any available resolver",
    )

    with pytest.raises(UnsupportedFeature):
        project = mock_project(rooted_tmp_path)
        project.yarn = Yarn(MOCK_YARN_BIN, install_dir=MOCK_YARN_BIN.parent)
        resolve_packages(project)


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_validate_unsupported_locators(
    mock_run_cmd: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    unsupported_outputs = [
        {
            "value": "is-positive@git@github.com:kevva/is-positive.git#commit=97edff6f525f192a3f83cea1944765f769ae2678",
            "children": {
                "Version": "1.0.0",
                "Cache": {
                    "Checksum": "8/3ed9ea417c75a1999925159e67cf04bf2d522967692a55321559ef2b353fa690167b7bc40e989e4ee35e36d095f007f2d0c53faeb55f14d07ec3ece34faba206",
                    "Path": "{repo_dir}/.yarn/cache/ccto-wo-deps-git@github.com-e0fce8c89c-3ed9ea417c.zip",
                    "Size": 638,
                },
            },
        },
        {
            "value": "is-positive@patch:is-positive@git@github.com%3Akevva/is-positive.git%23commit=97edff6f525f192a3f83cea1944765f769ae2678#./.yarn/patches/is-positive-git@github.com-e0fce8c89c.patch::version=3.1.0&hash=51a91f&locator=berryscary%40workspace%3A.",
            "children": {
                "Version": "1.0.0",
                "Cache": {
                    "Checksum": "8/98355f046f66b70b4ae4aec87fb20c83eb635a7138b5bb25dcbfa567ae4fcc4240ff1178de2f985776ab6cea1f55af8e085d798f5077b8a8b5bb5cb5278293d4",
                    "Path": "{repo_dir}/.yarn/cache/ccto-wo-deps-patch-c3567b709f-98355f046f.zip",
                    "Size": 647,
                },
            },
        },
        {
            "value": "holy-hand-grenade@exec:./generate-holy-hand-grenade.js#./generate-holy-hand-grenade.js::hash=3b5cbd&locator=berryscary%40workspace%3A.",
            "children": {
                "Version": "1.0.0",
                "Cache": {
                    "Checksum": "8/6053ad5dc79d8fedfdc528e1bf75e3f4a1a4558a8184f55589e1e54ab8819f5111ffc1812333906cfcfa05fdd3e81d9b65191d1a093066f3a3f479a61c626be9",
                    "Path": "{repo_dir}/.yarn/cache/holy-hand-grenade-exec-e88e9eb6dd-6053ad5dc7.zip",
                    "Size": 883,
                },
            },
        },
    ]
    yarn_info_output = mock_yarn_info_output(unsupported_outputs)
    mock_run_cmd.return_value = yarn_info_output

    with pytest.raises(UnsupportedFeature):
        project = mock_project(rooted_tmp_path)
        project.yarn = Yarn(MOCK_YARN_BIN, install_dir=MOCK_YARN_BIN.parent)
        resolve_packages(project)


class MockedPackage(NamedTuple):
    package: Package
    is_hardlink: bool
    packjson_path: str | None = None
    packjson_content: str | None = None

    def resolve_cache_path(self, root_dir: RootedPath) -> "MockedPackage":
        cache_path = self.package.cache_path
        if cache_path:
            cache_path = root_dir.join_within_root(cache_path).path.as_posix()
        package = Package(
            raw_locator=self.package.raw_locator,
            version=self.package.version,
            checksum=self.package.checksum,
            cache_path=cache_path,
        )
        return MockedPackage(package, self.is_hardlink, self.packjson_path, self.packjson_content)


def mock_package_json(
    mocked_package: MockedPackage,
    project_dir: RootedPath,
) -> None:
    package, is_hardlink, packjson_path, packjson_content = mocked_package

    if is_hardlink:
        if not package.cache_path:
            assert not (packjson_path or packjson_content), (
                f"cache_path=None, is_hardlink=True => can't mock package.json: {package.raw_locator}"
            )
            return

        zipfile_path = Path(package.cache_path)
        zipfile_path.parent.mkdir(exist_ok=True, parents=True)

        # create zip file if the package has a cache_path
        with zipfile.ZipFile(zipfile_path, "w") as zf:
            # write package.json if it should exist
            if packjson_path and packjson_content:
                zf.writestr(packjson_path, packjson_content)

    elif packjson_path and packjson_content:
        # write package.json (if it should exist) directly to project dir
        path = project_dir.join_within_root(packjson_path).path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(packjson_content)


def mock_project(project_dir: RootedPath) -> Project:
    project = Project(
        project_dir,
        YarnRc(project_dir.join_within_root(".yarnrc.yml"), {}),
        PackageJson(project_dir.path.joinpath("package.json"), {}),
    )
    project.yarn = mock.Mock(spec=Yarn, version=Version(4, 6, 0))
    return project


@mock.patch("hermeto.core.package_managers.general.get_repo_id")
@pytest.mark.parametrize(
    "mocked_package, expect_component, expect_logs",
    [
        # Scoped npm package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="@isaacs/cliui@npm:8.0.2",
                    version="8.0.2",
                    checksum="4a473b9b32a7d4d3cfb7a614226e555091ff0c5a29a1734c28c72a182c2f6699b26fc6b5c2131dfd841e86b185aea714c72201d7c98c2fba5f17709333a67aeb",
                    # we don't need the cache archive to resolve an npm dependency
                    cache_path=None,
                ),
                is_hardlink=True,
            ),
            Component(
                name="@isaacs/cliui",
                version="8.0.2",
                purl=f"pkg:npm/{quote('@isaacs')}/cliui@8.0.2",
            ),
            [],
            id="scoped_npm_package",
        ),
        # Unscoped npm package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="abbrev@npm:1.1.1",
                    version="1.1.1",
                    checksum="a4a97ec07d7ea112c517036882b2ac22f3109b7b19077dc656316d07d308438aac28e4d9746dc4d84bf6b1e75b4a7b0a5f3cb30592419f128ca9a8cee3bcfa17",
                    cache_path=None,
                ),
                is_hardlink=True,
            ),
            Component(
                name="abbrev",
                version="1.1.1",
                purl="pkg:npm/abbrev@1.1.1",
            ),
            [],
            id="unscoped_npm_package",
        ),
        # Workspace
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="armaments@workspace:./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
                packjson_path="book/armaments/package.json",
                packjson_content=json.dumps({"name": "armaments", "version": "42.0.0"}),
            ),
            Component(
                name="armaments",
                version="42.0.0",
                purl=f"pkg:npm/armaments@42.0.0?vcs_url={MOCK_REPO_VCS_URL}#book/armaments",
            ),
            [
                "armaments@workspace:./book/armaments: reading package version from book/armaments/package.json"
            ],
            id="workspace_package",
        ),
        # Portal package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="antioch@portal:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
                # {path_to_workspace}/{path_to_portal}/package.json
                packjson_path="book/armaments/holy-hand-grenade/package.json",
                packjson_content=json.dumps(
                    {"name": "@antioch/holy-hand-grenade", "version": "1.2.5-threesir"}
                ),
            ),
            Component(
                name="@antioch/holy-hand-grenade",
                version="1.2.5-threesir",
                purl=f"pkg:npm/{quote('@antioch')}/holy-hand-grenade@1.2.5-threesir?vcs_url={MOCK_REPO_VCS_URL}#book/armaments/holy-hand-grenade",
            ),
            [
                (
                    "antioch@portal:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments: "
                    "reading package name and version from book/armaments/holy-hand-grenade/package.json"
                )
            ],
            id="portal_package",
        ),
        # Same as above, but as a Link package
        # Link packages don't need package.json, but if they have one, let's take it into account
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="antioch@link:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
                packjson_path="book/armaments/holy-hand-grenade/package.json",
                packjson_content=json.dumps(
                    {"name": "@antioch/holy-hand-grenade", "version": "1.2.5-threesir"}
                ),
            ),
            Component(
                name="@antioch/holy-hand-grenade",
                version="1.2.5-threesir",
                purl=f"pkg:npm/{quote('@antioch')}/holy-hand-grenade@1.2.5-threesir?vcs_url={MOCK_REPO_VCS_URL}#book/armaments/holy-hand-grenade",
            ),
            [
                (
                    "antioch@link:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments: "
                    "reading package name and version from book/armaments/holy-hand-grenade/package.json"
                )
            ],
            id="link_package_that_happens_to_have_package_json",
        ),
        # A more typical Link package, with no package.json
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="antioch@link:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
            ),
            Component(
                name="antioch",
                version=None,
                purl=f"pkg:npm/antioch?vcs_url={MOCK_REPO_VCS_URL}#book/armaments/holy-hand-grenade",
            ),
            [],
            id="link_package",
        ),
        # File package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.",
                    version="4.0.0",
                    checksum="d67629c87783bc1138a64f6495439b40f568424a05e068c341b4fc330745e8ba6e7f93536549883054c1da58761f0ce6ab039a233014b38240304d3c45f85ac6",
                    cache_path="cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip",
                ),
                is_hardlink=True,
                packjson_path="node_modules/strip-ansi-tarball/package.json",
                packjson_content=json.dumps({"name": "strip-ansi"}),
            ),
            Component(
                name="strip-ansi",
                version="4.0.0",
                purl=f"pkg:npm/strip-ansi@4.0.0?vcs_url={MOCK_REPO_VCS_URL}#external-packages/strip-ansi-4.0.0.tgz",
            ),
            [
                (
                    "strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.: "
                    "reading package name from cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip"
                ),
            ],
            id="file_package",
        ),
        # File package in parent directory
        # `purl` should be the same as above since the subpath is normalized
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="strip-ansi-tarball@file:../../external-packages/strip-ansi-4.0.0.tgz::locator=the-answer%40workspace%3Apackages%2Fthe-answer",
                    version="4.0.0",
                    checksum="d67629c87783bc1138a64f6495439b40f568424a05e068c341b4fc330745e8ba6e7f93536549883054c1da58761f0ce6ab039a233014b38240304d3c45f85ac6",
                    cache_path="cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip",
                ),
                is_hardlink=True,
                packjson_path="node_modules/strip-ansi-tarball/package.json",
                packjson_content=json.dumps({"name": "strip-ansi"}),
            ),
            Component(
                name="strip-ansi",
                version="4.0.0",
                purl=f"pkg:npm/strip-ansi@4.0.0?vcs_url={MOCK_REPO_VCS_URL}#external-packages/strip-ansi-4.0.0.tgz",
            ),
            [
                (
                    "strip-ansi-tarball@file:../../external-packages/strip-ansi-4.0.0.tgz::locator=the-answer%40workspace%3Apackages%2Fthe-answer: "
                    "reading package name from cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip"
                ),
            ],
            id="file_package_parent_dir",
        ),
        # Https package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="@hermeto/c2-wo-deps-2@https://bitbucket.org/example-org/example-repo-second/get/09992d418fc44a2895b7a9ff27c4e32d6f74a982.tar.gz",
                    version="2.0.0",
                    checksum="b194fd1f4a79472a332fec936818d1713a222157e845a8d466a239fdc950130a7ad9b77c212d69d2947c07bce0c911446496ff47dec5a73b4368f0a9c9432b1d",
                    cache_path="cache/directory/c2-wo-deps-2-https-4261b189d8-b194fd1f4a.zip",
                ),
                is_hardlink=True,
                packjson_path="node_modules/@hermeto/c2-wo-deps-2/package.json",
                packjson_content=json.dumps({"name": "bitbucket-example-repo-second"}),
            ),
            Component(
                name="bitbucket-example-repo-second",
                version="2.0.0",
                purl=(
                    "pkg:npm/bitbucket-example-repo-second@2.0.0"
                    "?checksum=sha512:b194fd1f4a79472a332fec936818d1713a222157e845a8d466a239fdc950130a7ad9b77c212d69d2947c07bce0c911446496ff47dec5a73b4368f0a9c9432b1d"
                    "&download_url=https://bitbucket.org/example-org/example-repo-second/get/09992d418fc44a2895b7a9ff27c4e32d6f74a982.tar.gz"
                ),
            ),
            [
                (
                    "@hermeto/c2-wo-deps-2@https://bitbucket.org/example-org/example-repo-second/get/09992d418fc44a2895b7a9ff27c4e32d6f74a982.tar.gz: "
                    "reading package name from cache/directory/c2-wo-deps-2-https-4261b189d8-b194fd1f4a.zip"
                ),
            ],
            id="https_package",
        ),
    ],
)
def test_create_components_single_package(
    mock_get_repo_id: mock.Mock,
    mocked_package: MockedPackage,
    expect_component: Component,
    expect_logs: list[str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_get_repo_id.return_value = MOCK_REPO_ID

    project_dir = RootedPath(tmp_path / "project")
    output_dir = RootedPath(tmp_path / "output")

    mocked_package = mocked_package.resolve_cache_path(output_dir)
    mock_package_json(mocked_package, project_dir)

    components = create_components(
        [mocked_package.package], [mocked_package.package], mock_project(project_dir), output_dir
    )

    assert len(components) == 1
    assert components[0] == expect_component
    assert caplog.messages == expect_logs


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
def test_create_components_marks_dev_dependencies(
    mock_get_repo_id: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    """Dev dependencies (packages not in prod_packages) are marked with npm_development property."""
    mock_get_repo_id.return_value = MOCK_REPO_ID
    project_dir = rooted_tmp_path.join_within_root("project")
    output_dir = rooted_tmp_path.join_within_root("output")

    mocked_prod_package = MockedPackage(
        Package(
            raw_locator="foo@npm:1.0.0",
            version="1.0.0",
            checksum="a4a97ec07d7ea112c517036882b2ac22f3109b7b19077dc656316d07d308438aac28e4d9746dc4d84bf6b1e75b4a7b0a5f3cb30592419f128ca9a8cee3bcfa17",
            cache_path=str(output_dir.join_within_root(".yarn/cache/foo-npm-1.0.0-a4a97ec07d.zip")),
        ),
        is_hardlink=True,
    )

    mocked_dev_package = MockedPackage(
        Package(
            raw_locator="bar@npm:2.0.0",
            version="2.0.0",
            checksum="f1e2d3c4b5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b1c2",
            cache_path=str(output_dir.join_within_root(".yarn/cache/bar-npm-2.0.0-f1e2d3c4b5.zip")),
        ),
        is_hardlink=True,
    )

    resolved_prod_pkg = mocked_prod_package.resolve_cache_path(output_dir)
    resolved_dev_pkg = mocked_dev_package.resolve_cache_path(output_dir)

    mock_package_json(resolved_prod_pkg, project_dir)
    mock_package_json(resolved_dev_pkg, project_dir)

    all_components = create_components(
        packages=[mocked_prod_package.package, mocked_dev_package.package],
        prod_packages=[resolved_prod_pkg.package],
        project=mock_project(project_dir),
        output_dir=output_dir,
    )

    assert len(all_components) == 2

    dev_components = [
        c for c in all_components if PropertySet.from_properties(c.properties).npm_development
    ]
    assert len(dev_components) == 1
    assert dev_components[0].name == "bar"


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
@mock.patch("hermeto.core.package_managers.general.get_repo_id")
def test_create_components_patched_packages(
    mock_get_repo_id_general: mock.Mock,
    mock_get_repo_id_resolver: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    mock_get_repo_id_general.return_value = MOCK_REPO_ID
    mock_get_repo_id_resolver.return_value = MOCK_REPO_ID
    project_dir = rooted_tmp_path

    mocked_packages = [
        MockedPackage(
            Package(
                raw_locator="fsevents@npm:2.3.2",
                version="2.3.2",
                checksum="97ade64e75091afee5265e6956cb72ba34db7819b4c3e94c431d4be2b19b8bb7a2d4116da417950c3425f17c8fe693d25e20212cac583ac1521ad066b77ae31f",
                cache_path=project_dir.join_within_root(
                    ".yarn/cache/fsevents-npm-2.3.2-a881d6ac9f-97ade64e75.zip"
                ).path.as_posix(),
            ),
            is_hardlink=True,
        ),
        MockedPackage(
            Package(
                raw_locator="fsevents@patch:fsevents@npm%3A2.3.2#./my-patches/fsevents.patch::version=2.3.2&hash=cf0bf0&locator=berryscary%40workspace%3A.",
                version="2.3.2",
                checksum="f73215b04b52395389a612af4d30f7f412752cdfba1580c9e32c7ec259e448b57b464a4d0474427d6142f5ed9a6260fc1841d61834caf44706d77874fba6f17f",
                cache_path=project_dir.join_within_root(
                    ".yarn/cache/fsevents-patch-9d1204d729-f73215b04b.zip"
                ).path.as_posix(),
            ),
            is_hardlink=True,
        ),
        MockedPackage(
            Package(
                # Note: this package patches the patched package above
                raw_locator="fsevents@patch:fsevents@patch%3Afsevents@npm%253A2.3.2%23./my-patches/fsevents.patch%3A%3Aversion=2.3.2&hash=cf0bf0&locator=berryscary%2540workspace%253A.#./my-patches/fsevents-2.patch::version=2.3.2&hash=df0bf1&locator=berryscary%40workspace%3A.",
                version="2.3.2",
                checksum=None,
                cache_path=project_dir.join_within_root(
                    ".yarn/cache/fsevents-patch-e4409ad759-8.zip"
                ).path.as_posix(),
            ),
            is_hardlink=True,
        ),
    ]

    components = create_components(
        [mocked_package.package for mocked_package in mocked_packages],
        [mocked_package.package for mocked_package in mocked_packages],
        mock_project(project_dir),
        output_dir=RootedPath("/unused"),
    )

    expect_components = [
        Component(
            name="fsevents",
            version="2.3.2",
            purl="pkg:npm/fsevents@2.3.2",
            pedigree=Pedigree(
                patches=[
                    Patch(
                        type="unofficial",
                        diff=PatchDiff(
                            url="git+https://github.com/org/project.git@fffffff#my-patches/fsevents.patch"
                        ),
                    ),
                    Patch(
                        type="unofficial",
                        diff=PatchDiff(
                            url="git+https://github.com/org/project.git@fffffff#my-patches/fsevents-2.patch"
                        ),
                    ),
                ],
            ),
        ),
    ]

    assert components == expect_components


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
@mock.patch("hermeto.core.package_managers.general.get_repo_id")
def test_create_components_patched_packages_with_multiple_paths(
    mock_get_repo_id_general: mock.Mock,
    mock_get_repo_id_resolver: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    mock_get_repo_id_general.return_value = MOCK_REPO_ID
    mock_get_repo_id_resolver.return_value = MOCK_REPO_ID
    project_dir = rooted_tmp_path

    mocked_packages = [
        MockedPackage(
            Package(
                raw_locator="fsevents@npm:2.3.2",
                version="2.3.2",
                checksum="97ade64e75091afee5265e6956cb72ba34db7819b4c3e94c431d4be2b19b8bb7a2d4116da417950c3425f17c8fe693d25e20212cac583ac1521ad066b77ae31f",
                cache_path=project_dir.join_within_root(
                    ".yarn/cache/fsevents-npm-2.3.2-a881d6ac9f-97ade64e75.zip"
                ).path.as_posix(),
            ),
            is_hardlink=True,
        ),
        MockedPackage(
            Package(
                raw_locator="fsevents@patch:fsevents@npm%3A2.3.2#./my-patches/fsevents.patch&./my-patches/fsevents-2.patch::version=2.3.2&hash=cf0bf0&locator=berryscary%40workspace%3A.",
                version="2.3.2",
                checksum="f73215b04b52395389a612af4d30f7f412752cdfba1580c9e32c7ec259e448b57b464a4d0474427d6142f5ed9a6260fc1841d61834caf44706d77874fba6f17f",
                cache_path=project_dir.join_within_root(
                    ".yarn/cache/fsevents-patch-9d1204d729-f73215b04b.zip"
                ).path.as_posix(),
            ),
            is_hardlink=True,
        ),
    ]

    components = create_components(
        [mocked_package.package for mocked_package in mocked_packages],
        [mocked_package.package for mocked_package in mocked_packages],
        mock_project(project_dir),
        output_dir=RootedPath("/unused"),
    )

    expect_components = [
        Component(
            name="fsevents",
            version="2.3.2",
            purl="pkg:npm/fsevents@2.3.2",
            pedigree=Pedigree(
                patches=[
                    Patch(
                        type="unofficial",
                        diff=PatchDiff(
                            url="git+https://github.com/org/project.git@fffffff#my-patches/fsevents.patch"
                        ),
                    ),
                    Patch(
                        type="unofficial",
                        diff=PatchDiff(
                            url="git+https://github.com/org/project.git@fffffff#my-patches/fsevents-2.patch"
                        ),
                    ),
                ],
            ),
        ),
    ]

    assert components == expect_components


@pytest.mark.parametrize(
    "mocked_package, expect_err_msg",
    [
        # No package.json for a Workspace
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="armaments@workspace:./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
                packjson_path=None,
            ),
            (
                "Failed to resolve the name and version for armaments@workspace:./book/armaments: "
                "missing book/armaments/package.json"
            ),
            id="workspace_no_package_json",
        ),
        # Invalid package.json
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="armaments@workspace:./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
                packjson_path="book/armaments/package.json",
                packjson_content="{invalid JSON}",
            ),
            (
                "Failed to resolve the name and version for armaments@workspace:./book/armaments: "
                "book/armaments/package.json: invalid JSON "
                "(Expecting property name enclosed in double quotes: line 1 column 2 (char 1))"
            ),
            id="invalid_package_json",
        ),
        # No package.json for a Portal package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="antioch@portal:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
                packjson_path=None,
            ),
            (
                "Failed to resolve the name and version for "
                "antioch@portal:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments: "
                "missing book/armaments/holy-hand-grenade/package.json"
            ),
            id="portal_no_package_json",
        ),
        # No "name" in package.json for a Portal package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="antioch@portal:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments",
                    version=None,
                    checksum=None,
                    cache_path=None,
                ),
                is_hardlink=False,
                packjson_path="book/armaments/holy-hand-grenade/package.json",
                packjson_content="{}",
            ),
            (
                "Failed to resolve the name and version for "
                "antioch@portal:holy-hand-grenade::locator=armaments%40workspace%3A./book/armaments: "
                "book/armaments/holy-hand-grenade/package.json: no 'name' attribute"
            ),
            id="portal_no_name_in_package_json",
        ),
        # No cache_path for a File package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.",
                    version="4.0.0",
                    checksum="d67629c87783bc1138a64f6495439b40f568424a05e068c341b4fc330745e8ba6e7f93536549883054c1da58761f0ce6ab039a233014b38240304d3c45f85ac6",
                    cache_path=None,
                ),
                is_hardlink=True,
            ),
            (
                "Failed to resolve the name and version for "
                "strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.: "
                "expected a zip archive in the cache but 'yarn info' says there is none"
            ),
            id="file_no_cache_path",
        ),
        # Missing package.json in cache archive
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.",
                    version="4.0.0",
                    checksum="d67629c87783bc1138a64f6495439b40f568424a05e068c341b4fc330745e8ba6e7f93536549883054c1da58761f0ce6ab039a233014b38240304d3c45f85ac6",
                    cache_path="cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip",
                ),
                is_hardlink=True,
            ),
            (
                "Failed to resolve the name and version for "
                "strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.: "
                "cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip: no package.json"
            ),
            id="cache_archive_no_package_json",
        ),
        # Invalid package.json in cache archive
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.",
                    version="4.0.0",
                    checksum="d67629c87783bc1138a64f6495439b40f568424a05e068c341b4fc330745e8ba6e7f93536549883054c1da58761f0ce6ab039a233014b38240304d3c45f85ac6",
                    cache_path="cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip",
                ),
                is_hardlink=True,
                packjson_path="node_modules/strip-ansi-tarball/package.json",
                packjson_content="{invalid JSON}",
            ),
            (
                "Failed to resolve the name and version for "
                "strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.: "
                "cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip::node_modules/strip-ansi-tarball/package.json: "
                "invalid JSON (Expecting property name enclosed in double quotes: line 1 column 2 (char 1))"
            ),
            id="cache_archive_invalid_package_json",
        ),
        # No "name" in package.json in cache archive
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.",
                    version="4.0.0",
                    checksum="d67629c87783bc1138a64f6495439b40f568424a05e068c341b4fc330745e8ba6e7f93536549883054c1da58761f0ce6ab039a233014b38240304d3c45f85ac6",
                    cache_path="cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip",
                ),
                is_hardlink=True,
                packjson_path="node_modules/strip-ansi-tarball/package.json",
                packjson_content="{}",
            ),
            (
                "Failed to resolve the name and version for "
                "strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.: "
                "cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip::node_modules/strip-ansi-tarball/package.json: "
                "no 'name' attribute"
            ),
            id="cache_archive_no_name_in_package_json",
        ),
        # No cache_path for an Https package
        pytest.param(
            MockedPackage(
                Package(
                    raw_locator="@hermeto/c2-wo-deps-2@https://bitbucket.org/example-org/example-repo-second/get/09992d418fc44a2895b7a9ff27c4e32d6f74a982.tar.gz",
                    version="2.0.0",
                    checksum="b194fd1f4a79472a332fec936818d1713a222157e845a8d466a239fdc950130a7ad9b77c212d69d2947c07bce0c911446496ff47dec5a73b4368f0a9c9432b1d",
                    cache_path=None,
                ),
                is_hardlink=True,
            ),
            (
                "Failed to resolve the name and version for "
                "@hermeto/c2-wo-deps-2@https://bitbucket.org/example-org/example-repo-second/get/09992d418fc44a2895b7a9ff27c4e32d6f74a982.tar.gz: "
                "expected a zip archive in the cache but 'yarn info' says there is none"
            ),
            id="https_no_cache_path",
        ),
    ],
)
def test_create_components_failed_to_resolve(
    mocked_package: MockedPackage,
    expect_err_msg: str,
    rooted_tmp_path: RootedPath,
) -> None:
    project_dir = rooted_tmp_path
    mocked_package = mocked_package.resolve_cache_path(project_dir)
    mock_package_json(mocked_package, project_dir)

    with pytest.raises(PackageRejected, match=re.escape(expect_err_msg)):
        create_components(
            [mocked_package.package],
            [mocked_package.package],
            mock_project(project_dir),
            output_dir=RootedPath("/unused"),
        )


def test_create_components_cache_path_reported_but_missing(rooted_tmp_path: RootedPath) -> None:
    package = Package(
        raw_locator="strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.",
        version="4.0.0",
        checksum="d67629c87783bc1138a64f6495439b40f568424a05e068c341b4fc330745e8ba6e7f93536549883054c1da58761f0ce6ab039a233014b38240304d3c45f85ac6",
        cache_path=rooted_tmp_path.join_within_root(
            "cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip"
        ).path.as_posix(),
    )

    expect_err_msg = (
        "Failed to resolve the name and version for "
        "strip-ansi-tarball@file:external-packages/strip-ansi-4.0.0.tgz::locator=berryscary%40workspace%3A.: "
        "cache archive does not exist: cache/directory/strip-ansi-tarball-file-489a50cded-d67629c877.zip"
    )

    with pytest.raises(PackageRejected, match=re.escape(expect_err_msg)):
        create_components(
            [package],
            [package],
            mock_project(rooted_tmp_path),
            output_dir=RootedPath("/unused"),
        )


@pytest.mark.parametrize(
    "patch_path_template, workspace_locator, expected_url",
    [
        pytest.param(
            "{source_dir}/absolute-patches/fsevents.patch",
            None,
            "git+https://github.com/org/project.git@fffffff#absolute-patches/fsevents.patch",
            id="absolute_path",
        ),
        pytest.param(
            "~/my-patches/fsevents.patch",
            None,
            "git+https://github.com/org/project.git@fffffff#my-patches/fsevents.patch",
            id="project_relative_path",
        ),
        pytest.param(
            "./my-patches/fsevents.patch",
            WorkspaceLocator(None, "foo-project", Path(".")),
            "git+https://github.com/org/project.git@fffffff#my-patches/fsevents.patch",
            id="workspace_relative_path",
        ),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
@mock.patch("hermeto.core.package_managers.general.get_repo_id")
def test_get_path_patch_url(
    mock_get_repo_id_general: mock.Mock,
    mock_get_repo_id_resolver: mock.Mock,
    rooted_tmp_path: RootedPath,
    patch_path_template: str,
    workspace_locator: WorkspaceLocator | None,
    expected_url: str,
) -> None:
    mock_get_repo_id_general.return_value = MOCK_REPO_ID
    mock_get_repo_id_resolver.return_value = MOCK_REPO_ID

    source_dir_path = rooted_tmp_path.path / "source"
    source_dir_path.mkdir()
    source_dir = rooted_tmp_path.re_root("source")

    patch_path_str = patch_path_template.replace("{source_dir}", str(source_dir.path))
    patch_path = Path(patch_path_str)

    package = NpmLocator(None, "fsevents", "1.0.0")
    patch_locator = PatchLocator(package, [patch_path], workspace_locator)

    project = mock_project(source_dir)
    resolver = _ComponentResolver(
        set(), [patch_locator], project, rooted_tmp_path.re_root("output")
    )

    actual_url = resolver._get_path_patch_url(patch_locator, patch_path)
    assert actual_url == expected_url


@pytest.mark.parametrize(
    "yarn_version, expected_release",
    [
        ("4.6.0", "4.6.0"),
        ("4.6.0+sha224." + "a" * 56, "4.6.0"),
        ("4.6.0-rc.1+sha224." + "a" * 56, "4.6.0-rc.1"),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.Yarn._install")
def test_create_components_uses_toolchain_version_for_builtin_patches(
    mock_install: mock.Mock,
    mock_run_cmd: mock.Mock,
    rooted_tmp_path: RootedPath,
    yarn_version: str,
    expected_release: str,
) -> None:
    packages = [
        Package(
            raw_locator="fsevents@npm:2.3.2",
            version="2.3.2",
            checksum=None,
            cache_path=None,
        ),
        Package(
            raw_locator="fsevents@patch:fsevents@npm%3A2.3.2#builtin<compat/fsevents>::version=2.3.2",
            version="2.3.2",
            checksum=None,
            cache_path=None,
        ),
    ]

    project = mock_project(rooted_tmp_path)
    mock_install.return_value = Yarn(MOCK_YARN_BIN, install_dir=MOCK_YARN_BIN.parent)
    mock_run_cmd.return_value = expected_release + "\n"
    project.yarn = Yarn.from_version(Version.parse(yarn_version))
    mock_run_cmd.reset_mock()
    components = create_components(packages, packages, project, rooted_tmp_path)

    mock_run_cmd.assert_not_called()
    assert components[0].pedigree == Pedigree(
        patches=[
            Patch(
                type="unofficial",
                diff=PatchDiff(
                    url=f"git+https://github.com/yarnpkg/berry@%40yarnpkg/cli/{expected_release}"
                    "#packages/plugin-compat/sources/patches/fsevents.patch.ts"
                ),
            )
        ]
    )


def test_get_builtin_patch_url(
    rooted_tmp_path: RootedPath,
) -> None:
    source_dir_path = rooted_tmp_path.path / "source"
    source_dir_path.mkdir()
    source_dir = rooted_tmp_path.re_root("source")
    package = NpmLocator(None, "fsevents", "1.0.0")
    builtin_patch = "builtin<compat/fsevents>"
    patch_locator = PatchLocator(package, [builtin_patch], None)

    project = mock_project(source_dir)
    resolver = _ComponentResolver(
        set(), [patch_locator], project, rooted_tmp_path.re_root("output")
    )

    actual_url = resolver._get_builtin_patch_url(builtin_patch, Version(3, 0, 0))
    expected_url = (
        "git+https://github.com/yarnpkg/berry@%40yarnpkg/cli/3.0.0"
        "#packages/plugin-compat/sources/patches/fsevents.patch.ts"
    )
    assert actual_url == expected_url


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
@mock.patch("hermeto.core.package_managers.general.get_repo_id")
def test_pedigree_mapping_flattens_nested_patches(
    mock_get_repo_id_general: mock.Mock,
    mock_get_repo_id_resolver: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    mock_get_repo_id_general.return_value = MOCK_REPO_ID
    mock_get_repo_id_resolver.return_value = MOCK_REPO_ID

    source_dir_path = rooted_tmp_path.path / "source"
    source_dir_path.mkdir()
    source_dir = rooted_tmp_path.re_root("source")

    base_package = NpmLocator(None, "fsevents", "1.0.0")
    workspace_locator = WorkspaceLocator(None, "foo-project", Path("."))

    patch1 = Path("./my-patches/fsevents.patch")
    patch2 = Path("./my-patches/fsevents-2.patch")
    patch3 = Path("./my-patches/fsevents-3.patch")

    patch_locator1 = PatchLocator(base_package, [patch1, patch2], workspace_locator)
    patch_locator2 = PatchLocator(patch_locator1, [patch3], workspace_locator)

    project = mock_project(source_dir)
    resolver = _ComponentResolver(
        set(), [patch_locator1, patch_locator2], project, rooted_tmp_path.re_root("output")
    )

    actual_pedigree = resolver._get_pedigree_mapping([patch_locator1, patch_locator2])

    expected_pedigree: dict[Locator, Pedigree] = {
        base_package: Pedigree(
            patches=[
                Patch(
                    type="unofficial",
                    diff=PatchDiff(
                        url="git+https://github.com/org/project.git@fffffff#my-patches/fsevents.patch"
                    ),
                ),
                Patch(
                    type="unofficial",
                    diff=PatchDiff(
                        url="git+https://github.com/org/project.git@fffffff#my-patches/fsevents-2.patch"
                    ),
                ),
                Patch(
                    type="unofficial",
                    diff=PatchDiff(
                        url="git+https://github.com/org/project.git@fffffff#my-patches/fsevents-3.patch"
                    ),
                ),
            ]
        )
    }
    assert actual_pedigree == expected_pedigree


@pytest.mark.parametrize(
    "patch",
    [
        pytest.param(
            Path("foo.patch"),
            id="path_patch_without_workspace",
        ),
        pytest.param(
            "builtin<bogus/patch>",
            id="builtin_patch_from_unknown_plugin",
        ),
    ],
)
@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
def test_get_pedigree_with_unsupported_locators(
    mock_get_repo_id: mock.Mock,
    patch: Path | str,
    rooted_tmp_path: RootedPath,
) -> None:
    mock_get_repo_id.return_value = MOCK_REPO_ID

    patch_locators = [PatchLocator(NpmLocator(None, "foo", "1.0.0"), [patch], None)]
    project = mock_project(rooted_tmp_path.re_root("source"))

    with pytest.raises(UnsupportedFeature):
        _ComponentResolver(set(), patch_locators, project, rooted_tmp_path.re_root("output"))


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_config")
@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
def test_create_components_permissive_mode_without_vcs_url(
    mock_get_repo_id: mock.Mock,
    mock_get_config: mock.Mock,
    tmp_path: Path,
) -> None:
    """Test that workspace packages omit vcs_url when get_repo_id raises NotAGitRepo."""
    mock_get_repo_id.side_effect = NotAGitRepo("Not a git repo", solution="N/A")
    mock_get_config.return_value.mode = Mode.PERMISSIVE

    project_dir = RootedPath(tmp_path / "project")

    mocked_package = MockedPackage(
        Package(
            raw_locator="armaments@workspace:./book/armaments",
            version=None,
            checksum=None,
            cache_path=None,
        ),
        is_hardlink=False,
        packjson_path="book/armaments/package.json",
        packjson_content=json.dumps({"name": "armaments", "version": "42.0.0"}),
    )

    output_dir = RootedPath(tmp_path / "output")
    mocked_package = mocked_package.resolve_cache_path(output_dir)
    mock_package_json(mocked_package, project_dir)

    components = create_components(
        [mocked_package.package], [mocked_package.package], mock_project(project_dir), output_dir
    )

    assert len(components) == 1
    # vcs_url should not be present when repo_id is None
    assert components[0].purl == "pkg:npm/armaments@42.0.0#book/armaments"


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_config")
@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
def test_create_components_strict_mode_raises_without_git_repo(
    mock_get_repo_id: mock.Mock,
    mock_get_config: mock.Mock,
    tmp_path: Path,
) -> None:
    """Test that create_components re-raises NotAGitRepo in STRICT mode."""
    mock_get_repo_id.side_effect = NotAGitRepo("Not a git repo", solution="N/A")
    mock_get_config.return_value.mode = Mode.STRICT

    project_dir = RootedPath(tmp_path / "project")

    mocked_package = MockedPackage(
        Package(
            raw_locator="armaments@workspace:./book/armaments",
            version=None,
            checksum=None,
            cache_path=None,
        ),
        is_hardlink=False,
        packjson_path="book/armaments/package.json",
        packjson_content=json.dumps({"name": "armaments", "version": "42.0.0"}),
    )

    output_dir = RootedPath(tmp_path / "output")
    mocked_package = mocked_package.resolve_cache_path(output_dir)
    mock_package_json(mocked_package, project_dir)

    with pytest.raises(NotAGitRepo):
        create_components(
            [mocked_package.package],
            [mocked_package.package],
            mock_project(project_dir),
            output_dir,
        )


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_config")
@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
@mock.patch("hermeto.core.package_managers.general.get_repo_id")
def test_create_components_permissive_mode_with_vcs_url(
    mock_get_repo_id_general: mock.Mock,
    mock_get_repo_id_resolver: mock.Mock,
    mock_get_config: mock.Mock,
    tmp_path: Path,
) -> None:
    """Test that workspace packages include vcs_url in PERMISSIVE mode when git repo is available."""
    mock_get_repo_id_general.return_value = MOCK_REPO_ID
    mock_get_repo_id_resolver.return_value = MOCK_REPO_ID
    mock_get_config.return_value.mode = Mode.PERMISSIVE

    project_dir = RootedPath(tmp_path / "project")

    mocked_package = MockedPackage(
        Package(
            raw_locator="armaments@workspace:./book/armaments",
            version=None,
            checksum=None,
            cache_path=None,
        ),
        is_hardlink=False,
        packjson_path="book/armaments/package.json",
        packjson_content=json.dumps({"name": "armaments", "version": "42.0.0"}),
    )

    output_dir = RootedPath(tmp_path / "output")
    mocked_package = mocked_package.resolve_cache_path(output_dir)
    mock_package_json(mocked_package, project_dir)

    components = create_components(
        [mocked_package.package], [mocked_package.package], mock_project(project_dir), output_dir
    )

    assert len(components) == 1
    # vcs_url should be present when get_repo_id succeeds, even in PERMISSIVE mode
    assert (
        components[0].purl == f"pkg:npm/armaments@42.0.0?vcs_url={MOCK_REPO_VCS_URL}#book/armaments"
    )


@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_config")
@mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
def test_path_patch_raises_without_repo_in_permissive_mode(
    mock_get_repo_id: mock.Mock,
    mock_get_config: mock.Mock,
    rooted_tmp_path: RootedPath,
) -> None:
    """Patches require git context regardless of mode."""
    mock_get_repo_id.side_effect = NotAGitRepo("Not a git repo", solution="N/A")
    mock_get_config.return_value.mode = Mode.PERMISSIVE

    source_dir_path = rooted_tmp_path.path / "source"
    source_dir_path.mkdir()
    source_dir = rooted_tmp_path.re_root("source")

    patch_path = Path("~/my-patches/fsevents.patch")
    package = NpmLocator(None, "fsevents", "1.0.0")
    patch_locator = PatchLocator(package, [patch_path], None)

    project = mock_project(source_dir)

    with pytest.raises(PackageRejected):
        _ComponentResolver(set(), [patch_locator], project, rooted_tmp_path.re_root("output"))


@mock.patch("hermeto.core.package_managers.javascript.yarn_toolchain.run_cmd")
def test_resolve_packages_deduplicates_workspaces(
    mock_yarn_cmd: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    """Packages appearing in multiple workspace trees are deduplicated."""
    shared_line = json.dumps(
        {
            "value": "shared@workspace:packages/shared",
            "children": {
                "Version": "1.0.0",
                "Cache": {"Checksum": None, "Path": None},
            },
        }
    )
    app_only = json.dumps(
        {
            "value": "is-number@npm:7.0.0",
            "children": {
                "Version": "7.0.0",
                "Cache": {"Checksum": "abc", "Path": "/cache/is-number.zip"},
            },
        }
    )
    lib_only = json.dumps(
        {
            "value": "left-pad@npm:1.3.0",
            "children": {
                "Version": "1.3.0",
                "Cache": {"Checksum": "def", "Path": "/cache/left-pad.zip"},
            },
        }
    )

    mock_yarn_cmd.side_effect = [
        f"{app_only}\n{shared_line}",
        f"{lib_only}\n{shared_line}",
    ]

    project = mock_project(rooted_tmp_path)
    project.yarn = Yarn(MOCK_YARN_BIN, install_dir=MOCK_YARN_BIN.parent)
    result = resolve_packages(project, workspaces=["app", "lib"])

    assert len(result) == 3
    locators = [p.raw_locator for p in result]
    assert locators == [
        "is-number@npm:7.0.0",
        "shared@workspace:packages/shared",
        "left-pad@npm:1.3.0",
    ]
    assert mock_yarn_cmd.call_count == 2
    mock_yarn_cmd.assert_any_call(
        cmd=[
            "node",
            str(MOCK_YARN_BIN),
            "workspace",
            "app",
            "info",
            "--recursive",
            "--cache",
            "--json",
        ],
        params={"cwd": rooted_tmp_path, "env": mock.ANY},
    )
    mock_yarn_cmd.assert_any_call(
        cmd=[
            "node",
            str(MOCK_YARN_BIN),
            "workspace",
            "lib",
            "info",
            "--recursive",
            "--cache",
            "--json",
        ],
        params={"cwd": rooted_tmp_path, "env": mock.ANY},
    )


# --- Tests for git PURL mapping ---

GIT_VCS_URL = "git+https://github.com/owner/my-git-dep.git@deadbeef"
GIT_VCS_URL_ENCODED = quote(GIT_VCS_URL, safe=":/")  # matches PackageURL encoding


class TestGitPurlMapping:
    @mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
    def test_file_dep_with_git_purl_map(
        self,
        mock_get_repo_id: mock.Mock,
        rooted_tmp_path: RootedPath,
    ) -> None:
        mock_get_repo_id.return_value = MOCK_REPO_ID

        tarball_path = "deps/my-git-dep.tgz"
        file_locator = parse_locator(
            f"my-git-dep@file:{tarball_path}::locator=berryscary%40workspace%3A."
        )

        project = mock_project(rooted_tmp_path.re_root("source"))
        output_dir = rooted_tmp_path.re_root("output")

        resolver = _ComponentResolver(
            set(),
            [],
            project,
            output_dir,
            tarball_vcs_url_map={tarball_path: GIT_VCS_URL},
        )

        resolved = _ResolvedPackage(
            locator=file_locator, name="my-git-dep", version="1.0.0", checksum="abc123"
        )
        purl = resolver._generate_purl_for_package(resolved, project)

        assert purl == f"pkg:npm/my-git-dep@1.0.0?vcs_url={GIT_VCS_URL_ENCODED}"

    @mock.patch("hermeto.core.package_managers.general.get_repo_id")
    def test_file_dep_without_git_purl_map(
        self,
        mock_get_repo_id: mock.Mock,
        rooted_tmp_path: RootedPath,
    ) -> None:
        mock_get_repo_id.return_value = MOCK_REPO_ID

        file_locator = parse_locator(
            "regular-file-dep@file:deps/regular.tgz::locator=berryscary%40workspace%3A."
        )

        project = mock_project(rooted_tmp_path.re_root("source"))
        output_dir = rooted_tmp_path.re_root("output")

        resolver = _ComponentResolver(
            set(),
            [],
            project,
            output_dir,
            tarball_vcs_url_map=None,
        )

        resolved = _ResolvedPackage(
            locator=file_locator, name="regular-file-dep", version="1.0.0", checksum=None
        )
        purl = resolver._generate_purl_for_package(resolved, project)

        assert (
            purl == f"pkg:npm/regular-file-dep@1.0.0?vcs_url={MOCK_REPO_VCS_URL}#deps/regular.tgz"
        )

    @mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
    def test_workspace_file_dep_with_relative_path_to_cloned_tarball(
        self,
        mock_get_repo_id: mock.Mock,
        rooted_tmp_path: RootedPath,
    ) -> None:
        mock_get_repo_id.return_value = MOCK_REPO_ID

        source_dir = rooted_tmp_path.re_root("source")
        output_dir = rooted_tmp_path.re_root("output")
        tarball_abs = output_dir.path / "deps" / "yarn" / "my-git-dep.tgz"
        relative_from_workspace = "../../../output/deps/yarn/my-git-dep.tgz"
        file_locator = parse_locator(
            f"my-git-dep@file:{relative_from_workspace}::locator=app%40workspace%3Apackages%2Fapp"
        )

        project = mock_project(source_dir)
        resolver = _ComponentResolver(
            set(),
            [],
            project,
            output_dir,
            tarball_vcs_url_map={str(tarball_abs): GIT_VCS_URL},
        )

        resolved = _ResolvedPackage(
            locator=file_locator, name="my-git-dep", version="1.0.0", checksum="abc123"
        )
        purl = resolver._generate_purl_for_package(resolved, project)

        assert purl == f"pkg:npm/my-git-dep@1.0.0?vcs_url={GIT_VCS_URL_ENCODED}"

    @mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
    def test_workspace_file_dep_with_unnormalized_absolute_path(
        self,
        mock_get_repo_id: mock.Mock,
        rooted_tmp_path: RootedPath,
    ) -> None:
        mock_get_repo_id.return_value = MOCK_REPO_ID

        source_dir = rooted_tmp_path.re_root("source")
        output_dir = rooted_tmp_path.re_root("output")
        tarball_abs = output_dir.path / "deps" / "yarn" / "my-git-dep.tgz"
        unnormalized = output_dir.path / "deps" / "yarn" / ".." / "yarn" / "my-git-dep.tgz"
        file_locator = parse_locator(
            f"my-git-dep@file:{unnormalized.as_posix()}::locator=app%40workspace%3Apackages%2Fapp"
        )

        project = mock_project(source_dir)
        resolver = _ComponentResolver(
            set(),
            [],
            project,
            output_dir,
            tarball_vcs_url_map={str(tarball_abs): GIT_VCS_URL},
        )

        resolved = _ResolvedPackage(
            locator=file_locator, name="my-git-dep", version="1.0.0", checksum="abc123"
        )
        purl = resolver._generate_purl_for_package(resolved, project)

        assert purl == f"pkg:npm/my-git-dep@1.0.0?vcs_url={GIT_VCS_URL_ENCODED}"

    @mock.patch("hermeto.core.package_managers.javascript.yarn.resolver.get_repo_id")
    def test_workspace_file_dep_with_relative_map_key(
        self,
        mock_get_repo_id: mock.Mock,
        rooted_tmp_path: RootedPath,
    ) -> None:
        mock_get_repo_id.return_value = MOCK_REPO_ID

        source_dir = rooted_tmp_path.re_root("source")
        output_dir = rooted_tmp_path.re_root("output")
        file_locator = parse_locator(
            "my-git-dep@file:../../deps/my-git-dep.tgz::locator=app%40workspace%3Apackages%2Fapp"
        )

        project = mock_project(source_dir)
        resolver = _ComponentResolver(
            set(),
            [],
            project,
            output_dir,
            tarball_vcs_url_map={"deps/my-git-dep.tgz": GIT_VCS_URL},
        )

        resolved = _ResolvedPackage(
            locator=file_locator, name="my-git-dep", version="1.0.0", checksum="abc123"
        )
        purl = resolver._generate_purl_for_package(resolved, project)

        assert purl == f"pkg:npm/my-git-dep@1.0.0?vcs_url={GIT_VCS_URL_ENCODED}"

    @mock.patch("hermeto.core.package_managers.general.get_repo_id")
    def test_workspace_regular_file_dep_keeps_parent_repo_vcs_url(
        self,
        mock_get_repo_id: mock.Mock,
        rooted_tmp_path: RootedPath,
    ) -> None:
        mock_get_repo_id.return_value = MOCK_REPO_ID

        source_dir = rooted_tmp_path.re_root("source")
        output_dir = rooted_tmp_path.re_root("output")
        file_locator = parse_locator(
            "regular-file-dep@file:../../vendor/regular.tgz::locator=app%40workspace%3Apackages%2Fapp"
        )

        project = mock_project(source_dir)
        resolver = _ComponentResolver(
            set(),
            [],
            project,
            output_dir,
            tarball_vcs_url_map={str(output_dir.path / "deps" / "yarn" / "other.tgz"): GIT_VCS_URL},
        )

        resolved = _ResolvedPackage(
            locator=file_locator, name="regular-file-dep", version="1.0.0", checksum=None
        )
        purl = resolver._generate_purl_for_package(resolved, project)

        assert (
            purl == f"pkg:npm/regular-file-dep@1.0.0?vcs_url={MOCK_REPO_VCS_URL}#vendor/regular.tgz"
        )

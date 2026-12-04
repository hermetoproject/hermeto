# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path

import pytest

from hermeto.core.errors import ExitError
from hermeto.core.scm import GitRepo
from tests.integration import utils

SCENARIOS_DIR = Path(__file__).parent / "scenarios"


@pytest.mark.parametrize(
    "test_params",
    [
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
            ),
            id="gomod_with_deps",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
            ),
            id="gomod_without_deps",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
            ),
            id="gomod_correct_vendor_passes_vendor_check",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": "integration-tests", "type": "gomod"},),
            ),
            id="gomod_correct_vendor_in_submodule_passes_vendor_check",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
                check_output=False,
                expected_error=ExitError.ERR_PACKAGE_REJECTED,
                expected_output=(
                    "PackageRejected: The content of the vendor directory is not "
                    "consistent with go.mod. Please check the logs for more details"
                ),
            ),
            id="gomod_wrong_vendor_fails_vendor_check",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": "integration-tests", "type": "gomod"},),
                check_output=False,
                expected_error=ExitError.ERR_PACKAGE_REJECTED,
                expected_output=(
                    "PackageRejected: The content of the vendor directory is not "
                    "consistent with go.mod. Please check the logs for more details"
                ),
            ),
            id="gomod_wrong_vendor_in_submodule_fails_vendor_check",
        ),
        pytest.param(
            utils.TestParameters(
                global_flags=["--mode=permissive"],
                packages=({"path": ".", "type": "gomod"},),
            ),
            id="gomod_wrong_vendor_passes_vendor_check_in_permissive_mode",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
                check_output=False,
                expected_error=ExitError.ERR_PACKAGE_REJECTED,
                expected_output=(
                    "PackageRejected: The content of the vendor directory is not "
                    "consistent with go.mod. Please check the logs for more details"
                ),
            ),
            id="gomod_empty_vendor_fails_vendor_check",
        ),
        pytest.param(
            utils.TestParameters(
                global_flags=["--mode=permissive"],
                packages=({"path": ".", "type": "gomod"},),
            ),
            id="gomod_empty_vendor_passes_vendor_check_in_permissive_mode",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
            ),
            id="gomod_local_deps",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
            ),
            id="gomod_generate_imported",
        ),
        pytest.param(
            utils.TestParameters(
                packages=(
                    {"path": ".", "type": "gomod"},
                    {"path": "spam-module", "type": "gomod"},
                    {"path": "eggs-module", "type": "gomod"},
                ),
            ),
            id="gomod_missing_checksums",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": "./workspace_modules/hello", "type": "gomod"},),
            ),
            id="gomod_workspaces",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": "a", "type": "gomod"}, {"path": "b", "type": "gomod"}),
            ),
            id="gomod_same_module_paths",
        ),
        pytest.param(
            utils.TestParameters(
                packages=(
                    {"path": "hello", "type": "gomod"},
                    {"path": "hi/hiii", "type": "gomod"},
                    {"path": "hello/hi/hiii", "type": "gomod"},
                ),
            ),
            id="gomod_workspace_identity",
        ),
    ],
)
def test_gomod_packages(
    test_params: utils.TestParameters,
    hermeto_image: utils.HermetoImage,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """Test fetched dependencies for gomod."""
    test_case = request.node.callspec.id
    repo_dir = utils.create_synthetic_repo(tmp_path, SCENARIOS_DIR / test_case)

    utils.fetch_deps_and_check_output(
        tmp_path, test_case, test_params, repo_dir, SCENARIOS_DIR, hermeto_image
    )


@pytest.mark.parametrize(
    "test_params,check_cmd,expected_cmd_output",
    [
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
            ),
            ["retrodep", "--help"],
            ["retrodep: help requested"],
            id="gomod_e2e_1_18",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "gomod"},),
            ),
            ["retrodep", "--help"],
            ["retrodep: help requested"],
            id="gomod_e2e_1_21",
        ),
        pytest.param(
            utils.TestParameters(
                packages=(
                    {"path": ".", "type": "gomod"},
                    {"path": "spam-module", "type": "gomod"},
                    {"path": "eggs-module", "type": "gomod"},
                ),
            ),
            [],
            [""],
            id="gomod_e2e_multiple_modules",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": "hi/hiii", "type": "gomod"},),
            ),
            [],
            [""],
            id="gomod_e2e_1_22_workspace_vendoring",
        ),
        pytest.param(
            utils.TestParameters(
                packages=(
                    {"path": "vendored-module", "type": "gomod"},
                    {"path": "non-vendored-module", "type": "gomod"},
                ),
            ),
            [],
            [""],
            id="gomod_e2e_vendor_nonvendor_module_mix_ordering_1",
        ),
        pytest.param(
            utils.TestParameters(
                packages=(
                    {"path": "non-vendored-module", "type": "gomod"},
                    {"path": "vendored-module", "type": "gomod"},
                ),
            ),
            [],
            [""],
            id="gomod_e2e_vendor_nonvendor_module_mix_ordering_2",
        ),
    ],
)
def test_e2e_gomod(
    test_params: utils.TestParameters,
    check_cmd: list[str],
    expected_cmd_output: str,
    hermeto_image: utils.HermetoImage,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """End to end test for gomod."""
    test_case = request.node.callspec.id
    repo_dir = utils.create_synthetic_repo(tmp_path, SCENARIOS_DIR / test_case)

    actual_repo_dir = utils.fetch_deps_and_check_output(
        tmp_path, test_case, test_params, repo_dir, SCENARIOS_DIR, hermeto_image
    )

    utils.build_image_and_check_cmd(
        tmp_path,
        actual_repo_dir,
        SCENARIOS_DIR,
        test_case,
        test_params,
        check_cmd,
        expected_cmd_output,
        hermeto_image,
    )


def _add_symlinked_submodule_history(tmp_path: Path, repo_dir: Path, scenario_dir: Path) -> None:
    """Shape the synthetic repo so a fetched tag references a submodule under a symlink.

    The checked-out tree keeps the submodule at shared/mongocli and turns a/sub into a symlink to
    it (tag v0.2.0). A divergent tag v0.1.0 is pushed to the origin with the submodule at
    a/sub/mongocli instead, pinned to a submodule commit the local clone lacks. Fetching the tags
    therefore makes git recurse into a/sub/mongocli, which crosses the symlink and trips git's
    CVE-2022-39253 guard unless recursion is disabled.
    """
    repo = GitRepo(repo_dir)
    submodule = utils.SyntheticRepoConfig.from_scenario(scenario_dir).submodules[0]
    submodule_origin = tmp_path / "origins" / "submodules" / submodule.path_in_parent

    # current layout: a/sub is a symlink to the real submodule under shared/
    (repo_dir / "a").mkdir()
    (repo_dir / "a" / "sub").symlink_to("../shared")
    utils._commit_synthetic_repo(repo, "Current layout")

    # push the version tag to the origin only, so fetching it is what sets the module version
    version_tag = repo.create_tag("v0.2.0")
    repo.git.push("origin", "refs/tags/v0.2.0")
    repo.delete_tag(version_tag)

    # a newer submodule commit the local clone does not have, so recursion actually has to fetch
    with (submodule_origin / "version.txt").open("a") as version_file:
        version_file.write("v2\n")
    utils._commit_synthetic_repo(GitRepo(submodule_origin), "New submodule commit")

    # divergent tag with the submodule at the symlinked path, built off the origin and pushed back
    historical_dir = tmp_path / "historical"
    historical = GitRepo.clone_from(
        tmp_path / "origins" / "parent",
        historical_dir,
        env=utils._SYNTHETIC_REPO_GIT_ENV,
    )
    historical.git.rm(submodule.path_in_parent)
    utils._add_synthetic_submodule(
        historical,
        historical_dir,
        submodule_origin,
        submodule.model_copy(update={"path_in_parent": "a/sub/mongocli"}),
    )
    utils._commit_synthetic_repo(historical, "Historical layout")
    historical.create_tag("v0.1.0")
    historical.git.push("origin", "refs/tags/v0.1.0")


def test_gomod_with_symlinked_submodule_path(
    hermeto_image: utils.HermetoImage, tmp_path: Path
) -> None:
    # Regression test for a tag whose submodule path crosses a symlink: git's default fetch
    # recursion aborts such a fetch (CVE-2022-39253), so hermeto disables it when fetching tags.
    test_case = "gomod_symlinked_submodule"
    scenario_dir = SCENARIOS_DIR / test_case
    repo_dir = utils.create_synthetic_repo(tmp_path, scenario_dir)
    _add_symlinked_submodule_history(tmp_path, repo_dir, scenario_dir)

    utils.fetch_deps_and_check_output(
        tmp_path,
        test_case,
        utils.TestParameters(packages=({"path": ".", "type": "gomod"},)),
        repo_dir,
        SCENARIOS_DIR,
        hermeto_image,
    )


def test_gomod_local_reference_identity(hermeto_image: utils.HermetoImage, tmp_path: Path) -> None:
    test_case = "gomod_local_reference_identity"
    repo_dir = utils.create_synthetic_repo(tmp_path, SCENARIOS_DIR / test_case)
    # The scenario copier dereferences symlinks, so create the alias in the resulting repo.
    (repo_dir / "alias").symlink_to("deps/local", target_is_directory=True)
    utils._commit_synthetic_repo(GitRepo(repo_dir), "Add local module alias")

    utils.fetch_deps_and_check_output(
        tmp_path,
        test_case,
        utils.TestParameters(
            packages=(
                {"path": ".", "type": "gomod"},
                {"path": "alias", "type": "gomod"},
                {"path": "submodule/component", "type": "gomod"},
            ),
        ),
        repo_dir,
        SCENARIOS_DIR,
        hermeto_image,
    )

# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path

import pytest

from hermeto.core.errors import ExitError
from tests.integration import utils

SCENARIOS_DIR = Path(__file__).parent / "scenarios"


@pytest.mark.parametrize(
    "workspaces, expected_error",
    [
        pytest.param([], ExitError.ERR_INVALID_INPUT, id="empty_selection"),
        pytest.param(["missing"], ExitError.ERR_PACKAGE_REJECTED, id="unknown_path"),
        pytest.param(["@workspace/client"], ExitError.ERR_PACKAGE_REJECTED, id="package_name"),
        pytest.param(["../client"], ExitError.ERR_PACKAGE_REJECTED, id="parent_directory"),
    ],
)
def test_npm_workspace_filter_rejected(
    workspaces: list[str],
    expected_error: ExitError,
    hermeto_image: utils.HermetoImage,
    tmp_path: Path,
) -> None:
    test_case = "npm_workspace_focus"
    repo_dir = utils.create_synthetic_repo(tmp_path, SCENARIOS_DIR / test_case)
    test_params = utils.TestParameters(
        packages=({"path": ".", "type": "npm", "workspaces": workspaces},),
        expected_error=expected_error,
        check_output=False,
    )

    utils.fetch_deps_and_check_output(
        tmp_path, test_case, test_params, repo_dir, SCENARIOS_DIR, hermeto_image
    )


@pytest.mark.parametrize(
    "test_params",
    [
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm"},),
            ),
            id="npm_bundled_lockfile3",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm"},),
            ),
            id="npm_yarn_registry_lockfile3",
        ),
    ],
)
def test_npm_packages(
    test_params: utils.TestParameters,
    hermeto_image: utils.HermetoImage,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """
    Smoketest for npm offline install development.

    :param test_params: Test case arguments
    :param tmp_path: Temp directory for pytest
    """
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
                packages=({"path": ".", "type": "npm"},),
            ),
            [],
            [],
            id="npm_smoketest_lockfile2",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm"},),
            ),
            [],
            [],
            id="npm_smoketest_lockfile3",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm"},),
            ),
            [],
            [],
            id="npm_multiple_dep_versions",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm"},),
            ),
            [],
            [],
            id="npm_aliased_deps",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm"},),
            ),
            [],
            [],
            id="npm_dev_optional_peer_deps",
        ),
        pytest.param(
            utils.TestParameters(
                packages=(
                    {"path": "first_pkg", "type": "npm"},
                    {"path": "second_pkg", "type": "npm"},
                    {"path": "third_pkg", "type": "npm"},
                ),
            ),
            [],
            [],
            id="npm_multiple_packages",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm", "workspaces": ["packages/client"]},),
            ),
            [],
            [],
            id="npm_workspace_focus",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "npm"},),
            ),
            [],
            [],
            id="npm_workspace_focus_all",
        ),
    ],
)
def test_e2e_npm(
    test_params: utils.TestParameters,
    check_cmd: list[str],
    expected_cmd_output: str,
    hermeto_image: utils.HermetoImage,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """
    End to end test for npm.

    :param test_params: Test case arguments
    :param tmp_path: Temp directory for pytest
    """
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

# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path

import pytest

from hermeto.core.errors import ExitError
from tests.integration import utils

SCENARIOS_DIR = Path(__file__).parent / "scenarios"


@pytest.mark.parametrize(
    "test_params",
    [
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "x-nuget"},),
                check_output=True,
            ),
            id="nuget_signed_packages",
        ),
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "x-nuget"},),
                check_output=False,
                expected_error=ExitError.ERR_CHECKSUM_VERIFICATION_FAILED,
            ),
            id="nuget_wrong_content_hash",
        ),
        pytest.param(
            utils.TestParameters(
                packages=(
                    {"path": "app", "type": "x-nuget"},
                    {"path": "shared", "type": "x-nuget"},
                ),
                check_output=True,
            ),
            id="nuget_multiple_projects",
        ),
    ],
)
def test_nuget_packages(
    test_params: utils.TestParameters,
    hermeto_image: utils.HermetoImage,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """Integration tests for nuget package manager."""
    test_case = request.node.callspec.id
    repo_dir = utils.create_synthetic_repo(tmp_path, SCENARIOS_DIR / test_case)

    utils.fetch_deps_and_check_output(
        tmp_path, test_case, test_params, repo_dir, SCENARIOS_DIR, hermeto_image
    )


@pytest.mark.parametrize(
    "test_params, check_cmd, expected_cmd_output",
    [
        pytest.param(
            utils.TestParameters(
                packages=({"path": ".", "type": "x-nuget"},),
                check_output=True,
            ),
            ["dotnet", "/app/NuGetE2E.dll"],
            ['{"Message":"Hello from Hermeto"}'],
            id="nuget_e2e",
        ),
    ],
)
def test_e2e_nuget(
    test_params: utils.TestParameters,
    check_cmd: list[str],
    expected_cmd_output: str,
    hermeto_image: utils.HermetoImage,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    """End to end test for nuget package manager."""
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

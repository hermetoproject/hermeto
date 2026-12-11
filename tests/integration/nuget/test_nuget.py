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

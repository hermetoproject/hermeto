# SPDX-License-Identifier: GPL-3.0-only
import json
from configparser import ConfigParser
from pathlib import Path

from hermeto.core.errors import ExitError
from tests.integration import utils

INTEGRATION = Path(__file__).parents[1]


def test_rpm_shared_options(hermeto_image: utils.HermetoImage, tmp_path: Path) -> None:
    source = utils.create_synthetic_repo(
        tmp_path, INTEGRATION / "rpm/scenarios/rpm_multiple_packages"
    )
    dest = tmp_path / "out"
    request = {
        "packages": [{"type": "rpm", "path": name} for name in ("this-project", "another-project")],
        "backend_options": {"rpm": {"dnf": {"baseos": {"enabled": 1, "priority": 42}}}},
    }
    output, code = hermeto_image.run_cmd_on_image(
        ["fetch-deps", "--source", str(source), "--output", str(dest), json.dumps(request)],
        tmp_path,
    )
    assert code == ExitError.ERR_OK, output
    config = dest / ".build-config.json"
    original = config.read_bytes()
    overrides = tmp_path / "options.json"
    overrides.write_text('{"rpm":{"dnf":{"baseos":{"enabled":0}}}}')
    for enabled, args in (("0", ["--backend-options", str(overrides)]), ("1", [])):
        output, code = hermeto_image.run_cmd_on_image(
            ["inject-files", str(dest), *args], tmp_path, net="none"
        )
        assert code == ExitError.ERR_OK, output
        repo = ConfigParser()
        repo.read(dest / "deps/rpm/x86_64/repos.d/hermeto.repo")
        assert repo["baseos"]["enabled"] == enabled
        assert repo["baseos"]["priority"] == "42"
        assert config.read_bytes() == original

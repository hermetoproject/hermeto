# SPDX-License-Identifier: GPL-3.0-only
import json
from configparser import ConfigParser
from pathlib import Path

import pytest

from hermeto.core.errors import ExitError
from tests.integration import proxy, utils

INTEGRATION = Path(__file__).parents[1]


def test_classic_workspace_selection(hermeto_image: utils.HermetoImage, tmp_path: Path) -> None:
    source = utils.create_synthetic_repo(
        tmp_path, INTEGRATION / "yarn_classic/scenarios/yarn_classic_e2e"
    )
    dest = tmp_path / "out"
    deps = dest / "deps"
    deps.mkdir(parents=True)
    args = ["fetch-deps", "--source", str(source), "--output", str(dest)]
    output, code = hermeto_image.run_cmd_on_image(
        [*args, "yarn", "--workspace", "web"],
        tmp_path,
        net="none",
    )
    assert code == ExitError.ERR_INVALID_INPUT, output
    assert deps.exists()
    output, code = hermeto_image.run_cmd_on_image(
        [*args, '{"type":"yarn","workspaces":["web"]}'], tmp_path
    )
    assert code == ExitError.ERR_OK, output


def test_prepare_offline_go(hermeto_image: utils.HermetoImage, tmp_path: Path) -> None:
    for name in ("api", "worker"):
        project = tmp_path / "in" / name
        project.mkdir(parents=True)
        (project / "go.mod").write_text(f"module example.org/{name}\n\ngo 1.22\n")
        (project / "main.go").write_text("package main\nfunc main() {}\n")
    source = utils.create_synthetic_repo(tmp_path, tmp_path)
    dest = tmp_path / "out"
    packages = [
        {"type": "gomod", "path": "api"},
        {"type": "gomod", "path": "worker", "cgo_disable": False},
    ]
    output, code = hermeto_image.run_cmd_on_image(
        [
            "--log-summary",
            "prepare",
            "--source",
            str(source),
            "--output",
            str(dest),
            "--cgo-disable",
            json.dumps(packages),
        ],
        tmp_path,
        net="none",
    )
    assert code == ExitError.ERR_OK, output
    output, code = hermeto_image.run_cmd_on_image(
        [
            "-ec",
            'source "$1/hermeto.env"; for project in api worker; do (cd "$2/$project" && go build .); done',
            "bash",
            str(dest),
            str(source),
        ],
        tmp_path,
        net="none",
        entrypoint="/bin/bash",
    )
    assert code == ExitError.ERR_OK, output


@pytest.mark.parametrize("sbom_format", ["cyclonedx", "spdx"])
def test_generic_shorthand(
    sbom_format: str, hermeto_image: utils.HermetoImage, tmp_path: Path
) -> None:
    source = utils.create_synthetic_repo(tmp_path, INTEGRATION / "generic/scenarios/generic_e2e")
    lock = "artifacts.lock.yaml"
    artifacts = []
    for name, args in (
        ("short", ["generic", "--lockfile", lock]),
        ("json", [json.dumps({"type": "generic", "lockfile": lock})]),
    ):
        dest = tmp_path / name
        output, code = hermeto_image.run_cmd_on_image(
            [
                "fetch-deps",
                "--source",
                str(source),
                "--output",
                str(dest),
                "--sbom-output-type",
                sbom_format,
                *args,
            ],
            tmp_path,
        )
        assert code == ExitError.ERR_OK, output
        files = {
            p.relative_to(dest): p.read_bytes() for p in (dest / "deps").rglob("*") if p.is_file()
        }
        assert files
        config = json.loads((dest / ".build-config.json").read_text())
        sbom = json.loads((dest / "bom.json").read_text())
        if sbom_format == "spdx":
            del sbom["creationInfo"]["created"]
            for package in sbom["packages"]:
                for annotation in package.get("annotations", []):
                    del annotation["annotationDate"]
        artifacts.append((files, config, utils._replace_timestamps(sbom)))
    assert artifacts[0] == artifacts[1]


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


def test_prepare_project_cgo(hermeto_image: utils.HermetoImage, tmp_path: Path) -> None:
    # The runtime image lacks a C compiler, so Go otherwise defaults to CGO off.
    go_env = tmp_path / ".config/go/env"
    go_env.parent.mkdir(parents=True)
    go_env.write_text("CGO_ENABLED=1\n")
    for name in ("api", "worker"):
        project = tmp_path / "in" / name
        project.mkdir(parents=True)
        (project / "go.mod").write_text(f"module example.org/{name}\n\ngo 1.22\n")
        (project / "main.go").write_text("package main\nfunc main() {}\n")
        for tag, package in (("cgo", "native"), ("!cgo", "pure")):
            (project / package).mkdir()
            (project / package / "lib.go").write_text(f"//go:build {tag}\n\npackage {package}\n")
    source = utils.create_synthetic_repo(tmp_path, tmp_path)
    dest = tmp_path / "out"
    projects = [
        {"type": "gomod", "path": "api"},
        {"type": "gomod", "path": "worker", "cgo_disable": False},
    ]
    output, code = hermeto_image.run_cmd_on_image(
        [
            "prepare",
            "--source",
            str(source),
            "--output",
            str(dest),
            "--cgo-disable",
            json.dumps(projects),
        ],
        tmp_path,
        net="none",
        podman_flags=["--env", f"HOME={tmp_path}"],
    )
    assert code == ExitError.ERR_OK, output
    components = json.loads((dest / "bom.json").read_text())["components"]
    names = {component["name"] for component in components}
    assert {"example.org/api/pure", "example.org/worker/native"} <= names
    assert not {"example.org/api/native", "example.org/worker/pure"} & names


@pytest.mark.skipif(not proxy.is_local_nexus_proxy_enabled(), reason="Requires Nexus proxy mode")
def test_prepare_go_proxy(hermeto_image: utils.HermetoImage, tmp_path: Path) -> None:
    source = utils.create_synthetic_repo(tmp_path, INTEGRATION / "gomod/scenarios/gomod_with_deps")
    dest = tmp_path / "out"
    env = utils._default_hermeto_env()
    output, code = hermeto_image.run_cmd_on_image(
        ["prepare", "--source", str(source), "--output", str(dest), "gomod"],
        tmp_path,
        podman_flags=utils._env_to_engine_flags(env),
    )
    assert code == ExitError.ERR_OK, output
    sbom = json.loads((dest / "bom.json").read_text())
    assert proxy.validate_and_strip_proxy_refs(sbom, proxy.parse_proxy_env(env)) != sbom
    output, code = hermeto_image.run_cmd_on_image(
        ["-ec", 'source "$1/hermeto.env"; cd "$2"; go test ./...', "bash", str(dest), str(source)],
        tmp_path,
        net="none",
        entrypoint="/bin/bash",
    )
    assert code == ExitError.ERR_OK, output

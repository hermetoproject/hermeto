# SPDX-License-Identifier: GPL-3.0-only
import datetime
import importlib.metadata
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from configparser import ConfigParser
from contextlib import chdir, contextmanager
from pathlib import Path
from textwrap import dedent
from typing import Any
from unittest import mock

import pytest
import typer.testing
import yaml

import hermeto.core.config as config_file
from hermeto import APP_NAME
from hermeto.core.constants import Mode
from hermeto.core.errors import ExitError, InvalidInput
from hermeto.core.models.input import DnfOptions, Request
from hermeto.core.models.output import (
    BuildConfig,
    Component,
    EnvironmentVariable,
    ProjectFile,
    RequestOutput,
    Sbom,
)
from hermeto.core.models.sbom import SPDXSbom
from hermeto.interface.cli import DEFAULT_OUTPUT, DEFAULT_SOURCE, app

# Argument tokens passed to the Hermeto CLI runner.
CliArgs = list[str]

runner = typer.testing.CliRunner()


SPDX_EPOCH_STRFTIME = datetime.datetime.fromtimestamp(0).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def tmp_cwd(tmp_path: Path) -> Iterator[Path]:
    """Temporarily change working directory to a pytest tmpdir."""
    with chdir(tmp_path):
        yield tmp_path


@contextmanager
def mock_fetch_deps(
    expect_request: Request | None = None, output: RequestOutput | None = None
) -> Iterator[mock.MagicMock]:
    output = output or RequestOutput.empty()

    with mock.patch("hermeto.interface.cli.resolve_packages") as mock_resolve_packages:
        mock_resolve_packages.return_value = output
        yield mock_resolve_packages

    if expect_request is not None:
        mock_resolve_packages.assert_called_once_with(expect_request)


def invoke_expecting_success(app: typer.Typer, args: list[str]) -> typer.testing.Result:
    result = runner.invoke(app, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result


def invoke_expecting_invalid_usage(
    app: typer.Typer, args: list[str], expected_error: ExitError
) -> typer.testing.Result:
    result = runner.invoke(app, args)
    assert result.exit_code == expected_error.value, (
        f"expected exit_code={expected_error.value}, got exit_code={result.exit_code}\ncommand output:\n{result.output}"
    )
    return result


def assert_line_contains(output: str, field: str, keyword: str) -> None:
    """Assert that *keyword* appears on the output line containing *field*."""
    line = next(
        (line for line in output.splitlines() if field in line),
        None,
    )
    assert line is not None, f"field {field!r} not found in output"
    assert keyword in line, f"expected {keyword!r} on line: {line!r}"


def assert_pattern_in_output(pattern: str | re.Pattern, output: str) -> None:
    if isinstance(pattern, re.Pattern):
        match = bool(pattern.search(output))
    else:
        match = pattern in output

    assert match, f"pattern {pattern!r} not found!\noutput:\n{output}"


class TestTopLevelOpts:
    def test_version_option(self) -> None:
        expect_version = importlib.metadata.version(f"{APP_NAME}")
        result = invoke_expecting_success(app, ["--version"])
        assert expect_version in result.output

    @mock.patch(
        "hermeto.core.resolver._package_managers",
        {"foo": mock.Mock(), "bar": mock.Mock(), "x-baz": mock.Mock()},
    )
    def test_list_backends_option(self) -> None:
        result = invoke_expecting_success(app, ["list-backends"])
        lines = result.output.splitlines()
        assert "bar, foo" in lines[0]
        assert "x-baz" in lines[1]

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_config_command(self) -> None:
        config_file.config = None
        result = invoke_expecting_success(app, ["config"])
        config_file.config = None
        assert "gomod:" in result.output
        assert "# HERMETO_GOMOD__PROXY_URL" in result.output

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_config_diff_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HERMETO_RUNTIME__CONCURRENCY_LIMIT", "6")

        config_file.config = None
        result = invoke_expecting_success(app, ["config", "--diff"])
        config_file.config = None

        parsed = yaml.safe_load(result.output)
        assert parsed["runtime"]["concurrency_limit"] == 6
        # sections without overrides must not appear at all
        assert "gomod" not in parsed

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_config_redacts_passwords_by_default(self) -> None:
        env = {
            "HERMETO_GOMOD__PROXY_URL": "https://proxy.example.com",
            "HERMETO_GOMOD__PROXY_LOGIN": "user",
            "HERMETO_GOMOD__PROXY_PASSWORD": "s3cret-value",
        }
        with mock.patch.dict(os.environ, env):
            config_file.config = None
            result = invoke_expecting_success(app, ["config"])
        config_file.config = None
        assert "s3cret-value" not in result.output
        assert "**********" in result.output

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_config_raw_shows_secrets(self) -> None:
        env = {
            "HERMETO_GOMOD__PROXY_URL": "https://proxy.example.com",
            "HERMETO_GOMOD__PROXY_LOGIN": "user",
            "HERMETO_GOMOD__PROXY_PASSWORD": "s3cret-value",
        }
        with mock.patch.dict(os.environ, env):
            config_file.config = None
            result = invoke_expecting_success(app, ["config", "--raw"])
        config_file.config = None
        assert "s3cret-value" in result.output
        assert "**********" not in result.output

    @pytest.mark.parametrize(
        "config_values",
        [
            {"gomod": {"download_max_tries": 1000000}},
            {"gomod": {"download_max_tries": 1000000, "proxy_url": "https://example.com"}},
        ],
    )
    def test_config_file_option(
        self,
        config_values: dict[str, dict[str, Any]],
        tmp_cwd: Path,
    ) -> None:
        config_file_path = tmp_cwd / "config.yaml"
        config_file_path.write_text(yaml.dump(config_values))

        args = ["--config-file", str(config_file_path), "fetch-deps", "gomod"]

        output = RequestOutput.from_obj_list(
            components=[
                Component(
                    name="cool-package",
                    version="v1.0.0",
                    purl="pkg:generic/cool-package@v1.0.0",
                    type="library",
                )
            ],
            environment_variables=[
                EnvironmentVariable(name="GOMOD_SOMETHING", value="yes"),
            ],
            project_files=[],
        )

        def side_effect(whatever: Any) -> RequestOutput:
            config = config_file.get_config()

            for namespace, fields in config_values.items():
                namespace_obj = getattr(config, namespace)
                for field, expected_value in fields.items():
                    assert getattr(namespace_obj, field) == expected_value

            return output

        with mock.patch("hermeto.interface.cli.resolve_packages") as mock_resolve_packages:
            mock_resolve_packages.side_effect = side_effect
            invoke_expecting_success(app, args)

    @pytest.mark.parametrize(
        "file_create, file, file_text, expected_error",
        [
            pytest.param(
                True,
                "config.yaml",
                "goproxy_url",
                ExitError.ERR_INVALID_INPUT,
                id="not_a_mapping",
            ),
            pytest.param(
                True,
                "config.yaml",
                "non_existing_option: True",
                ExitError.ERR_INVALID_INPUT,
                id="unknown_option",
            ),
            pytest.param(
                False,
                "config.yaml",
                "",
                ExitError.ERR_USAGE,
                id="missing_file",
            ),
        ],
    )
    def test_config_file_option_invalid(
        self,
        file_create: bool,
        file: str,
        file_text: str,
        expected_error: ExitError,
        tmp_cwd: Path,
    ) -> None:
        if file_create:
            tmp_cwd.joinpath(file).touch()
            tmp_cwd.joinpath(file).write_text(file_text)

        args = ["--config-file", file, "fetch-deps", "gomod"]
        with mock_fetch_deps():
            invoke_expecting_invalid_usage(app, args, expected_error)

    def test_mode_permissive_propagates_to_config(self) -> None:
        args = ["--mode", "permissive", "fetch-deps", "gomod"]

        def side_effect(request: Any) -> RequestOutput:
            assert config_file.get_config().mode == Mode.PERMISSIVE
            return RequestOutput.empty()

        with mock.patch("hermeto.interface.cli.resolve_packages") as mock_resolve:
            mock_resolve.side_effect = side_effect
            invoke_expecting_success(app, args)

    def test_mode_option_is_not_valid(self) -> None:
        args = ["--mode", "invalid", "fetch-deps", "gomod"]
        with mock_fetch_deps():
            invoke_expecting_invalid_usage(app, args, ExitError.ERR_USAGE)

    @pytest.mark.parametrize(
        "loglevel_args, expected_level",
        [
            ([], "INFO"),
            (["--log-level=debug"], "DEBUG"),
            (["--log-level", "WARNING"], "WARNING"),
        ],
    )
    def test_loglevel_option(
        self,
        loglevel_args: list[str],
        expected_level: str,
        tmp_cwd: Path,
    ) -> None:
        args = [*loglevel_args, "fetch-deps", "gomod"]

        with mock_fetch_deps():
            invoke_expecting_success(app, args)

        loglevel = logging.getLogger(f"{APP_NAME}").getEffectiveLevel()
        loglevel_name = logging.getLevelName(loglevel)
        assert loglevel_name == expected_level

    def test_unknown_loglevel(self, tmp_cwd: Path) -> None:
        args = ["--log-level=unknown", "fetch-deps", "gomod"]
        invoke_expecting_invalid_usage(app, args, ExitError.ERR_USAGE)


class TestConfig:
    """Tests for the config subcommand: source annotations, validation leisure, masking."""

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_source_annotations(self, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Each field comment includes its source: [env], [file], or [default]."""
        monkeypatch.setenv("HERMETO_PIP__PROXY_LOGIN", "foo")
        monkeypatch.setenv("HERMETO_PIP__PROXY_PASSWORD", "test-password")
        config_path = tmp_cwd / "hermeto.yaml"
        config_path.write_text("pip:\n  proxy_url: https://pypi.example.com\n")
        monkeypatch.setattr("hermeto.core.config.CONFIG_FILE_PATHS", [str(config_path)])

        config_file.config = None
        result = invoke_expecting_success(app, ["config"])
        config_file.config = None

        assert "configuration is invalid" not in result.output.lower()
        assert_line_contains(result.output, "HERMETO_PIP__PROXY_LOGIN", "[env]")
        assert_line_contains(result.output, "HERMETO_PIP__PROXY_URL", "[file]")
        assert_line_contains(result.output, "HERMETO_PIP__PROXY_PASSWORD", "[env]")

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_invalid_config_shows_warning_and_masked_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Config command proceeds with invalid config, showing a warning and masking values."""
        monkeypatch.setenv("HERMETO_PIP__PROXY_LOGIN", "foo")

        config_file.config = None
        result = runner.invoke(app, ["config"])
        config_file.config = None

        assert result.exit_code == 0, result.output
        assert "configuration is invalid" in result.output.lower()
        assert "proxy password must be set" in result.output.lower()
        # Known non-secret fields show their actual value.
        assert "proxy_login: foo" in result.output
        # Default values remain visible.
        assert "concurrency_limit: 5" in result.output

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_diff_includes_source_annotation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--diff output includes source annotation on changed lines."""
        monkeypatch.setenv("HERMETO_PIP__PROXY_URL", "https://pypi.example.com")
        monkeypatch.setenv("HERMETO_PIP__PROXY_LOGIN", "pip-user")
        monkeypatch.setenv("HERMETO_PIP__PROXY_PASSWORD", "s3cret")

        config_file.config = None
        result = invoke_expecting_success(app, ["config", "--diff"])
        config_file.config = None

        assert_line_contains(result.output, "proxy_login", "[env]")

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_diff_with_invalid_config_shows_only_changed_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--diff with an invalid config lists only modified fields, incl. invalid ones."""
        monkeypatch.setenv("HERMETO_RUNTIME__CONCURRENCY_LIMIT", "foobar")

        config_file.config = None
        result = runner.invoke(app, ["config", "--diff"])
        config_file.config = None

        assert result.exit_code == 0, result.output
        assert "configuration is invalid" in result.output.lower()
        assert_line_contains(result.output, "concurrency_limit: foobar", "default: 5")
        assert_line_contains(result.output, "concurrency_limit: foobar", "[env]")

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_diff_with_unreadable_config_does_not_report_defaults(
        self, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--diff reports when malformed YAML prevents a meaningful comparison."""
        config_path = tmp_cwd / "hermeto.yaml"
        config_path.write_text("http: [")
        monkeypatch.setattr("hermeto.core.config.CONFIG_FILE_PATHS", [str(config_path)])

        config_file.config = None
        result = runner.invoke(app, ["config", "--diff"])
        config_file.config = None

        assert result.exit_code == 0, result.output
        assert "configuration is invalid" in result.output.lower()
        assert (
            "# Diff unavailable because the invalid configuration could not be read."
            in result.output
        )

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_raw_still_masks_when_config_invalid(self) -> None:
        """--raw must not reveal SecretStr or unknown values when config is invalid.

        SecretStr fields are masked at source collection time. Unknown/typo'd
        fields are masked at display time to prevent secret leakage.
        """
        env = {
            "HERMETO_PIP__PROXY_LOGIN": "foo",
            "HERMETO_PIP__PROXY_PASSWORD": "s3cret-value",
            "HERMETO_PIP__PROXY_PASSWRD": "typo-leak",
        }
        with mock.patch.dict(os.environ, env):
            config_file.config = None
            result = runner.invoke(app, ["config", "--raw"])
        config_file.config = None

        assert result.exit_code == 0, result.output
        # SecretStr masked at source
        assert "s3cret-value" not in result.output
        assert "**********" in result.output
        # Unknown/typo'd field masked at display
        assert "typo-leak" not in result.output
        assert "<unrecognized field>" in result.output
        # Known non-secret field shown
        assert "proxy_login: foo" in result.output

    @pytest.mark.usefixtures("_clean_hermeto_env")
    def test_non_config_command_shows_hint_on_invalid_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-config commands fail with a hint to run 'hermeto config' for diagnosis."""
        monkeypatch.setenv("HERMETO_PIP__PROXY_LOGIN", "foo")

        config_file.config = None
        result = runner.invoke(app, ["fetch-deps", "gomod"])
        config_file.config = None

        assert result.exit_code == ExitError.ERR_INVALID_INPUT.value
        assert "hermeto config" in result.output.lower()


class TestFetchDeps:
    @pytest.mark.parametrize(
        "path_args, expect_source, expect_output",
        [
            (
                [],
                f"{{cwd}}/{DEFAULT_SOURCE}",
                f"{{cwd}}/{DEFAULT_OUTPUT}",
            ),
            (
                ["--source=./source/dir", "--output=./output/dir"],
                "{cwd}/source/dir",
                "{cwd}/output/dir",
            ),
            (
                ["--source={cwd}/source/dir", "--output={cwd}/output/dir"],
                "{cwd}/source/dir",
                "{cwd}/output/dir",
            ),
        ],
    )
    def test_specify_paths(
        self,
        path_args: list[str],
        expect_source: str,
        expect_output: str,
        tmp_cwd: Path,
    ) -> None:
        tmp_cwd.joinpath("source", "dir").mkdir(parents=True, exist_ok=True)

        source_abspath = expect_source.format(cwd=tmp_cwd)
        output_abspath = expect_output.format(cwd=tmp_cwd)
        expect_request = Request(
            source_dir=source_abspath,
            output_dir=output_abspath,
            packages=[{"type": "gomod"}],
        )

        path_args = [arg.format(cwd=tmp_cwd) for arg in path_args]

        with mock_fetch_deps(expect_request):
            invoke_expecting_success(app, ["fetch-deps", *path_args, "gomod"])

    @pytest.mark.parametrize(
        "path_args",
        [
            pytest.param(
                ["--source=no-such-dir"],
                id="source_does_not_exist",
            ),
            pytest.param(
                ["--source=/no-such-dir"],
                id="source_absolute_does_not_exist",
            ),
            pytest.param(
                ["--source=not-a-directory"],
                id="source_is_a_file",
            ),
            pytest.param(
                ["--output=not-a-directory"],
                id="output_is_a_file",
            ),
        ],
    )
    def test_invalid_paths(self, path_args: list[str], tmp_cwd: Path) -> None:
        tmp_cwd.joinpath("not-a-directory").touch()
        invoke_expecting_invalid_usage(app, ["fetch-deps", *path_args], ExitError.ERR_USAGE)

    def test_no_packages(self) -> None:
        invoke_expecting_invalid_usage(app, ["fetch-deps"], ExitError.ERR_USAGE)

    @pytest.mark.parametrize(
        "package_arg, expect_packages",
        [
            # specify a single basic package
            ("gomod", [{"type": "gomod"}]),
            ('{"type": "gomod"}', [{"type": "gomod"}]),
            ('[{"type": "gomod"}]', [{"type": "gomod"}]),
            # specify multiple packages
            (
                '[{"type": "gomod"}, {"type": "gomod", "path": "pkg_a"}]',
                [{"type": "gomod"}, {"type": "gomod", "path": "pkg_a"}],
            ),
            (
                dedent(
                    """
                    [
                        {"type": "gomod"},
                        {"type": "gomod", "path": "pkg_a"},
                        {"type": "gomod", "path": "pkg_b"}
                    ]
                    """
                ),
                [
                    {"type": "gomod"},
                    {"type": "gomod", "path": "pkg_a"},
                    {"type": "gomod", "path": "pkg_b"},
                ],
            ),
            # specify using a 'packages' key
            (
                '{"packages": [{"type": "gomod"}]}',
                [{"type": "gomod"}],
            ),
            (
                dedent(
                    """
                    {"packages": [
                        {"type": "gomod", "path": "pkg_a"},
                        {"type": "gomod", "path": "pkg_b"}
                    ]}
                    """
                ),
                [
                    {"type": "gomod", "path": "pkg_a"},
                    {"type": "gomod", "path": "pkg_b"},
                ],
            ),
            pytest.param(
                dedent(
                    """
                    [{"type": "rpm", "path": ".", "options": {"dnf": {
                        "some-very-long-repo-id-aarch64-rpms": {"gpgcheck": 0},
                        "some-very-long-repo-id-ppc64le-rpms": {"gpgcheck": 0},
                        "some-very-long-repo-id-x86_64-rpms": {"gpgcheck": 0},
                        "some-very-long-repo-id-s390x-rpms": {"gpgcheck": 0}
                    }}}
                    ]
                    """
                ),
                [
                    {
                        "type": "rpm",
                        "path": ".",
                        "options": {
                            "dnf": {
                                "some-very-long-repo-id-aarch64-rpms": {"gpgcheck": 0},
                                "some-very-long-repo-id-ppc64le-rpms": {"gpgcheck": 0},
                                "some-very-long-repo-id-x86_64-rpms": {"gpgcheck": 0},
                                "some-very-long-repo-id-s390x-rpms": {"gpgcheck": 0},
                            }
                        },
                    }
                ],
                id="very-long-input-string",
            ),
        ],
    )
    def test_specify_packages(
        self, package_arg: str, expect_packages: list[dict], tmp_cwd: Path
    ) -> None:
        tmp_cwd.joinpath("pkg_a").mkdir(exist_ok=True)
        tmp_cwd.joinpath("pkg_b").mkdir(exist_ok=True)

        expect_request = Request(
            source_dir=tmp_cwd / DEFAULT_SOURCE,
            output_dir=tmp_cwd / DEFAULT_OUTPUT,
            packages=expect_packages,
        )
        with mock_fetch_deps(expect_request):
            invoke_expecting_success(app, ["fetch-deps", package_arg])

    @pytest.mark.parametrize(
        "package_arg, expect_packages",
        [
            pytest.param(
                {"type": "gomod"},
                [{"type": "gomod"}],
                id="single-package",
            ),
            pytest.param(
                {"packages": [{"type": "gomod"}]},
                [{"type": "gomod"}],
                id="single-package-in-packages-key",
            ),
            pytest.param(
                {
                    "packages": [
                        {"type": "gomod", "path": "pkg_a"},
                        {"type": "gomod", "path": "pkg_b"},
                    ]
                },
                [
                    {"type": "gomod", "path": "pkg_a"},
                    {"type": "gomod", "path": "pkg_b"},
                ],
                id="multiple-packages",
            ),
        ],
    )
    def test_specifiy_packages_as_json_file(
        self,
        package_arg: dict,
        expect_packages: list[dict],
        tmp_cwd: Path,
    ) -> None:
        tmp_cwd.joinpath("pkg_a").mkdir(exist_ok=True)
        tmp_cwd.joinpath("pkg_b").mkdir(exist_ok=True)

        input_file = tmp_cwd.joinpath("input.json")
        input_file.write_text(json.dumps(package_arg))

        expect_request = Request(
            source_dir=tmp_cwd / DEFAULT_SOURCE,
            output_dir=tmp_cwd / DEFAULT_OUTPUT,
            packages=expect_packages,
        )

        with mock_fetch_deps(expect_request):
            invoke_expecting_success(app, ["fetch-deps", str(input_file)])

    @pytest.mark.parametrize(
        "package_arg, expect_error_lines, expected_error",
        [
            # Invalid JSON
            (
                "{notjson}",
                ["'PKG': Looks like JSON but is not valid JSON: '{notjson}'"],
                ExitError.ERR_USAGE,
            ),
            (
                "[notjson]",
                ["'PKG': Looks like JSON but is not valid JSON: '[notjson]'"],
                ExitError.ERR_USAGE,
            ),
            # Invalid package type
            (
                "idk",
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0",
                    "Requested backend type 'idk' doesn't match expected ones: 'bundler', 'cargo', 'generic', 'gomod', 'npm', 'pip', 'pnpm', 'rpm', 'uv', 'x-maven', 'yarn'",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '[{"type": "idk"}]',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0",
                    "Requested backend type 'idk' doesn't match expected ones: 'bundler', 'cargo', 'generic', 'gomod', 'npm', 'pip', 'pnpm', 'rpm', 'uv', 'x-maven', 'yarn'",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"packages": [{"type": "idk"}]}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0",
                    "Requested backend type 'idk' doesn't match expected ones: 'bundler', 'cargo', 'generic', 'gomod', 'npm', 'pip', 'pnpm', 'rpm', 'uv', 'x-maven', 'yarn'",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            # Missing package type
            (
                "{}",
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0",
                    "Unable to extract tag using discriminator 'type'",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '[{"type": "gomod"}, {}]',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 1",
                    "Unable to extract tag using discriminator 'type'",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"packages": [{}]}',
                [
                    "1 validation error for user input",
                    "packages -> 0",
                    "Unable to extract tag using discriminator 'type'",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            # Invalid path
            (
                '{"type": "gomod", "path": "/absolute"}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0 -> gomod -> path",
                    "Value error, path must be relative: /absolute",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"type": "gomod", "path": "weird/../subpath"}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0 -> gomod -> path",
                    "Value error, path contains ..: weird/../subpath",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"type": "gomod", "path": "suspicious-symlink"}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages",
                    "Value error, package path (a symlink?) leads outside source directory: suspicious-symlink",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"type": "gomod", "path": "no-such-dir"}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages",
                    "Value error, package path does not exist (or is not a directory): no-such-dir",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            # Extra fields
            (
                '{"type": "gomod", "what": "dunno"}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0 -> gomod -> what",
                    "Extra inputs are not permitted",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            # Invalid format using 'packages' key
            (
                '{"packages": "gomod"}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages",
                    "Input should be a valid list",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"packages": {"type":"gomod"}}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages",
                    "Input should be a valid list",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"packages": ["gomod"]}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "packages -> 0",
                    "Input should be a valid dictionary or object to extract fields from",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                '{"packages": [{"type": "gomod"}], "what": "dunno"}',
                [
                    "Error: InvalidInput: 1 validation error for user input",
                    "what",
                    "Extra inputs are not permitted",
                ],
                ExitError.ERR_INVALID_INPUT,
            ),
        ],
    )
    def test_invalid_packages(
        self,
        package_arg: str,
        expect_error_lines: list[str],
        expected_error: ExitError,
        tmp_cwd: Path,
    ) -> None:
        tmp_cwd.joinpath("suspicious-symlink").symlink_to("..")

        result = invoke_expecting_invalid_usage(app, ["fetch-deps", package_arg], expected_error)

        for pattern in expect_error_lines:
            assert_pattern_in_output(pattern, result.output)

    def test_invalid_input_json_file(self, tmp_cwd: Path) -> None:
        input_file = tmp_cwd.joinpath("input.json")
        input_file.write_text("}abc{")

        result = invoke_expecting_invalid_usage(
            app, ["fetch-deps", str(input_file)], ExitError.ERR_USAGE
        )
        assert_pattern_in_output(
            "'PKG': Looks like JSON file but is not valid JSON file", result.output
        )

    @pytest.mark.parametrize(
        "cli_args, expect_flags",
        [
            (["gomod"], {}),
            (["gomod", "--gomod-vendor"], {"gomod-vendor"}),
            (
                ['{"packages": [{"type":"gomod"}], "flags": ["gomod-vendor"]}'],
                {"gomod-vendor"},
            ),
            (
                [
                    '{"packages": [{"type":"gomod"}], "flags": ["gomod-vendor"]}',
                    "--gomod-vendor",
                ],
                {"gomod-vendor"},
            ),
            (
                [
                    "gomod",
                    "--gomod-vendor",
                    "--gomod-vendor-check",
                    "--cgo-disable",
                    "--force-gomod-tidy",
                ],
                {
                    "gomod-vendor",
                    "gomod-vendor-check",
                    "cgo-disable",
                    "force-gomod-tidy",
                },
            ),
            (
                [
                    '{"packages": [{"type":"gomod"}], "flags": ["gomod-vendor", "cgo-disable"]}',
                    "--gomod-vendor-check",
                    "--force-gomod-tidy",
                ],
                {
                    "gomod-vendor",
                    "gomod-vendor-check",
                    "cgo-disable",
                    "force-gomod-tidy",
                },
            ),
            (
                [
                    '{"packages": [{"type":"gomod"}]}',
                    "--dev-package-managers",
                ],
                {"dev-package-managers"},
            ),
        ],
    )
    def test_specify_flags(
        self, cli_args: list[str], expect_flags: set[str], tmp_cwd: Path
    ) -> None:
        expect_request = Request(
            source_dir=tmp_cwd / DEFAULT_SOURCE,
            output_dir=tmp_cwd / DEFAULT_OUTPUT,
            packages=[{"type": "gomod"}],
            flags=frozenset(expect_flags),
        )
        with mock_fetch_deps(expect_request):
            invoke_expecting_success(app, ["fetch-deps", *cli_args])

    @pytest.mark.parametrize(
        "cli_args, expect_error, expected_error",
        [
            (["gomod", "--no-such-flag"], "No such option: --no-such-flag", ExitError.ERR_USAGE),
            (
                ['{"packages": [{"type": "gomod"}], "flags": "not-a-list"}'],
                "Input should be a valid list",
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                ['{"packages": [{"type": "gomod"}], "flags": {"dict": "no-such-flag"}}'],
                "Input should be a valid list",
                ExitError.ERR_INVALID_INPUT,
            ),
            (
                ['{"packages": [{"type": "gomod"}], "flags": ["no-such-flag"]}'],
                "Input should be 'cgo-disable', 'dev-package-managers', 'force-gomod-tidy', 'gomod-vendor' or 'gomod-vendor-check'",
                ExitError.ERR_INVALID_INPUT,
            ),
        ],
    )
    def test_invalid_flags(
        self, cli_args: list[str], expect_error: str, expected_error: ExitError
    ) -> None:
        result = invoke_expecting_invalid_usage(app, ["fetch-deps", *cli_args], expected_error)
        assert_pattern_in_output(expect_error, result.output)

    @pytest.mark.parametrize(
        "request_output",
        [
            RequestOutput.empty(),
            RequestOutput.from_obj_list(
                components=[
                    Component(
                        name="cool-package",
                        version="v1.0.0",
                        purl="pkg:generic/cool-package@v1.0.0",
                        type="library",
                    )
                ],
                environment_variables=[
                    EnvironmentVariable(name="GOMOD_SOMETHING", value="yes"),
                ],
                project_files=[],
            ),
        ],
    )
    def test_write_json_output(
        self,
        request_output: RequestOutput,
        tmp_cwd: Path,
    ) -> None:
        with mock_fetch_deps(output=request_output):
            invoke_expecting_success(app, ["fetch-deps", "gomod"])

        build_config_path = tmp_cwd / DEFAULT_OUTPUT / ".build-config.json"
        sbom_path = tmp_cwd / DEFAULT_OUTPUT / "bom.json"

        written_build_config = BuildConfig.model_validate_json(build_config_path.read_text())
        written_sbom = Sbom.model_validate_json(sbom_path.read_text())

        assert written_build_config == request_output.build_config
        assert written_sbom == request_output.generate_sbom()

    @pytest.mark.parametrize(
        "request_output",
        [
            RequestOutput.empty(),
            RequestOutput.from_obj_list(
                components=[
                    Component(
                        name="cool-package",
                        version="v1.0.0",
                        purl="pkg:generic/cool-package@v1.0.0",
                        type="library",
                    )
                ],
                environment_variables=[
                    EnvironmentVariable(name="GOMOD_SOMETHING", value="yes"),
                ],
                project_files=[],
            ),
        ],
    )
    @mock.patch("hermeto.core.models.sbom.spdx_now", return_value=SPDX_EPOCH_STRFTIME)
    def test_write_json_output_spdx(
        self,
        mock_spdx_now: str,
        request_output: RequestOutput,
        tmp_cwd: Path,
    ) -> None:
        with mock_fetch_deps(output=request_output):
            invoke_expecting_success(app, ["fetch-deps", "--sbom-output-type", "spdx", "gomod"])

        build_config_path = tmp_cwd / DEFAULT_OUTPUT / ".build-config.json"
        sbom_path = tmp_cwd / DEFAULT_OUTPUT / "bom.json"

        written_build_config = BuildConfig.model_validate_json(build_config_path.read_text())
        sbom_text = sbom_path.read_text()
        written_sbom = SPDXSbom.model_validate_json(sbom_text)

        assert written_build_config == request_output.build_config
        assert written_sbom == request_output.generate_sbom().to_spdx("NOASSERTION")

    def test_delete_existing_deps_dir(self, tmp_cwd: Path) -> None:
        ouput_dir = tmp_cwd / DEFAULT_OUTPUT
        pip_deps_dir = ouput_dir / "deps" / "pip"
        unrelated_dir = ouput_dir / "unrelated_dir"

        pip_deps_dir.mkdir(parents=True)
        unrelated_dir.mkdir()
        (pip_deps_dir / "some-pip-file.py").touch()

        with mock_fetch_deps(output=RequestOutput.empty()):
            invoke_expecting_success(app, ["fetch-deps", "pip"])

        assert pip_deps_dir.exists() is False
        assert unrelated_dir.exists() is True
        assert (ouput_dir / "bom.json").exists() is True
        assert (ouput_dir / ".build-config.json").exists() is True


def env_file_as_json(for_output_dir: Path) -> str:
    gocache = f'{{"name": "GOCACHE", "value": "{for_output_dir}/deps/gomod"}}'
    gosumdb = '{"name": "GOSUMDB", "value": "off"}'
    return f"[{gocache}, {gosumdb}]\n"


def env_file_as_env(for_output_dir: Path) -> str:
    return dedent(
        f"""
        export GOCACHE={for_output_dir}/deps/gomod
        export GOSUMDB=off
        """
    ).lstrip()


class TestGenerateEnv:
    ENV_VARS = [
        {"name": "GOCACHE", "value": "${output_dir}/deps/gomod"},
        {"name": "GOSUMDB", "value": "off"},
    ]

    @pytest.fixture
    def tmp_cwd_as_output_dir(self, tmp_cwd: Path) -> Path:
        """Change working directory to a tmpdir and write .build-config.json into it."""
        build_config = BuildConfig(environment_variables=self.ENV_VARS, project_files=[])
        tmp_cwd.joinpath(".build-config.json").write_text(build_config.model_dump_json())
        return tmp_cwd

    @pytest.mark.parametrize("use_relative_path", [True, False])
    @pytest.mark.parametrize(
        "extra_args, make_output, output_file",
        [
            ([], env_file_as_json, None),
            (["--format=env"], env_file_as_env, None),
            ([f"--output={APP_NAME}-env.json"], env_file_as_json, f"{APP_NAME}-env.json"),
            ([f"--output={APP_NAME}.env"], env_file_as_env, f"{APP_NAME}.env"),
            ([f"--output={APP_NAME}-env.sh"], env_file_as_env, f"{APP_NAME}-env.sh"),
            (["--format=json", f"--output={APP_NAME}.env"], env_file_as_json, f"{APP_NAME}.env"),
        ],
    )
    def test_generate_env(
        self,
        extra_args: list[str],
        make_output: Callable[[Path], str],
        output_file: str | None,
        use_relative_path: bool,
        tmp_cwd_as_output_dir: Path,
    ) -> None:
        if use_relative_path:
            from_output_dir = "."
        else:
            from_output_dir = str(tmp_cwd_as_output_dir)

        result = invoke_expecting_success(app, ["generate-env", from_output_dir, *extra_args])

        expect_output = make_output(tmp_cwd_as_output_dir)
        if output_file is None:
            assert result.output == expect_output
        else:
            assert result.output == ""
            assert Path(output_file).read_text() == expect_output

    @pytest.mark.parametrize("fmt", ["env", "json"])
    @pytest.mark.parametrize(
        "for_output_dir, expect_output_dir",
        [
            ("relative/dir", "{cwd}/relative/dir"),
            ("/absolute/dir", "/absolute/dir"),
        ],
    )
    def test_generate_for_different_output_dir(
        self,
        fmt: str,
        for_output_dir: str,
        expect_output_dir: str,
        tmp_cwd_as_output_dir: Path,
    ) -> None:
        result = invoke_expecting_success(
            app,
            [
                "generate-env",
                str(tmp_cwd_as_output_dir),
                "--for-output-dir",
                for_output_dir,
                "--format",
                fmt,
            ],
        )

        resolved_output_dir = Path(expect_output_dir.format(cwd=tmp_cwd_as_output_dir))
        if fmt == "env":
            expect_output = env_file_as_env(resolved_output_dir)
        else:
            expect_output = env_file_as_json(resolved_output_dir)

        assert result.stdout == expect_output

    def test_invalid_format(self) -> None:
        # Note: .sh is a recognized suffix, but the --format option accepts only 'json' and 'env'
        invoke_expecting_invalid_usage(app, ["generate-env", ".", "-f", "sh"], ExitError.ERR_USAGE)

    def test_unsupported_suffix(self, caplog: pytest.LogCaptureFixture) -> None:
        result = invoke_expecting_invalid_usage(
            app, ["generate-env", ".", "-o", "env.yaml"], ExitError.ERR_UNSUPPORTED_FEATURE
        )

        msg = "Cannot determine envfile format, unsupported suffix: yaml"
        assert msg in result.output
        assert "  Please use one of the supported suffixes: " in result.output

        # Error message should also be logged, but the extra info should not
        assert msg in caplog.text
        assert "  Please use one of the supported suffixes: " not in caplog.text


class TestInjectFiles:
    @pytest.fixture
    def tmp_cwd_as_output_dir(self, tmp_cwd: Path) -> Path:
        """Change working directory to a tmpdir and write .build-config.json into it.

        Also create one of the project files in the output to test overwriting vs. creating.
        """
        tmp_cwd.joinpath("requirements.txt").touch()
        project_files = [
            {
                "abspath": tmp_cwd / "requirements.txt",
                "template": "foo @ file://${output_dir}/deps/pip/foo.tar.gz",
            },
            {
                "abspath": tmp_cwd / "some-dir" / "requirements-extra.txt",
                "template": "bar @ file://${output_dir}/deps/pip/bar.tar.gz",
            },
        ]
        build_config = BuildConfig(environment_variables=[], project_files=project_files)
        tmp_cwd.joinpath(".build-config.json").write_text(build_config.model_dump_json())
        return tmp_cwd

    @pytest.mark.parametrize("for_output_dir", [None, "/hermeto/output"])
    def test_inject_files(
        self,
        for_output_dir: str | None,
        tmp_cwd_as_output_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        tmp_path = tmp_cwd_as_output_dir

        if not for_output_dir:
            invoke_expecting_success(app, ["inject-files", str(tmp_path)])
        else:
            invoke_expecting_success(
                app, ["inject-files", str(tmp_path), "--for-output-dir", for_output_dir]
            )

        expect_output_dir = for_output_dir or tmp_path

        assert (
            tmp_path.joinpath("requirements.txt").read_text()
            == f"foo @ file://{expect_output_dir}/deps/pip/foo.tar.gz"
        )
        assert (
            tmp_path.joinpath("some-dir/requirements-extra.txt").read_text()
            == f"bar @ file://{expect_output_dir}/deps/pip/bar.tar.gz"
        )

        assert f"Overwriting {tmp_path / 'requirements.txt'}" in caplog.text
        assert f"Creating {tmp_path / 'some-dir' / 'requirements-extra.txt'}" in caplog.text


class TestMergeSboms:
    # Below is a high-level description of tests defined in this class.
    #
    # Feature: user-input errors are handled gracefully.
    #     Scenario outine: a user tries to merge SBOMs, but does not provide correct SBOM files.
    #     # A user can merge SBOMs with "hermeto merge-sboms" subcommand.
    #         When a user invokes "hermeto merge-sboms" with "incorrect_arguments"
    #         Then a user sees "error_pattern" in cacho2 response
    #     Examples:
    #             | incorrect_arguments         | error_message             |
    #             | no files                    | Missing argument          |
    #             | single file                 | Need at least two         |
    #             | same file multiple times    | Need at least two         |
    #             | not a JSON among some JSONS | does not look like        |
    #             | unsupported SBOM format     | a valid Hermeto SBOM       |
    #
    # Feature: user can merge SBOMS with a CLI command.
    #     Scenario outline: a user can merge several SBOMs.
    #         When a user invokes "hermeto merge-sboms" with "some_sbom_filenames"
    #         Then hermeto exits with return code of success.
    #     Examples:
    #             | some_sbom_filenames         |
    #             | two valid file names        |
    #             | three valid file names      |
    #
    #     Scenario outline: a user can merge several SBOMs and save results to a file.
    #         When a user invokes "hermeto merge-sboms -o tempfile" with "some_sbom_filenames".
    #         Then hermeto exits with return code of success.
    #          And tempfile contains merge result.
    #     Examples:
    #             | some_sbom_filenames         |
    #             | two valid file names        |
    #             | three valid file names      |
    @pytest.mark.parametrize(
        "sbom_files_to_merge, pattern, expected_error",
        [
            pytest.param([], "Missing argument", ExitError.ERR_USAGE, id="no_files"),
            pytest.param(
                ["./tests/unit/data/sboms/hermeto.bom.json"],
                "Need at least two",
                ExitError.ERR_INVALID_INPUT,
                id="single_file",
            ),
            pytest.param(
                [
                    "./tests/unit/data/sboms/hermeto.bom.json",
                    "./tests/unit/data/sboms/hermeto.bom.json",
                ],
                "Need at least two",
                ExitError.ERR_INVALID_INPUT,
                id="same_file_twice",
            ),
            pytest.param(
                ["./tests/unit/data/sboms/hermeto.bom.json", "./README.md"],
                "does not look like",
                ExitError.ERR_UNEXPECTED_FORMAT,
                id="non_json_file",
            ),
            pytest.param(
                [
                    "./tests/unit/data/sboms/hermeto.bom.json",
                    "./tests/unit/data/sboms/syft.bom.json",
                ],
                f"a valid {APP_NAME} SBOM",
                ExitError.ERR_UNEXPECTED_FORMAT,
                id="non_hermeto_sbom",
            ),
        ],
    )
    def test_merge_sboms_error(
        self,
        sbom_files_to_merge: list[str],
        pattern: str,
        expected_error: ExitError,
    ) -> None:
        result = invoke_expecting_invalid_usage(
            app, ["merge-sboms", *sbom_files_to_merge], expected_error
        )
        assert pattern in result.output

    @pytest.mark.parametrize(
        "sbom_files_to_merge, extra_args",
        [
            pytest.param(
                [
                    "./tests/unit/data/sboms/hermeto.bom.json",
                    "./tests/unit/data/sboms/hermeto_gomod.bom.json",
                ],
                [],
                id="merge_our_own_cyclonedx",
            ),
            pytest.param(
                [
                    "./tests/unit/data/sboms/hermeto.bom.json",
                    "./tests/unit/data/sboms/hermeto_gomod.bom.json",
                    "./tests/unit/data/sboms/hermeto_gomod_nodeps.bom.json",
                ],
                [],
                id="merge_our_own_cyclonedx_more",
            ),
            pytest.param(
                [
                    "./tests/unit/data/sboms/hermeto.bom.spdx.json",
                    "./tests/unit/data/sboms/something.simple0.100.0.spdx.pretty.json",
                ],
                ["--sbom-output-type", "spdx"],
                id="spdx_format",
            ),
            pytest.param(
                [
                    "./tests/unit/data/sboms/hermeto.bom.json",
                    "./tests/unit/data/sboms/syft.bom.spdx.json",
                ],
                ["--sbom-output-type", "spdx"],
                id="merge_mixed_format",
            ),
        ],
    )
    def test_a_user_can_successfully_save_sboms_merge_results_to_a_file(
        self,
        request: pytest.FixtureRequest,
        sbom_files_to_merge: list[str],
        extra_args: list[str],
    ) -> None:
        prefix = f"{APP_NAME}-{Path(__file__).stem}-{request.node.callspec.id}-"
        with tempfile.NamedTemporaryFile(prefix=prefix) as fp:
            invoke_expecting_success(
                app,
                ["merge-sboms", "-o", fp.name, *extra_args, *sbom_files_to_merge],
            )
            assert Path(fp.name).lstat().st_size > 0, "SBOM failed to be written to output file!"


def test_project_options(tmp_cwd: Path) -> None:
    for name in ("api", "worker"):
        (tmp_cwd / name).mkdir()
    with mock_fetch_deps() as fetch:
        invoke_expecting_success(
            app,
            [
                "fetch-deps",
                "--path",
                "api",
                "pip",
                "--requirements-file",
                "a.txt",
                "--path",
                "worker",
                "--requirements-file",
                "b.txt",
            ],
        )
    fetch.assert_called_once()
    projects = fetch.call_args.args[0].pip_packages
    assert [p.path for p in projects] == [Path("api"), Path("worker")]
    for project in projects:
        assert project.requirements_files == [Path("a.txt"), Path("b.txt")]
        assert project.requirements_build_files is None


@pytest.mark.parametrize(
    "args",
    [
        ["fetch-deps", "pip", "--workspace", "web"],
        ["fetch-deps", '{"type":"gomod"}', "--path", "."],
        ["fetch-deps", "request", "--path", "."],
        ["fetch-deps", '{"packages":[{"type":"pip"}],"backend_options":{"rpm":{}}}'],
        ["fetch-deps", '{"packages":[{"type":"rpm"}],"backend_options":{"rpm":{"dnf":null}}}'],
        ["prepare", "pip", "--env-file", "missing/build.env"],
        ["prepare", "pip", "--env-file", "missing/../build.env"],
        ["prepare", "pip", "--output", "new.env", "--env-file", "new.env"],
        ["prepare", "pip", "--env-file", "request/build.env"],
        ["prepare", "pip", "--env-file", ".", "--env-format", "env"],
        ["prepare", "pip", "--env-file", "hermeto-output/bom.json"],
        ["prepare", "pip", "--env-file", "hermeto-output/.build-config.json"],
        ["prepare", "pip", "--env-file", "hermeto-output/deps/test.env"],
    ],
)
def test_invalid_options_preserve_output(tmp_cwd: Path, args: CliArgs) -> None:
    (tmp_cwd / "request").write_text('{"type":"pip"}')
    marker = tmp_cwd / DEFAULT_OUTPUT / "deps" / "keep"
    marker.parent.mkdir(parents=True)
    marker.touch()
    with mock_fetch_deps() as fetch:
        invoke_expecting_invalid_usage(app, args, ExitError.ERR_INVALID_INPUT)
    fetch.assert_not_called()
    assert marker.exists()


@pytest.mark.parametrize("as_file", [True, False])
def test_scoped_options(tmp_cwd: Path, as_file: bool) -> None:
    (tmp_cwd / "worker").mkdir()
    raw = json.dumps(
        {
            "packages": [
                {"type": "gomod"},
                {"type": "gomod", "cgo_disable": True},
                {"type": "gomod", "path": "worker", "cgo_disable": False},
                {"type": "rpm"},
            ],
            "backend_options": {"rpm": {"dnf": {}}},
        }
    )
    if as_file:
        (tmp_cwd / "request").write_text(raw)
        raw = "request"
    with mock_fetch_deps() as fetch:
        invoke_expecting_success(app, ["fetch-deps", raw, "--cgo-disable"])
    request = fetch.call_args.args[0]
    assert [p.cgo_disable for p in request.gomod_packages] == [True, False]
    assert request.backend_options.model_dump(exclude_unset=True) == {"rpm": {"dnf": {}}}


def test_prepare_injection(tmp_cwd: Path) -> None:
    target = tmp_cwd / "mount"
    with mock_fetch_deps(), mock.patch("hermeto.interface.cli.inject_files_post") as inject:
        invoke_expecting_success(app, ["prepare", "gomod"])
        inject.assert_not_called()
        assert (tmp_cwd / DEFAULT_OUTPUT / "hermeto.env").is_file()
        invoke_expecting_success(
            app,
            [
                "prepare",
                "gomod",
                "--inject-files",
                "--for-output-dir",
                str(target),
                "--env-file",
                "environment",
                "--env-format",
                "json",
            ],
        )
        inject.assert_called_once_with(
            from_output_dir=tmp_cwd / DEFAULT_OUTPUT, for_output_dir=target, options=None
        )
        assert json.loads((tmp_cwd / "environment").read_text()) == []


def test_prepare_stops_on_injection_error(tmp_cwd: Path) -> None:
    env = tmp_cwd / "old.env"
    env.write_text("old")
    with (
        mock_fetch_deps(),
        mock.patch("hermeto.interface.cli.inject_files_post", side_effect=InvalidInput("failed")),
    ):
        invoke_expecting_invalid_usage(
            app,
            ["prepare", "gomod", "--inject-files", "--env-file", str(env)],
            ExitError.ERR_INVALID_INPUT,
        )
    assert env.read_text() == "old"


def test_injection_overrides(tmp_cwd: Path) -> None:
    (tmp_cwd / "deps/rpm/x86_64/baseos").mkdir(parents=True)
    config = tmp_cwd / ".build-config.json"
    saved = {"rpm": {"dnf": {"baseos": {"enabled": "1", "gpgcheck": "1"}}}}
    original = BuildConfig(
        environment_variables=[], project_files=[], options=saved
    ).model_dump_json()
    config.write_text(original)
    overrides = tmp_cwd / "options"
    args = ["inject-files", ".", "--backend-options", str(overrides)]
    with mock.patch("hermeto.interface.cli.inject_files_post") as inject:
        overrides.write_text('{"rpm":{"dnf":{"unknown":{}}}}')
        invoke_expecting_invalid_usage(app, args, ExitError.ERR_INVALID_INPUT)
        inject.assert_not_called()
        overrides.write_text('{"rpm":{"dnf":{"baseos":{"enabled":"0"}}}}')
        invoke_expecting_success(app, args)
        assert inject.call_args.kwargs["options"]["rpm"]["dnf"]["baseos"] == {
            "enabled": "0",
            "gpgcheck": "1",
        }
    assert config.read_text() == original


@pytest.mark.parametrize("explicit", [None, {}, {"baseos": {"enabled": "0"}}])
def test_rpm_request_options(tmp_cwd: Path, explicit: DnfOptions | None) -> None:
    source = tmp_cwd / "src"
    source.mkdir()
    (source / "rpms.lock.yaml").write_text(
        "lockfileVersion: 1\nlockfileVendor: redhat\narches: []\n"
    )
    legacy = {"baseos": {"gpgcheck": "1"}}
    data = {
        "packages": [{"type": "rpm", "options": {"dnf": legacy}}],
        "backend_options": {"rpm": {} if explicit is None else {"dnf": explicit}},
    }
    invoke_expecting_success(app, ["fetch-deps", "--source", "src", json.dumps(data)])
    config = json.loads((tmp_cwd / DEFAULT_OUTPUT / ".build-config.json").read_text())
    assert config["options"]["rpm"]["dnf"] == (legacy if explicit is None else explicit)


@pytest.mark.parametrize("level,progress", [("DEBUG", True), ("INFO", True), ("WARNING", False)])
def test_summary_output(tmp_cwd: Path, level: str, progress: bool) -> None:
    source = tmp_cwd / "src"
    source.mkdir()
    (source / "custom").write_text('metadata: {version: "1.0"}\nartifacts: []\n')
    logger = logging.getLogger("hermeto")
    with mock.patch.object(logger, "handlers", []), mock.patch.object(logger, "propagate", False):
        result = invoke_expecting_success(
            app,
            [
                "--log-summary",
                "--log-level",
                level,
                "prepare",
                "--source",
                "src",
                "generic",
                "--lockfile",
                "custom",
            ],
        )
        assert ("Fetching generic dependencies" in result.output) == progress
        assert ("Fetched generic dependencies" in result.output) == progress
        assert "Reading generic lockfile" not in result.output
        assert not logger.handlers[0].filters


def test_prepare_fetch_option_parity() -> None:
    group = typer.main.get_command(app)
    assert isinstance(group, typer.core.TyperGroup)
    commands = group.commands
    fetch = commands["fetch-deps"]
    prepare = commands["prepare"]
    shared = {p.name: p for p in prepare.params}
    for param in fetch.params:
        other = shared[param.name]
        assert param.opts == other.opts
        assert param.default == other.default
        assert param.required == other.required
        assert param.multiple == other.multiple


def test_summary_cleanup_and_failure(tmp_cwd: Path) -> None:
    (tmp_cwd / DEFAULT_OUTPUT / "deps").mkdir(parents=True)
    logger = logging.getLogger("hermeto")
    with mock.patch.object(logger, "handlers", []), mock.patch.object(logger, "propagate", False):
        result = runner.invoke(
            app, ["--log-level", "DEBUG", "--log-summary", "fetch-deps", "generic"]
        )
        assert result.exit_code != 0
        assert "Removing existing deps directory" not in result.output
        assert "Failed to fetch generic dependencies" in result.output
        assert not logger.handlers[0].filters


@pytest.mark.parametrize(
    "terminal, args, summary",
    [
        (True, [], True),
        (False, [], False),
        (True, ["--no-log-summary"], False),
        (True, ["--log-level", "DEBUG"], False),
        (False, ["--log-summary"], True),
    ],
)
def test_fetch_logging_default(tmp_cwd: Path, terminal: bool, args: CliArgs, summary: bool) -> None:
    with mock.patch("hermeto.interface.cli.sys") as system, mock_fetch_deps() as fetch:
        system.stderr.isatty.return_value = terminal
        invoke_expecting_success(app, [*args, "fetch-deps", "gomod"])
    assert fetch.call_args.kwargs.get("summary", False) is summary


def test_mixed_backend_options(tmp_cwd: Path) -> None:
    source = tmp_cwd / "src"
    source.mkdir()
    (source / "rpms.lock.yaml").write_text(
        "lockfileVersion: 1\nlockfileVendor: redhat\narches: []\n"
    )
    options = {"rpm": {"dnf": {"baseos": {"enabled": "1"}}}}
    data = {
        "packages": [{"type": "gomod", "cgo_disable": False}, {"type": "rpm"}, {"type": "generic"}],
        "flags": ["cgo-disable"],
        "backend_options": options,
    }
    go = mock.Mock(
        return_value=RequestOutput.from_obj_list(
            [Component(name="api", purl="pkg:golang/api")],
            environment_variables=[EnvironmentVariable(name="GOCACHE", value="cache")],
        )
    )
    generic = mock.Mock(
        return_value=RequestOutput.from_obj_list(
            [Component(name="artifact", purl="pkg:generic/artifact")]
        )
    )
    with mock.patch.dict("hermeto.core.resolver._package_managers", gomod=go, generic=generic):
        invoke_expecting_success(app, ["fetch-deps", "--source", "src", json.dumps(data)])
    assert go.call_args.args[0].gomod_packages[0].cgo_disable is False
    dest = tmp_cwd / DEFAULT_OUTPUT
    config = json.loads((dest / ".build-config.json").read_text())
    assert config["options"] == options
    assert config["environment_variables"] == [{"name": "GOCACHE", "value": "cache"}]
    sbom = json.loads((dest / "bom.json").read_text())
    assert {component["name"] for component in sbom["components"]} == {"api", "artifact"}


def test_inject_arch_specific_repo(tmp_cwd: Path) -> None:
    rpm = tmp_cwd / "deps/rpm"
    (rpm / "x86_64/baseos").mkdir(parents=True)
    (rpm / "aarch64/appstream").mkdir(parents=True)
    (tmp_cwd / ".build-config.json").write_text(
        RequestOutput.empty().build_config.model_dump_json()
    )
    (tmp_cwd / "options.json").write_text('{"rpm":{"dnf":{"baseos":{"enabled":"0"}}}}')
    with mock.patch("hermeto.core.package_managers.rpm.main._createrepo"):
        invoke_expecting_success(app, ["inject-files", ".", "--backend-options", "options.json"])
    x86 = ConfigParser()
    x86.read(rpm / "x86_64/repos.d/hermeto.repo")
    assert x86["baseos"]["enabled"] == "0"
    arm = ConfigParser()
    arm.read(rpm / "aarch64/repos.d/hermeto.repo")
    assert arm.sections() == ["appstream"]
    assert "enabled" not in arm["appstream"]


def test_prepare_matches_separate_commands(tmp_cwd: Path) -> None:
    project = tmp_cwd / "project.conf"
    output = RequestOutput.from_obj_list(
        [Component(name="api", purl="pkg:golang/api")],
        environment_variables=[
            EnvironmentVariable(name="GOCACHE", value="${output_dir}/deps/gomod")
        ],
        project_files=[ProjectFile(abspath=project, template="${output_dir}/deps")],
    )
    target = ["--for-output-dir", "/mount"]
    with mock_fetch_deps(output=output):
        invoke_expecting_success(app, ["fetch-deps", "gomod", "--output", "separate"])
        invoke_expecting_success(app, ["inject-files", "separate", *target])
        invoke_expecting_success(
            app, ["generate-env", "separate", *target, "-o", "separate/hermeto.env"]
        )
        expected = project.read_text()
        project.unlink()
        invoke_expecting_success(
            app, ["prepare", "gomod", "--output", "combined", "--inject-files", *target]
        )
    assert project.read_text() == expected == "/mount/deps"
    for name in ("hermeto.env", ".build-config.json", "bom.json"):
        assert (tmp_cwd / "combined" / name).read_bytes() == (
            tmp_cwd / "separate" / name
        ).read_bytes()


def test_rpm_override_case_and_literal_percent(tmp_cwd: Path) -> None:
    arch = tmp_cwd / "deps/rpm/x86_64"
    (arch / "baseos").mkdir(parents=True)
    config = BuildConfig(
        environment_variables=[],
        project_files=[],
        options={"rpm": {"dnf": {"baseos": {"enabled": 1}}}},
    )
    (tmp_cwd / ".build-config.json").write_text(config.model_dump_json())
    (tmp_cwd / "options.json").write_text(
        '{"rpm":{"dnf":{"baseos":{"ENABLED":0,"name":"100% local"}}}}'
    )
    with mock.patch("hermeto.core.package_managers.rpm.main._createrepo"):
        invoke_expecting_success(app, ["inject-files", ".", "--backend-options", "options.json"])
    repo = ConfigParser(interpolation=None)
    repo.read(arch / "repos.d/hermeto.repo")
    assert repo["baseos"]["enabled"] == "0"
    assert repo["baseos"]["name"] == "100% local"


def test_conflicting_rpm_overrides_preserve_project(tmp_cwd: Path) -> None:
    (tmp_cwd / "deps/rpm/x86_64/baseos").mkdir(parents=True)
    project = tmp_cwd / "project"
    project.write_text("original")
    config = BuildConfig(
        environment_variables=[],
        project_files=[ProjectFile(abspath=project, template="changed")],
    )
    (tmp_cwd / ".build-config.json").write_text(config.model_dump_json())
    (tmp_cwd / "options.json").write_text('{"rpm":{"dnf":{"baseos":{"enabled":1,"ENABLED":0}}}}')
    invoke_expecting_invalid_usage(
        app, ["inject-files", ".", "--backend-options", "options.json"], ExitError.ERR_INVALID_INPUT
    )
    assert project.read_text() == "original"


def test_classic_workspace_preserves_dependencies(tmp_cwd: Path) -> None:
    (tmp_cwd / "yarn.lock").write_text("# yarn lockfile v1\n")
    deps = tmp_cwd / DEFAULT_OUTPUT / "deps"
    deps.mkdir(parents=True)
    with mock_fetch_deps() as fetch:
        invoke_expecting_invalid_usage(
            app, ["fetch-deps", "yarn", "--workspace", "web"], ExitError.ERR_INVALID_INPUT
        )
    fetch.assert_not_called()
    assert deps.exists()

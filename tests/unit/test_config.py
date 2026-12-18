# SPDX-License-Identifier: GPL-3.0-only
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

import hermeto.core.config as config_module

DEFAULT_CONCURRENCY = config_module.RuntimeSettings.model_fields["concurrency_limit"].default


@pytest.fixture(autouse=True)
def reset_config_singleton() -> Generator[None, None, None]:
    """Reset the global config before and after a test."""
    config_module.config = None
    yield
    config_module.config = None


@pytest.fixture
def tmp_home_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a tmp_path which is HOME and the CWD."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write_yaml_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data))


def test_normalize_config_structure(caplog: pytest.LogCaptureFixture) -> None:
    """Test that all legacy flat fields are migrated to the new namespaced structure."""
    legacy_config = {
        "goproxy_url": "https://custom.proxy",
        "gomod_download_max_tries": 10,
        "default_environment_variables": {"gomod": {"GOPROXY": "off"}},
        "requests_timeout": 600,
        "subprocess_timeout": 7200,
        "concurrency_limit": 10,
        "allow_yarnberry_processing": False,
        "ignore_pip_dependencies_crates": True,
    }

    config = config_module.Config.model_validate(legacy_config)

    assert config.gomod.proxy_url == "https://custom.proxy"
    assert config.gomod.download_max_tries == 10
    assert config.gomod.environment_variables == {"GOPROXY": "off"}
    assert config.http.read_timeout == 600
    assert config.runtime.subprocess_timeout == 7200
    assert config.runtime.concurrency_limit == 10
    assert config.yarn.enabled is False
    assert config.pip.ignore_dependencies_crates is True
    assert "is deprecated" in caplog.text


def test_migrate_http_timeout(caplog: pytest.LogCaptureFixture) -> None:
    """Test that http.timeout is migrated to http.read_timeout."""
    config = config_module.Config.model_validate({"http": {"timeout": 123}})
    assert config.http.read_timeout == 123
    assert "Config option 'http.timeout' is deprecated" in caplog.text


def test_deprecated_field_removed_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Test that gomod_strict_vendor is removed and logs a deprecation warning."""
    config = config_module.Config.model_validate({"gomod_strict_vendor": True})

    assert config is not None
    assert "gomod_strict_vendor" in caplog.text
    assert "no longer has any effect" in caplog.text


def test_namespaced_fields_take_precedence_over_legacy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that new namespaced fields take precedence over legacy flat fields."""
    config = config_module.Config.model_validate(
        {
            "concurrency_limit": 5,
            "runtime": {"concurrency_limit": 10},
        }
    )

    assert config.runtime.concurrency_limit == 10
    assert "Both 'concurrency_limit' and 'runtime.concurrency_limit' are set" in caplog.text


def test_env_overrides_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that environment variables override defaults (V2 format)."""
    override_concurrency = DEFAULT_CONCURRENCY + 1
    monkeypatch.setenv("HERMETO_RUNTIME__CONCURRENCY_LIMIT", str(override_concurrency))

    config = config_module.get_config()
    assert config.runtime.concurrency_limit == override_concurrency


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        ("5", 5, 5),
        ("false", True, False),
        ("true", False, True),
        ("https://example.com", "", "https://example.com"),
        ("invalid", True, "invalid"),
    ],
)
def test_coerce_scalar_value(value: str, default: Any, expected: Any) -> None:
    assert config_module._coerce_scalar_value(value, default) == expected


@pytest.mark.parametrize("config_file_path", config_module.CONFIG_FILE_PATHS)
def test_config_files_override_defaults(tmp_home_cwd: Path, config_file_path: str) -> None:
    """Test that each configured file path can override default values."""
    override_concurrency = DEFAULT_CONCURRENCY + 1
    config_path = Path(config_file_path).expanduser()
    _write_yaml_config(config_path, {"runtime": {"concurrency_limit": override_concurrency}})

    config = config_module.get_config()
    assert config.runtime.concurrency_limit == override_concurrency


def test_cli_config_file_overrides_defaults(tmp_home_cwd: Path) -> None:
    """Test that CLI-provided config file overrides defaults."""
    cli_concurrency = DEFAULT_CONCURRENCY + 1
    cli_config_path = tmp_home_cwd / "cli_config.yaml"
    _write_yaml_config(cli_config_path, {"runtime": {"concurrency_limit": cli_concurrency}})

    config_module.set_config(cli_config_path)

    config = config_module.get_config()
    assert config.runtime.concurrency_limit == cli_concurrency


@pytest.mark.parametrize(
    "proxy_url",
    [
        "https://proxy.golang.org,direct",
        "https://proxy.example.com|https://proxy.golang.org|direct",
        "https://proxy.example.com/repository/go-proxy/",
        "off",
        "file:///tmp/hermeto-output/deps/gomod/pkg/mod/cache/download,direct",
        "FILE:///tmp/cache",
        "https://proxy.example.com,,direct",
        "",
    ],
)
def test_gomod_proxy_url_accepts_goproxy_list(proxy_url: str) -> None:
    """Test that gomod.proxy_url accepts the GOPROXY list syntax unchanged."""
    config = config_module.Config.model_validate({"gomod": {"proxy_url": proxy_url}})
    assert config.gomod.proxy_url == proxy_url


@pytest.mark.parametrize(
    "proxy_url, expected",
    [
        ("proxy.example.com", "https://proxy.example.com"),
        ("proxy.example.com,direct", "https://proxy.example.com,direct"),
        (
            "proxy.example.com/repository/go-proxy|direct",
            "https://proxy.example.com/repository/go-proxy|direct",
        ),
        (" https://proxy.example.com , direct ", "https://proxy.example.com,direct"),
    ],
)
def test_gomod_proxy_url_returns_entries_as_go_reads_them(proxy_url: str, expected: str) -> None:
    """Test that gomod.proxy_url entries are trimmed and get an implicit https:// like in Go."""
    config = config_module.Config.model_validate({"gomod": {"proxy_url": proxy_url}})
    assert config.gomod.proxy_url == expected


@pytest.mark.parametrize(
    "proxy_url",
    [
        "https://user:pass@proxy.example.com",
        "https://user@proxy.example.com,direct",
        "direct|https://user:pass@proxy.example.com",
        "not-a-url",
        " ",
        "ftp://proxy.example.com,direct",
        "user:pass@proxy.example.com,direct",
    ],
)
def test_gomod_proxy_url_rejects_invalid_entries(proxy_url: str) -> None:
    """Test that every gomod.proxy_url entry gets the same checks as other proxy URLs."""
    with pytest.raises(ValidationError):
        config_module.Config.model_validate({"gomod": {"proxy_url": proxy_url}})


def test_gomod_proxy_url_error_hides_credentials() -> None:
    """Test that an invalid gomod.proxy_url entry is reported by host only."""
    with pytest.raises(ValidationError) as exc_info:
        config_module.Config.model_validate(
            {"gomod": {"proxy_url": "ftp://user:SECRET@proxy.example.com/go,direct"}}
        )
    message = exc_info.value.errors()[0]["msg"]
    assert "proxy.example.com" in message
    assert "SECRET" not in message

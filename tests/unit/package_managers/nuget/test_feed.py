# SPDX-License-Identifier: GPL-3.0-only
import json
from pathlib import Path
from unittest import mock

import pytest

from hermeto.core.errors import FetchError
from hermeto.core.package_managers.nuget.feed import V3Feed
from hermeto.core.package_managers.nuget.models import NuGetPackage, PackageSource
from hermeto.core.rooted_path import RootedPath

SOURCE = PackageSource("example", "https://nuget.example.org/v3/index.json")
BASE_ADDRESS_RESOURCE = {
    "@id": "https://nuget.example.org/v3-flatcontainer/",
    "@type": "PackageBaseAddress/3.0.0",
}
OTHER_RESOURCE = {"@id": "https://nuget.example.org/query", "@type": "SearchQueryService/3.0.0"}


def _serve_service_index(mock_download: mock.Mock, content: object) -> None:
    def download(url: str, download_path: Path) -> None:
        download_path.write_text(json.dumps(content))

    mock_download.side_effect = download


@pytest.mark.parametrize(
    "package, expected_path",
    [
        pytest.param(
            NuGetPackage("Mixed.Case", "1.0.0-Beta", "hash"),
            "mixed.case/1.0.0-beta/mixed.case.1.0.0-beta.nupkg",
            id="lowercased",
        ),
        pytest.param(
            NuGetPackage("Ünicode", "1.0.0", "hash"),
            "%C3%BCnicode/1.0.0/%C3%BCnicode.1.0.0.nupkg",
            id="quoted",
        ),
    ],
)
@mock.patch("hermeto.core.package_managers.nuget.feed.async_download_files")
@mock.patch("hermeto.core.package_managers.nuget.feed.download_binary_file")
def test_fetch_downloads_from_package_base_address(
    mock_download_index: mock.Mock,
    mock_download: mock.Mock,
    rooted_tmp_path: RootedPath,
    package: NuGetPackage,
    expected_path: str,
) -> None:
    _serve_service_index(
        mock_download_index,
        {"version": "3.0.0", "resources": [OTHER_RESOURCE, BASE_ADDRESS_RESOURCE]},
    )
    path = rooted_tmp_path.join_within_root("package.nupkg")

    V3Feed(SOURCE).fetch({package: path})

    expected_url = f"https://nuget.example.org/v3-flatcontainer/{expected_path}"
    mock_download.assert_called_once_with({expected_url: path}, mock.ANY)


@mock.patch("hermeto.core.package_managers.nuget.feed.async_download_files")
@mock.patch("hermeto.core.package_managers.nuget.feed.download_binary_file")
def test_fetch_fails_when_service_index_is_unavailable(
    mock_download_index: mock.Mock, mock_download: mock.Mock
) -> None:
    mock_download_index.side_effect = FetchError("Could not download")

    with pytest.raises(FetchError):
        V3Feed(SOURCE).fetch({})

    mock_download.assert_not_called()


@pytest.mark.parametrize(
    "service_index",
    [
        pytest.param({"version": "3.0.0", "resources": [OTHER_RESOURCE]}, id="no_base_address"),
        pytest.param({"version": "3.0.0"}, id="no_resources"),
        pytest.param({"version": "3.0.0", "resources": [{"@id": "url"}]}, id="malformed"),
    ],
)
@mock.patch("hermeto.core.package_managers.nuget.feed.async_download_files")
@mock.patch("hermeto.core.package_managers.nuget.feed.download_binary_file")
def test_fetch_fails_without_package_base_address(
    mock_download_index: mock.Mock, mock_download: mock.Mock, service_index: object
) -> None:
    _serve_service_index(mock_download_index, service_index)

    with pytest.raises(FetchError):
        V3Feed(SOURCE).fetch({})

    mock_download.assert_not_called()

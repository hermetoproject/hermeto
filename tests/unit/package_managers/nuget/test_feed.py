# SPDX-License-Identifier: GPL-3.0-only
from unittest import mock

import pytest
import requests

from hermeto.core.errors import FetchError
from hermeto.core.package_managers.nuget.feed import ServiceIndex, V3Feed
from hermeto.core.package_managers.nuget.models import NuGetPackage, PackageSource
from hermeto.core.rooted_path import RootedPath

SOURCE = PackageSource("example", "https://nuget.example.org/v3/index.json")
BASE_ADDRESS_RESOURCE = {
    "@id": "https://nuget.example.org/v3-flatcontainer/",
    "@type": "PackageBaseAddress/3.0.0",
}
OTHER_RESOURCE = {"@id": "https://nuget.example.org/query", "@type": "SearchQueryService/3.0.0"}


@mock.patch("hermeto.core.package_managers.nuget.feed.async_download_files")
@mock.patch("hermeto.core.package_managers.nuget.feed.requests.get")
def test_fetch_downloads_from_package_base_address(
    mock_get: mock.Mock, mock_download: mock.Mock, rooted_tmp_path: RootedPath
) -> None:
    mock_get.return_value.json.return_value = {
        "version": "3.0.0",
        "resources": [OTHER_RESOURCE, BASE_ADDRESS_RESOURCE],
    }
    package = NuGetPackage("Mixed.Case", "1.0.0-Beta", "hash")
    path = rooted_tmp_path.join_within_root("package.nupkg")

    V3Feed(SOURCE).fetch({package: path})

    expected_url = (
        "https://nuget.example.org/v3-flatcontainer/"
        "mixed.case/1.0.0-beta/mixed.case.1.0.0-beta.nupkg"
    )
    mock_download.assert_called_once_with({expected_url: path}, mock.ANY)


@mock.patch("hermeto.core.package_managers.nuget.feed.async_download_files")
@mock.patch("hermeto.core.package_managers.nuget.feed.requests.get")
def test_fetch_fails_when_service_index_is_unavailable(
    mock_get: mock.Mock, mock_download: mock.Mock
) -> None:
    mock_get.side_effect = requests.ConnectionError()

    with pytest.raises(FetchError):
        V3Feed(SOURCE).fetch({})

    mock_download.assert_not_called()


@pytest.mark.parametrize(
    "service_index",
    [
        pytest.param({"version": "3.0.0", "resources": [OTHER_RESOURCE]}, id="no_base_address"),
        pytest.param({"version": "3.0.0"}, id="no_resources"),
    ],
)
@mock.patch("hermeto.core.package_managers.nuget.feed.async_download_files")
@mock.patch("hermeto.core.package_managers.nuget.feed.requests.get")
def test_fetch_fails_without_package_base_address(
    mock_get: mock.Mock, mock_download: mock.Mock, service_index: ServiceIndex
) -> None:
    mock_get.return_value.json.return_value = service_index

    with pytest.raises(FetchError):
        V3Feed(SOURCE).fetch({})

    mock_download.assert_not_called()

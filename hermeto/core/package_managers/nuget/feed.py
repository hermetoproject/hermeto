# SPDX-License-Identifier: GPL-3.0-only
import asyncio
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

import requests
from typing_extensions import override

from hermeto.core.config import get_config
from hermeto.core.errors import FetchError
from hermeto.core.package_managers.general import async_download_files
from hermeto.core.package_managers.nuget.models import NuGetPackage, PackageSource
from hermeto.core.rooted_path import RootedPath

PACKAGE_BASE_ADDRESS_TYPE = "PackageBaseAddress/3.0.0"

# Parsed JSON of a V3 feed's service index
ServiceIndex = dict[str, Any]


class Feed(ABC):
    """Generic package feed that packages can be fetched from."""

    def __init__(self, source: PackageSource) -> None:
        self.source = source

    @abstractmethod
    def fetch(self, package_paths: Mapping[NuGetPackage, RootedPath]) -> None:
        """
        Fetch each package to its given path.

        :param package_paths: mapping of packages to the paths they should be stored at
        :raises FetchError: if any package cannot be fetched
        """


class V3Feed(Feed):
    """
    Package feed that uses NuGet V3 API.

    https://learn.microsoft.com/en-us/nuget/api/overview
    """

    @override
    def fetch(self, package_paths: Mapping[NuGetPackage, RootedPath]) -> None:
        base_address = self._package_base_address()

        to_download = {
            self._package_url(base_address, package): path
            for package, path in package_paths.items()
        }

        asyncio.run(async_download_files(to_download, get_config().runtime.concurrency_limit))

    @staticmethod
    def _package_url(base_address: str, package: NuGetPackage) -> str:
        """https://learn.microsoft.com/en-us/nuget/api/package-base-address-resource#download-package-content-nupkg"""
        name, version = package.name.lower(), package.version.lower()

        return f"{base_address}/{name}/{version}/{name}.{version}.nupkg"

    def _package_base_address(self) -> str:
        """
        Return the URL packages are downloaded from, without a trailing slash.

        https://learn.microsoft.com/en-us/nuget/api/package-base-address-resource
        """
        resources = self._service_index().get("resources", [])

        for resource in resources:
            if resource.get("@type") == PACKAGE_BASE_ADDRESS_TYPE:
                return resource["@id"].rstrip("/")

        raise FetchError(
            f"The service index of package source '{self.source.name}' "
            f"({self.source.location}) lists no {PACKAGE_BASE_ADDRESS_TYPE} resource",
            solution=(
                "Make sure the package source is a NuGet V3 feed that supports "
                "downloading packages, see "
                "https://learn.microsoft.com/en-us/nuget/api/package-base-address-resource"
            ),
        )

    def _service_index(self) -> ServiceIndex:
        """https://learn.microsoft.com/en-us/nuget/api/service-index"""
        config = get_config()
        timeout = (config.http.connect_timeout, config.http.read_timeout)

        try:
            response = requests.get(self.source.location, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            raise FetchError(
                f"Failed to get the service index of package source '{self.source.name}' "
                f"({self.source.location}): {e}",
                solution="Check your network connection and that the package source is reachable.",
            ) from e

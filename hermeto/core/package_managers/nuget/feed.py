# SPDX-License-Identifier: GPL-3.0-only
import asyncio
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from pydantic import BaseModel, Field, ValidationError
from typing_extensions import override

from hermeto import APP_NAME
from hermeto.core.config import get_config
from hermeto.core.errors import FetchError
from hermeto.core.package_managers.general import async_download_files, download_binary_file
from hermeto.core.package_managers.nuget.models import NuGetPackage, PackageSource
from hermeto.core.rooted_path import RootedPath

PACKAGE_BASE_ADDRESS_TYPE = "PackageBaseAddress/3.0.0"


class _ServiceIndexResource(BaseModel):
    id: str = Field(alias="@id")
    type: str = Field(alias="@type")


# https://learn.microsoft.com/en-us/nuget/api/service-index
class _ServiceIndex(BaseModel):
    resources: list[_ServiceIndexResource]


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


# https://learn.microsoft.com/en-us/nuget/api/overview
class V3Feed(Feed):
    """Package feed that uses NuGet V3 API."""

    @override
    def fetch(self, package_paths: Mapping[NuGetPackage, RootedPath]) -> None:
        base_address = self._package_base_address()

        to_download = {
            self._package_url(base_address, package): path
            for package, path in package_paths.items()
        }

        asyncio.run(async_download_files(to_download, get_config().runtime.concurrency_limit))

    # https://learn.microsoft.com/en-us/nuget/api/package-base-address-resource#download-package-content-nupkg
    @staticmethod
    def _package_url(base_address: str, package: NuGetPackage) -> str:
        name = quote(package.name.lower(), safe="")
        version = quote(package.version.lower(), safe="")

        return f"{base_address}/{name}/{version}/{name}.{version}.nupkg"

    # https://learn.microsoft.com/en-us/nuget/api/package-base-address-resource
    def _package_base_address(self) -> str:
        """Return the URL packages are downloaded from, without a trailing slash."""
        for resource in self._service_index().resources:
            if resource.type == PACKAGE_BASE_ADDRESS_TYPE:
                return resource.id.rstrip("/")

        raise FetchError(
            f"The service index of package source '{self.source.name}' "
            f"({self.source.location}) lists no {PACKAGE_BASE_ADDRESS_TYPE} resource",
            solution=(
                "Make sure the package source is a NuGet V3 feed that supports "
                "downloading packages, see "
                "https://learn.microsoft.com/en-us/nuget/api/package-base-address-resource"
            ),
        )

    def _service_index(self) -> _ServiceIndex:
        # Downloaded to a file to reuse the retries of the shared download helper
        with TemporaryDirectory(prefix=f"{APP_NAME}-nuget-") as temp_dir:
            index_path = Path(temp_dir, "index.json")
            download_binary_file(self.source.location, index_path)
            content = index_path.read_bytes()

        try:
            return _ServiceIndex.model_validate_json(content)
        except ValidationError as e:
            error = e.errors()[0]
            location = " -> ".join(map(str, error["loc"]))
            details = f"{location}: {error['msg']}" if location else error["msg"]

            raise FetchError(
                f"The service index of package source '{self.source.name}' "
                f"({self.source.location}) is not valid: {details}",
                solution=(
                    "Make sure the package source is a NuGet V3 feed, see "
                    "https://learn.microsoft.com/en-us/nuget/api/service-index"
                ),
            ) from e

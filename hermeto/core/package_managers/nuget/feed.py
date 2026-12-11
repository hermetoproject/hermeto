# SPDX-License-Identifier: GPL-3.0-only
from abc import ABC, abstractmethod
from collections.abc import Mapping

from hermeto.core.package_managers.nuget.models import NuGetPackage, PackageSource
from hermeto.core.rooted_path import RootedPath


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

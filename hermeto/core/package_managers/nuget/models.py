# SPDX-License-Identifier: GPL-3.0-only
from dataclasses import dataclass

from packageurl import PackageURL

from hermeto.core.models.sbom import Component


@dataclass(frozen=True)
class NuGetPackage:
    """A package pinned in a NuGet lockfile."""

    name: str
    version: str
    content_hash: str

    def to_component(self) -> Component:
        """Return the SBOM component representing the package."""
        purl = PackageURL(type="nuget", name=self.name, version=self.version)

        return Component(name=self.name, version=self.version, purl=purl.to_string())


@dataclass(frozen=True)
class PackageSource:
    """A place NuGet packages can be fetched from."""

    name: str
    location: str

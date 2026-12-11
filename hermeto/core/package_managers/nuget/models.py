# SPDX-License-Identifier: GPL-3.0-only
from dataclasses import dataclass


@dataclass(frozen=True)
class NuGetPackage:
    """A package pinned in a NuGet lockfile."""

    name: str
    version: str
    content_hash: str


@dataclass(frozen=True)
class PackageSource:
    """A place NuGet packages can be fetched from."""

    name: str
    location: str

# SPDX-License-Identifier: GPL-3.0-only
from hermeto.core.models.sbom import Component
from hermeto.core.package_managers.nuget.models import NuGetPackage


def test_package_to_component() -> None:
    package = NuGetPackage("Mixed.Case", "1.0.0", "unused-content-hash")

    assert package.to_component() == Component(
        name="Mixed.Case",
        version="1.0.0",
        purl="pkg:nuget/Mixed.Case@1.0.0",
    )

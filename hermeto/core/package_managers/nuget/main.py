# SPDX-License-Identifier: GPL-3.0-only
from hermeto.core.models.input import Request
from hermeto.core.models.output import RequestOutput


def fetch_nuget_source(request: Request) -> RequestOutput:
    """Download the NuGet packages listed in packages.lock.json."""
    raise NotImplementedError

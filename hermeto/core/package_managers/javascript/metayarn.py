# SPDX-License-Identifier: GPL-3.0-only
from hermeto.core.config import get_config
from hermeto.core.errors import InvalidInput, LockfileNotFound
from hermeto.core.models.input import Request
from hermeto.core.models.output import RequestOutput
from hermeto.core.package_managers.javascript.yarn.main import (
    fetch_yarn_source as fetch_yarnberry_source,
)
from hermeto.core.package_managers.javascript.yarn_classic.main import (
    NotV1Lockfile,
    is_classic_lockfile,
)
from hermeto.core.package_managers.javascript.yarn_classic.main import (
    fetch_yarn_source as fetch_yarn_classic_source,
)


def validate_workspace_selection(request: Request) -> None:
    """Reject workspace shorthand for Yarn Classic before clearing dependencies."""
    for project in request.yarn_packages:
        lock = request.source_dir.join_within_root(project.path, "yarn.lock").path
        if lock.is_file() and is_classic_lockfile(lock):
            raise InvalidInput(
                "Yarn Classic does not support --workspace. Remove it or use Yarn v4."
            )


def fetch_yarn_source(request: Request) -> RequestOutput:
    """Fetch yarn source."""
    # Packages could be a mixture of yarn v1 and v2 (at least this is how it
    # looks now). To preserve this behavior each request is split into individual
    # packages which are assessed one by one.
    fetched_packages = []
    for package in request.yarn_packages:
        new_request = request.model_copy(update={"packages": [package]})
        try:
            fetched_packages.append(fetch_yarn_classic_source(new_request))
        except (LockfileNotFound, NotV1Lockfile) as e:
            # It is assumed that if a package is not v1 then it is probably v2.
            if get_config().yarn.enabled:
                fetched_packages.append(fetch_yarnberry_source(new_request))
            else:
                raise e
    return sum(fetched_packages, RequestOutput.empty())

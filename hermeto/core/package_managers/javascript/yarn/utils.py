# SPDX-License-Identifier: GPL-3.0-only
from typing import TypeAlias

from semver import Version

from hermeto.core.type_aliases import SemverLike

# Absolute path to a git-dep tarball under the output deps directory.
TarballPath: TypeAlias = str
# Canonical vcs_url PURL qualifier (e.g. git+ssh://git@host/path@ref).
VcsUrl: TypeAlias = str
# Maps cloned tarball paths to vcs_url qualifiers for PURL generation.
TarballVcsUrlMap: TypeAlias = dict[TarballPath, VcsUrl]


class VersionsRange:
    """Represents a version range for cleaner version constrains checks.

    Versions range is a right-open interval:
    >>> Version.parse("1.2.3") in VersionsRange("3.0.0", "4.0.0")
    False
    >>> Version.parse("1.2.3") in VersionsRange("1.0.0", "2.0.0")
    True
    >>> Version.parse("1.0.0") in VersionsRange("1.0.0", "2.0.0")
    True
    >>> Version.parse("2.0.0") in VersionsRange("1.0.0", "2.0.0")
    False

    Release candidates are a special case, they are ignored within the
    interval and cause immediate rejection on any of the boundaries:
    >>> Version.parse("2.0.0-rc1") in VersionsRange("1.0.0", "2.0.0")
    False
    >>> Version.parse("1.0.0-rc1") in VersionsRange("1.0.0", "2.0.0")
    False
    >>> Version.parse("1.5.0-rc1") in VersionsRange("1.0.0", "2.0.0")
    True
    """

    def __init__(self, min_ver: SemverLike, max_ver: SemverLike) -> None:
        """Initialize a version range."""
        self.min_ver = min_ver if isinstance(min_ver, Version) else Version.parse(min_ver)
        self.max_ver = max_ver if isinstance(max_ver, Version) else Version.parse(max_ver)

    def __contains__(self, other: Version) -> bool:
        if not isinstance(other, self.min_ver.__class__):
            return False
        # The original version check logic (as captured in UTs) broke with direct
        # version comparison rules, e.g. 4.0.0-rc1 would have been considered
        # version 4 and would  have been rejected basing on major version
        # only. Direct comparison of Version object would have resulted in 4.0.0-rc1
        # being strictly within 4.0.0 interval (since rcN is not a version yet).
        # The original implementation considered anything starting with
        # a different major version an outlier. The logic below captures this
        # with a special case for versions with prerelease field set.
        if other.prerelease:
            # Drop prerelease:
            other_ver = Version(other.major, other.minor, other.patch)
            # Treat boundaries separately:
            if other_ver == self.min_ver or other_ver == self.max_ver:
                return False
            # Continue as usual otherwise:
            return other_ver >= self.min_ver and other < self.max_ver
        else:
            return other >= self.min_ver and other < self.max_ver

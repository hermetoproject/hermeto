# SPDX-License-Identifier: GPL-3.0-only
"""Parse a Yarn Classic (v1) yarn.lock via Yarn's own vendored parser.

@yarnpkg/lockfile (vendored under ``scripts/``) runs in a Node subprocess, the
same way the bundler backend parses Gemfile.lock. The Package model and
``from_dict`` logic mirror the pyarn library this replaces:
https://github.com/containerbuildsystem/pyarn/blob/master/pyarn/lockfile.py
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict

from hermeto.core.errors import UnexpectedFormat
from hermeto.core.utils import run_cmd

_LOCKFILE_PARSER = Path(__file__).parent / "scripts" / "lockfile_parser.js"
# "<name>@<specifier>", where a scoped name itself starts with "@".
_NAME_AND_SPECIFIER = re.compile(r"(?P<name>@?[^@]+)(?:@(?P<specifier>[^,]*))?")


class LockfileEntry(TypedDict, total=False):
    """The resolved data block a yarn.lock key maps to."""

    version: str
    resolved: str
    integrity: str
    dependencies: dict[str, str]


# yarn.lock as a mapping of (possibly compound) key -> resolved data block.
LockfileData = dict[str, LockfileEntry]


@dataclass
class Package:
    """A single package entry from a yarn.lock file."""

    name: str
    version: str
    url: str | None = None
    checksum: str | None = None
    path: str | None = None
    dependencies: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, key: str, block: LockfileEntry) -> "Package":
        """Build a Package from a yarn.lock key and its resolved data block."""
        name, specifier = _parse_key(key)
        # "dep@npm:real@^1" installs "real" under the alias "dep"; resolve to "real".
        if specifier.startswith("npm:"):
            name, specifier = _parse_key(specifier.removeprefix("npm:"))

        version = block.get("version")
        if not version:
            raise UnexpectedFormat(f"yarn.lock entry {key!r} has no version")

        return cls(
            name=name,
            version=version,
            url=block.get("resolved"),
            checksum=block.get("integrity"),
            path=_specifier_path(specifier),
            dependencies=block.get("dependencies", {}),
        )


def parse_lockfile(path: os.PathLike[str]) -> LockfileData:
    """Parse the yarn.lock at ``path`` into its raw ``{key: block}`` mapping.

    A project with no dependencies has a header-only lockfile that parses to an
    empty mapping, which is valid.

    :raises FileNotFoundError: if the file does not exist.
    :raises ValueError: if it cannot be parsed.
    """
    if not Path(path).exists():
        raise FileNotFoundError(path)
    # PATH-only env so no ambient Node/Yarn variables reach the parser.
    env = {"PATH": os.environ.get("PATH", "")}
    try:
        output = run_cmd(cmd=["node", str(_LOCKFILE_PARSER), str(path)], params={"env": env})
    except subprocess.CalledProcessError as e:
        raise ValueError(e.stderr or "could not parse yarn.lock") from e
    return json.loads(output)["data"]


def _parse_key(key: str) -> tuple[str, str]:
    match = _NAME_AND_SPECIFIER.match(key)
    if not match:
        raise UnexpectedFormat(f"malformed yarn.lock key: {key!r}")
    name, specifier = match.groups()
    return name, specifier or ""


def _specifier_path(specifier: str) -> str | None:
    """Return the local path a version specifier points to, if it is one."""
    for prefix in ("file:", "link:"):
        if specifier.startswith(prefix):
            return specifier.removeprefix(prefix)
    if Path(specifier).is_absolute() or specifier.startswith(("./", "../")):
        return str(Path(specifier))
    return None

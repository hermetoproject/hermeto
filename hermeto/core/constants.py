# SPDX-License-Identifier: GPL-3.0-only
import enum


class Mode(enum.StrEnum):
    """Represents a global CLI option to relax input expectations and requirements checks."""

    STRICT = "strict"
    PERMISSIVE = "permissive"

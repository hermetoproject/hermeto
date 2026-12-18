# SPDX-License-Identifier: GPL-3.0-only
import itertools
import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Pattern, Self, TypeVar, Union

import pydantic
from more_itertools import unique_everseen
from packaging.utils import InvalidName, canonicalize_name

from hermeto import APP_NAME
from hermeto.core.errors import InvalidInput
from hermeto.core.models.validators import check_sane_relpath
from hermeto.core.rooted_path import PathOutsideRoot, RootedPath

BINARY_FILTER_ALL = ":all:"

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails


log = logging.getLogger(__name__)

T = TypeVar("T")
ModelT = TypeVar("ModelT", bound=pydantic.BaseModel)


def _handle_legacy_allow_binary(
    instance: Union["PipPackageInput", "BundlerPackageInput"],
    binary_filter_class: type["PipBinaryFilters"] | type["BundlerBinaryFilters"],
) -> None:
    """Handle backward compatibility for allow_binary field.

    May modify instance attributes.
    """
    # If allow_binary is already False, nothing to process
    if not instance.allow_binary:
        return

    # Check if user provided both fields originally
    user_provided_both = instance.allow_binary and instance.binary is not None
    # Determine if allow_binary should be migrated to binary field
    should_migrate_allow_binary = instance.allow_binary and instance.binary is None

    if user_provided_both:
        log.warning(
            "Both 'allow_binary' and 'binary' fields specified. "
            "The 'binary' field will take precedence. "
            "Please remove 'allow_binary' as it is deprecated."
        )
    elif should_migrate_allow_binary:
        log.warning(
            "The 'allow_binary' field is deprecated and will be removed in the next major version. "
            "Please use 'binary': {} instead of 'allow_binary': true."
        )
        instance.binary = binary_filter_class.with_allow_binary_behavior()

    # Set allow_binary to False to prevent duplicate processing
    instance.allow_binary = False


def parse_user_input(to_model: Callable[[T], ModelT], input_obj: T) -> ModelT:
    """Parse user input into a model, re-raise validation errors as InvalidInput."""
    try:
        return to_model(input_obj)
    except pydantic.ValidationError as e:
        raise InvalidInput(_present_user_input_error(e, input_obj)) from e


def _present_user_input_error(validation_error: pydantic.ValidationError, user_input: Any) -> str:
    """Make a nicer representation of a pydantic.ValidationError.

    Compared to pydantic's default message:
    - don't show the model name, and only show the number of errors if there are several
    - describe the location in terms of the user's input
    - use plainer wording for the most common error types
    - show the keys of the package that failed validation

    >>> user_input = {
    ...     "source_dir": "/",
    ...     "output_dir": "/",
    ...     "packages": [{"type": "gomod"}, {"type": "pip", "path": "/abs", "Options": {}}],
    ... }
    >>> try:
    ...     Request.model_validate(user_input)
    ... except pydantic.ValidationError as e:
    ...     print(_present_user_input_error(e, user_input))  # doctest: -ELLIPSIS
    2 validation errors for user input
    package 2 (pip), path: path must be relative: /abs
    package 2 (pip): unknown key 'Options'
      in: {"type": ..., "path": ..., "Options": ...}
    """
    errors = validation_error.errors()
    details = "\n".join(_show_errors(errors, user_input))
    if len(errors) == 1:
        return details
    return f"{len(errors)} validation errors for user input\n{details}"


def _show_errors(errors: list["ErrorDetails"], user_input: Any) -> Iterator[str]:
    # pydantic reports the errors of one package one after another
    for index, package_errors in itertools.groupby(errors, key=_package_index):
        yield from map(_show_error, package_errors)
        if index is not None and (package := _find_raw_package(index, user_input)) is not None:
            yield f"  in: {_show_package_keys(package)}"


# Path to an error as pydantic reports it: keys of objects and indexes of lists
ErrorLocation = tuple[int | str, ...]
# One package as written by the user, i.e. decoded from JSON but not validated
RawPackageInput = dict[str, Any]

# https://docs.pydantic.dev/latest/errors/errors/#customize-error-messages
_ERROR_MESSAGES = {
    "dict_type": "expected an object, got {input_type}",
    "extra_forbidden": "unknown key {key!r}",
    "list_type": "expected a list, got {input_type}",
    "missing": "missing required key {key!r}",
    "model_attributes_type": "expected an object, got {input_type}",
    "model_type": "expected an object, got {input_type}",
    "path_type": "expected a path, got {input_type}",
    "string_type": "expected a string, got {input_type}",
    "union_tag_not_found": "missing the {discriminator} key",
}


def _show_error(error: "ErrorDetails") -> str:
    loc = error["loc"]
    if error["type"] in ("extra_forbidden", "missing"):
        # the message names the key, so point at the object that should (not) contain it
        loc = loc[:-1]

    message = _error_message(error)
    if location := _describe_location(loc):
        message = f"{location}: {message}"
    return message


def _package_index(error: "ErrorDetails") -> int | None:
    match error["loc"]:
        case ("packages", int(index), *_):
            return index
    return None


def _find_raw_package(index: int, user_input: Any) -> RawPackageInput | None:
    """Find what the user wrote for a package, if it is worth showing.

    A package with nothing but its type is not returned: its keys say nothing the
    error doesn't, and for the plain string input (e.g. 'gomod') the user never
    wrote it as an object at all.

    >>> _find_raw_package(1, {"packages": [{"type": "gomod"}, {"type": "pip", "path": "/"}]})
    {'type': 'pip', 'path': '/'}
    >>> _find_raw_package(0, {"packages": [{}]})
    {}
    >>> _find_raw_package(0, {"packages": [{"type": "asdf"}]}) is None
    True
    >>> _find_raw_package(0, {"packages": ["gomod"]}) is None
    True
    """
    match user_input:
        case {"packages": list(packages)} if isinstance(packages[index], dict):
            if list(packages[index]) != ["type"]:
                return packages[index]
    return None


def _error_message(error: "ErrorDetails") -> str:
    ctx = error.get("ctx", {})
    error_type = error["type"]
    if error_type == "value_error":
        # msg would prefix our validator's own message with pydantic's "Value error, "
        return str(ctx["error"])
    if error_type == "union_tag_invalid":
        # Handle regular union tag errors (i.e. errors which stem from
        # a missing package manager implementation). Errors in experimental
        # package managers are handled elsewhere.
        raw = ctx.get("expected_tags", "")
        expected = [t.strip(" '") for t in raw.split(",")]
        quoted = ", ".join(f"'{t}'" for t in sorted(expected))
        return f"requested backend type '{ctx.get('tag', '<unknown>')}' doesn't match expected ones: {quoted}"
    if error_type in _ERROR_MESSAGES:
        # errors on the input as a whole have an empty location
        key = error["loc"][-1] if error["loc"] else None
        return _ERROR_MESSAGES[error_type].format(
            **ctx, key=key, input_type=_json_type_name(error["input"])
        )
    return error["msg"]


def _json_type_name(value: Any) -> str:
    """Name the JSON type of a value from the user's input.

    >>> _json_type_name("requirements.txt")
    'string'
    >>> _json_type_name({"type": "gomod"})
    'object'
    >>> _json_type_name(True)
    'boolean'
    """
    names = {
        str: "string",
        int: "number",
        float: "number",
        bool: "boolean",
        dict: "object",
        list: "list",
        type(None): "null",
    }
    return names.get(type(value), type(value).__name__)


def _describe_location(loc: ErrorLocation) -> str:
    """Describe the location of an error in terms of the user's input.

    Packages are numbered from 1, as the user would count them. For members of
    the packages union, pydantic puts the package type right after the index.

    >>> _describe_location(("packages", 1, "pip", "binary", "arch"))
    'package 2 (pip), binary.arch'
    >>> _describe_location(("packages", 0, "gomod"))
    'package 1 (gomod)'
    >>> _describe_location(("packages", 0))
    'package 1'
    >>> _describe_location(("packages", 0, "npm", "workspaces", 0))
    'package 1 (npm), workspaces[0]'
    >>> _describe_location(("flags", 0))
    'flags[0]'
    >>> _describe_location(())
    ''
    """
    match loc:
        case ("packages", int(index), str(package_type), *_):
            parts = [f"package {index + 1} ({package_type})", _field_path(loc[3:])]
        case ("packages", int(index)):
            parts = [f"package {index + 1}"]
        case _:
            parts = [_field_path(loc)]
    return ", ".join(filter(None, parts))


def _field_path(loc: ErrorLocation) -> str:
    path = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in loc)
    return path.removeprefix(".")


def _show_package_keys(package: RawPackageInput) -> str:
    """Show which keys the user wrote for one package, but none of the values.

    Values are never shown, they may hold credentials, e.g. a proxy password under
    a mistyped key or in a URL (see also GHSA-w9qc-9m5h-qqmh).

    >>> _show_package_keys({"type": "pip", "requirement_files": ["requirements.txt"]})  # doctest: -ELLIPSIS
    '{"type": ..., "requirement_files": ...}'
    >>> _show_package_keys({})
    '{}'
    """
    return "{" + ", ".join(f"{json.dumps(key)}: ..." for key in package) + "}"


PackageManagerType = Literal[
    "bundler",
    "cargo",
    "generic",
    "gomod",
    "npm",
    "pip",
    "pnpm",
    "rpm",
    "uv",
    "yarn",
    # Add experimental package managers (or package managers whose implementation is in progress)
    # here with an x- prefix (e.g. "x-foo"):
    "x-maven",
]


Flag = Literal[
    "cgo-disable", "dev-package-managers", "force-gomod-tidy", "gomod-vendor", "gomod-vendor-check"
]


class _PackageInputBase(pydantic.BaseModel, extra="forbid"):
    """Common input attributes accepted for all package types."""

    type: PackageManagerType
    path: Path = Path(".")

    @pydantic.field_validator("path")
    @classmethod
    def _path_is_relative(cls, path: Path) -> Path:
        return check_sane_relpath(path)


class SSLOptions(pydantic.BaseModel, extra="forbid"):
    """SSL options model.

    Defines extra options fields for client TLS authentication.
    """

    client_cert: str | None = None
    client_key: str | None = None
    ca_bundle: str | None = None
    ssl_verify: bool = True

    @pydantic.field_validator("client_key", "client_cert", "ca_bundle")
    @classmethod
    def _validate_auth_file_paths(cls, val: str, info: pydantic.ValidationInfo) -> str | None:
        if val is None:
            return val

        if not Path(val).is_file():
            raise ValueError(
                f"Specified ssl auth file '{info.field_name}':'{val}' is not a regular file."
                " Make sure the file exists and that it has correct permissions."
            )

        return val

    @pydantic.model_validator(mode="after")
    def _validate_ssl_options(self) -> Self:
        cert_and_key = (self.client_cert, self.client_key)
        if any(cert_and_key) and not all(cert_and_key):
            raise ValueError(
                "When using client certificates, client_key and client_cert must both be provided."
            )

        return self


def _validate_binary_filter_format(value: Any) -> str:
    """Validate binary filter format as either a single value or comma-separated string.

    May return a slightly modified string with non-empty, unique, trimmed values.
    """
    if not isinstance(value, str):
        raise ValueError(f"Binary filter must be a string, got {type(value).__name__}")

    # Maintain input order
    stripped_filters = [v.strip() for v in value.split(",")]
    unique_stripped_filters = [e for e in unique_everseen(stripped_filters) if e]
    if not unique_stripped_filters:
        raise ValueError("Binary filter cannot contain only empty values")

    return ",".join(unique_stripped_filters)


BinaryFilterStr = Annotated[str, pydantic.BeforeValidator(_validate_binary_filter_format)]


class BinaryModeOptions(pydantic.BaseModel, extra="forbid"):
    """Base configuration for binary package handling."""

    packages: BinaryFilterStr = BINARY_FILTER_ALL


class PythonBinaryFilters(BinaryModeOptions):
    """Binary filters shared by Python package managers.

    >>> PythonBinaryFilters()                                  # doctest: +NORMALIZE_WHITESPACE
    PythonBinaryFilters(packages=':all:', arch='x86_64', os='linux', py_version=None,
                        py_impl='cp', abi=':all:', platform=None)
    >>> PythonBinaryFilters(platform="^l.*x$")                 # doctest: +NORMALIZE_WHITESPACE
    PythonBinaryFilters(packages=':all:', arch='x86_64', os='linux', py_version=None,
                        py_impl='cp', abi=':all:', platform=re.compile('^l.*x$'))
    >>> PythonBinaryFilters(platform=")")                      # doctest: +IGNORE_EXCEPTION_DETAIL
    Traceback (most recent call last):
    ...
    pydantic_core._pydantic_core.ValidationError: ...

    """

    arch: BinaryFilterStr = "x86_64"
    os: BinaryFilterStr = "linux"
    py_version: int | None = None
    py_impl: BinaryFilterStr = "cp"
    abi: BinaryFilterStr = BINARY_FILTER_ALL
    platform: Pattern | None = None

    @pydantic.field_validator("packages")
    @classmethod
    def _validate_package_exclusions(cls, value: str) -> str:
        included_packages: set[str] = set()
        excluded_packages: set[str] = set()
        for package in value.split(","):
            package = package.strip()
            if package.startswith("!"):
                try:
                    excluded_packages.add(canonicalize_name(package[1:], validate=True))
                except InvalidName as e:
                    raise ValueError(
                        f"Invalid package exclusion: {package!r}. "
                        "Use '!' followed by a Python package name, for example '!numpy'."
                    ) from e
            elif package != BINARY_FILTER_ALL:
                included_packages.add(canonicalize_name(package))

        if conflicts := included_packages & excluded_packages:
            packages_str = ", ".join(conflicts)
            raise ValueError(
                f"Invalid 'packages' filter: '{packages_str}' both explicitly included and excluded."
            )

        return value

    @pydantic.model_validator(mode="after")
    def _validate_platform_exclusivity(self) -> Self:
        has_platform = self.platform is not None
        has_custom_os = self.os != "linux"
        has_custom_arch = self.arch != "x86_64"

        if has_platform and (has_custom_os or has_custom_arch):
            raise ValueError(
                "Use either 'platform' (regex pattern) or 'os' with 'arch', but not both."
            )

        return self


class PipBinaryFilters(PythonBinaryFilters):
    """Binary filters specific to pip packages."""

    @classmethod
    def with_allow_binary_behavior(cls) -> Self:
        """Create filters that mimic the old allow_binary=True behavior."""
        return cls(
            arch=BINARY_FILTER_ALL,
            os=BINARY_FILTER_ALL,
            py_impl=BINARY_FILTER_ALL,
        )


class BundlerBinaryFilters(BinaryModeOptions):
    """Binary filters specific to bundler packages."""

    platform: BinaryFilterStr = BINARY_FILTER_ALL

    @classmethod
    def with_allow_binary_behavior(cls) -> Self:
        """Create filters that mimic the old allow_binary=True behavior."""
        return cls()


class RpmBinaryFilters(pydantic.BaseModel, extra="forbid"):
    """Binary filters specific to RPM packages."""

    arch: BinaryFilterStr = BINARY_FILTER_ALL


class BundlerPackageInput(_PackageInputBase):
    """Accepted input for a bundler package."""

    type: Literal["bundler"]
    allow_binary: bool = False
    binary: BundlerBinaryFilters | None = None

    @pydantic.model_validator(mode="after")
    def _handle_legacy_allow_binary_field(self) -> Self:
        """Handle backward compatibility for allow_binary field."""
        _handle_legacy_allow_binary(self, BundlerBinaryFilters)
        return self


class CargoPackageInput(_PackageInputBase):
    """Accepted input for a cargo package."""

    type: Literal["cargo"]


class GenericPackageInput(_PackageInputBase):
    """Accepted input for generic package."""

    type: Literal["generic"]
    lockfile: Path | None = None


class GomodPackageInput(_PackageInputBase):
    """Accepted input for a gomod package."""

    type: Literal["gomod"]


class MavenPackageInput(_PackageInputBase):
    """Accepted input for a maven package."""

    type: Literal["x-maven"]


class NpmPackageInput(_PackageInputBase):
    """Accepted input for a npm package."""

    type: Literal["npm"]
    workspaces: list[str] | None = None

    @pydantic.field_validator("workspaces")
    @classmethod
    def _workspaces_not_empty(cls, workspaces: list[str] | None) -> list[str] | None:
        if workspaces is not None and len(workspaces) == 0:
            raise ValueError("'workspaces' must not be an empty list, omit the field instead")
        return workspaces


class PipPackageInput(_PackageInputBase):
    """Accepted input for a pip package."""

    type: Literal["pip"]
    requirements_files: list[Path] | None = None
    requirements_build_files: list[Path] | None = None
    allow_binary: bool = False
    binary: PipBinaryFilters | None = None

    @pydantic.field_validator("requirements_files", "requirements_build_files")
    @classmethod
    def _no_explicit_none(cls, paths: list[Path] | None) -> list[Path]:
        """Fail if the user explicitly passes None."""
        if paths is None:
            # Note: same error message as pydantic's default
            raise ValueError("none is not an allowed value")
        return paths

    @pydantic.field_validator("requirements_files", "requirements_build_files")
    @classmethod
    def _requirements_file_path_is_relative(cls, paths: list[Path]) -> list[Path]:
        for p in paths:
            check_sane_relpath(p)
        return paths

    @pydantic.model_validator(mode="after")
    def _handle_legacy_allow_binary_field(self) -> Self:
        """Handle backward compatibility for allow_binary field."""
        _handle_legacy_allow_binary(self, PipBinaryFilters)
        return self


class PnpmPackageInput(_PackageInputBase):
    """Accepted input for a pnpm package."""

    type: Literal["pnpm"]


class ExtraOptions(pydantic.BaseModel, extra="forbid"):
    """Global package manager extra options model.

    This model takes care of carrying and parsing various kind of extra options that need to be
    passed through to CLI commands/services we interact with underneath to tweak their behaviour
    rather than our own. Each option set is namespaced by the corresponding tool/service it is
    related to.

    TODO: Enable this globally for all pkg managers not just the RpmPackageInput model.
    """

    dnf: dict[Literal["main"] | str, dict[str, Any]] | None = None
    ssl: SSLOptions | None = None

    @pydantic.model_validator(mode="before")
    @classmethod
    def _validate_dnf_options(cls, data: Any) -> Any:
        """DNF options model.

        DNF options can be provided via 2 'streams':
            1) global /etc/dnf/dnf.conf OR
            2) /etc/yum.repos.d/.repo files

        Config options are specified via INI format based on sections. There are 2 types of sections:
            1) global 'main' - either global repo options or DNF control-only options
                - NOTE: there must always ever be a single "main" section

            2) <repoid> sections - options tied specifically to a given defined repo

        [1] https://man7.org/linux/man-pages/man5/dnf.conf.5.html
        """

        def _raise_unexpected_type(repr_: str, *prefixes: str) -> None:
            loc = ".".join(prefixes + (repr_,))
            raise ValueError(f"Unexpected data type for '{loc}' in input JSON: expected 'dict'")

        if "dnf" not in data:
            return data

        prefixes: list[str] = ["options", "dnf"]
        dnf_opts = data["dnf"]

        if not isinstance(dnf_opts, dict):
            _raise_unexpected_type(str(dnf_opts), *prefixes)

        for repo, repo_options in dnf_opts.items():
            prefixes.append(repo)
            if not isinstance(repo_options, dict):
                _raise_unexpected_type(str(repo_options), *prefixes)

        return data


class RpmPackageInput(_PackageInputBase):
    """Accepted input for a rpm package."""

    type: Literal["rpm"]
    include_summary_in_sbom: bool = False
    options: ExtraOptions | None = None
    binary: RpmBinaryFilters | None = None


class UvPackageInput(_PackageInputBase):
    """Accepted input for a uv package."""

    type: Literal["uv"]
    binary: PythonBinaryFilters | None = None


class YarnPackageInput(_PackageInputBase):
    """Accepted input for a yarn package."""

    type: Literal["yarn"]
    workspaces: list[str] | None = None

    @pydantic.field_validator("workspaces")
    @classmethod
    def _workspaces_not_empty(cls, workspaces: list[str] | None) -> list[str] | None:
        if workspaces is not None and len(workspaces) == 0:
            raise ValueError("'workspaces' must not be an empty list, omit the field instead")
        return workspaces


PackageInput = Annotated[
    BundlerPackageInput
    | CargoPackageInput
    | GenericPackageInput
    | GomodPackageInput
    | MavenPackageInput
    | NpmPackageInput
    | PipPackageInput
    | PnpmPackageInput
    | RpmPackageInput
    | UvPackageInput
    | YarnPackageInput,
    # https://pydantic-docs.helpmanual.io/usage/types/#discriminated-unions-aka-tagged-unions
    pydantic.Field(discriminator="type"),
]


# Packages of the same type at the same path are the same package
PackageKey = tuple[PackageManagerType, Path]
# Position of a package in the request's list of packages, counted from 0
PackageIndex = int


def _check_package_path(package: PackageInput, info: pydantic.ValidationInfo) -> PackageInput:
    """Check that the package path is an existing subdirectory."""
    # Note that any of the other fields may have failed the validation (hence None), because
    # pydantic always validates all fields without failing early [1]
    # [1] https://github.com/pydantic/pydantic/discussions/9533#discussioncomment-9620872
    source_dir: RootedPath | None = info.data.get("source_dir", None)
    if source_dir is not None:
        try:
            abspath = source_dir.join_within_root(package.path)
        except PathOutsideRoot:
            raise ValueError(
                f"package path (a symlink?) leads outside source directory: {package.path}"
            )
        if not abspath.is_dir():
            raise ValueError(f"package path does not exist (or is not a directory): {package.path}")
    return package


class Request(pydantic.BaseModel):
    """Holds all data needed for the processing of a single request."""

    source_dir: RootedPath
    output_dir: RootedPath
    # checking each package on its own lets pydantic report which one failed
    packages: list[Annotated[PackageInput, pydantic.AfterValidator(_check_package_path)]]
    flags: frozenset[Flag] = frozenset()

    @pydantic.field_validator("packages")
    @classmethod
    def _unique_packages(cls, packages: list[PackageInput]) -> list[PackageInput]:
        """De-duplicate the packages to be processed."""
        first_seen: dict[PackageKey, PackageIndex] = {}
        for index, package in enumerate(packages):
            first = first_seen.setdefault((package.type, package.path), index)
            if packages[first] != package:
                raise ValueError(
                    f"package {first + 1} and package {index + 1} are both {package.type} "
                    f"packages at path '{package.path}' but have different settings, "
                    "merge them into one package"
                )
        return [packages[index] for index in first_seen.values()]

    @pydantic.field_validator("flags")
    @classmethod
    def _deprecation_warning(cls, flags: frozenset[Flag]) -> frozenset[Flag]:
        """Print a deprecation warning for flags, if needed."""
        if "gomod-vendor" in flags:
            log.warning(
                "The `gomod-vendor` flag is deprecated and will be removed in future versions. "
                "Note that it will no longer perform automatic vendoring, so in case vendoring "
                "is needed, it needs to be manually added to the source repository."
            )

        if "gomod-vendor-check" in flags:
            log.warning(
                "The `gomod-vendor-check` flag is deprecated and will be removed in future versions. "
                f"Its use is no longer necessary, {APP_NAME} will automatically check the contents of the "
                "vendor directory in case it is present."
            )

        return flags

    @pydantic.field_validator("packages")
    @classmethod
    def _packages_not_empty(cls, packages: list[PackageInput]) -> list[PackageInput]:
        """Check that the packages list is not empty."""
        if len(packages) == 0:
            raise ValueError("at least one package must be defined, got an empty list")
        return packages

    @property
    def bundler_packages(self) -> list[BundlerPackageInput]:
        """Get the bundler packages specified for this request."""
        return self._packages_by_type(BundlerPackageInput)

    @property
    def cargo_packages(self) -> list[CargoPackageInput]:
        """Get the cargo packages specified for this request."""
        return self._packages_by_type(CargoPackageInput)

    @property
    def generic_packages(self) -> list[GenericPackageInput]:
        """Get the generic packages specified for this request."""
        return self._packages_by_type(GenericPackageInput)

    @property
    def gomod_packages(self) -> list[GomodPackageInput]:
        """Get the gomod packages specified for this request."""
        return self._packages_by_type(GomodPackageInput)

    @property
    def maven_packages(self) -> list[MavenPackageInput]:
        """Get the maven packages specified for this request."""
        return self._packages_by_type(MavenPackageInput)

    @property
    def npm_packages(self) -> list[NpmPackageInput]:
        """Get the npm packages specified for this request."""
        return self._packages_by_type(NpmPackageInput)

    @property
    def pip_packages(self) -> list[PipPackageInput]:
        """Get the pip packages specified for this request."""
        return self._packages_by_type(PipPackageInput)

    @property
    def pnpm_packages(self) -> list[PnpmPackageInput]:
        """Get the pnpm packages specified for this request."""
        return self._packages_by_type(PnpmPackageInput)

    @property
    def rpm_packages(self) -> list[RpmPackageInput]:
        """Get the rpm packages specified for this request."""
        return self._packages_by_type(RpmPackageInput)

    @property
    def uv_packages(self) -> list[UvPackageInput]:
        """Get the uv packages specified for this request."""
        return self._packages_by_type(UvPackageInput)

    @property
    def yarn_packages(self) -> list[YarnPackageInput]:
        """Get the yarn packages specified for this request."""
        return self._packages_by_type(YarnPackageInput)

    def _packages_by_type(self, pkgtype: type[T]) -> list[T]:
        return [package for package in self.packages if isinstance(package, pkgtype)]

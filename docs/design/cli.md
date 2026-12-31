<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Additive CLI redesign

[Issue 533][Hermeto CLI redesign] asks for simpler interactive use while
keeping automated requests reliable. The existing commands remain available.
The redesign adds shorthand for common requests, separates project settings
from shared output settings, and combines frequent build preparation steps.

## Input and compatibility

A backend name stays positional so existing scripts and option ordering keep
working. A separate subcommand for each backend would complicate requests
that combine several ecosystems.

```shell
hermeto fetch-deps pip --path service --path worker --requirements-file prod.txt
hermeto prepare gomod --path service --env-file build.env
```

Repeated paths replace the default root selection. All selected projects
receive the same options regardless of order. Each project resolves files
relative to its own directory according to its backend's rules.

Shorthand and JSON use the same request validation. JSON remains the way
to express mixed backends, nested settings, or different options per project.
Combining shorthand with JSON would make precedence ambiguous, so the CLI
rejects it before cleanup. Yarn Classic rejects the workspace shorthand and
retains its existing behavior for JSON.

Existing file precedence, extensionless [JSON files][JSON file input],
[long inline input][Long inline input fix], legacy flags, exit codes, and
[configuration][Configuration] precedence remain unchanged. Deprecated
flags stay accepted. Removing them requires a separate decision.

## Option scopes

Here, a project is a package input identified by backend type and path within
the source repository, not one of its downloaded dependencies.

| Scope | Examples | Representation |
| --- | --- | --- |
| Application | Logging, configuration file, strict/permissive mode | Existing root CLI options and application configuration |
| Request | Source directory, output directory, SBOM format | Options on `fetch-deps` or `prepare` |
| Project | Go CGO behavior, pip requirements files, workspace selection | Backend-specific package input fields |
| Backend output | DNF settings for RPM repositories shared by the request | Optional `backend_options` in the JSON envelope |
| Build preparation | Target mount location, environment output, repository overrides | Options on `generate-env`, `inject-files`, or `prepare` |

## Project and backend settings

```json
{
  "packages": [
    {"type": "gomod", "path": "service", "cgo_disable": true},
    {"type": "gomod", "path": "worker", "cgo_disable": false},
    {"type": "rpm", "path": "rpms"}
  ],
  "backend_options": {
    "rpm": {
      "dnf": {
        "baseos": {"gpgcheck": "1", "enabled": "1"}
      }
    }
  }
}
```

### Go

A project inherits the combined CLI and JSON `cgo-disable` flag unless it
sets `cgo_disable` explicitly. An explicit `false` leaves CGO at its normal
environment default. This affects prefetch only. Duplicate projects are
compared after inheritance so equivalent settings agree and conflicts fail.

### RPM

The [RPM options discussion][] identified a mismatch between project inputs
and repositories shared across architectures. TLS stays project-specific
because it controls downloads. DNF settings apply to the combined output.

| Input | Effect |
| --- | --- |
| Legacy project `options.dnf` only | Keep the last nonempty map and warn on multiple maps |
| Fetch `backend_options.rpm.dnf` | Replace the legacy map, warning when both supply settings. An empty map clears it |
| Injection `--backend-options` file | Overlay individual keys by repository for this invocation only |

Only RPM DNF settings are supported in the new interface. Fetch requires
an RPM project and warns about unmatched repository IDs. Injection requires
existing repositories and rejects unknown IDs before writing files. A match
on any architecture suffices. The reserved `main` section remains ignored,
and Hermeto generates the local `baseurl`.

The build configuration keeps its existing `options.rpm.dnf` schema. Older
outputs remain readable. Injection leaves the saved configuration unchanged.

## Build preparation

The [combined-command discussion][] motivates `prepare`. It fetches once,
optionally runs injection with `--inject-files`, then writes the environment
to `hermeto.env` in the output directory by default. Injection is opt-in
because it can change the source tree. Both stages share `--for-output-dir`.

Validate the environment format and destination before clearing dependencies.
Protect `deps/`, `bom.json` and `.build-config.json` from environment writes.
Stop on the first failed stage and preserve its exit code. Earlier output
may remain. The command provides no rollback.

## Logging

Interactive fetches show one start and one completion or failure per backend.
Non-terminal stderr and DEBUG default to detailed logs for CI and diagnostics.
Explicit `--log-summary` or `--no-log-summary` wins. Severity thresholds,
warnings, color controls and machine-readable stdout retain their usual behavior.

See [Usage][] for command examples and supported options.

[Hermeto CLI redesign]: https://github.com/hermetoproject/hermeto/issues/533
[RPM options discussion]: https://github.com/hermetoproject/hermeto/pull/522
[JSON file input]: https://github.com/hermetoproject/hermeto/pull/1078
[Long inline input fix]: https://github.com/hermetoproject/hermeto/pull/1088
[combined-command discussion]: https://github.com/hermetoproject/hermeto/issues/533#issuecomment-2362293911
[Usage]: ../usage.md
[Configuration]: ../configuration.md

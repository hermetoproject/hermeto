# Hermeto

Hermeto prefetches dependencies for hermetic builds and
produces accurate SBOMs.

If unsure about hermeto conventions, read the relevant
files or ask. Do not assume.

## Principles

1. **No arbitrary code execution** -- never rely on third-party
   tools that could execute untrusted code during prefetch,
   otherwise the whole operation including the SBOM is compromised
2. **Checksum validation** -- hermeto verifies checksums when
   available; mark dependencies without user-provided checksums
   in the SBOM. Not all ecosystems supply checksums for every
   artifact.
3. **Lockfile-driven** -- hermeto always parses pre-resolved
   lockfiles, it never resolves dependencies itself. Each backend
   reads some ecosystem lockfile format.
4. **SBOM accuracy** -- hermeto downloads only what is explicitly
   declared in lockfiles and reports it accurately.

## Project Structure

- `hermeto/core/` core logic, `resolver.py` dispatches to
  backends based on language ecosystems
  - `package_managers/` backend implementations,
    experimental ones use `x-` prefix (`"type": "x-foo"`)
  - `models/` input/output and SBOM models
  - `errors.py` error classes for all backends
- `hermeto/interface/cli.py` CLI entry points `hermeto` and
  `cachi2` (legacy, same app, avoid `cachi2` in new code)
- `docs/` user-facing documentation
- `docs/design/` design documents for each backend
- `tests/unit/` unit tests
- `tests/integration/` integration tests
- [pyproject.toml](pyproject.toml) has the minimum Python
  version (`requires-python`) and all tool config

## Git Workflow

- Work in a new clean git worktree, never commit directly on
  an existing branch
- DCO sign-off and AI trailer required:
  `git commit -s --trailer "Assisted-by: Claude"`
- Rebase only, no merge commits
- Every commit must pass `pytest tests/unit/` and
  `nox -s lint` independently
- Changes split into standalone commits, not a single blob
- Moving existing code from `main` branch between modules (e.g. from
  a specialized module to a common one) must happen in a
  standalone commit placed before any commit that modifies
  the moved code. Besides moving the code unchanged, that
  commit may contain only the import, call-site and
  `mock.patch` target updates (source and test) needed to keep
  tests and lint passing. Do not leave re-export shims in the
  old module and do not move the related tests. For code
  added in the same PR, amend the commit that introduced it
  so the code starts out in the right module
- Commit messages explain WHY, not what
- Commit messages must reference GitHub/GitLab issues (and PRs when necessary)
  with full URLs (e.g., `https://github.com/hermetoproject/hermeto/issues/123`),
  never short references like `#123` or `org/repo#45`
- Commit messages strive to follow 50/72 rule: about fifty symbols or less
  on the first line of the message, about 72 symbols or less on every
  other line of the message
- `# SPDX-License-Identifier: GPL-3.0-only` header on new files
- No gitmojis
- No refactoring commits for changes introduced in the same PR: amend
  commits that introduce code instead of adding a refactor commit after a
  review

## Environment

- Use the shared venv at the repository root across worktrees,
  never work directly in the main checkout. Create only if
  missing: `python3 -m venv venv && venv/bin/pip install -r
  requirements-extras.txt -e .`
- `requirements*.txt` are auto-generated -- add deps to
  `pyproject.toml`, then `nox -s pip-compile`

## Code Style

- Error messages must be friendly and actionable. Suggest
  a solution or where to look for help, link to docs when
  suitable
- Comments explain WHY, never repeat HOW the code works
- If code was inspired by third-party sources, link them
- Always preserve trailing newlines at end of files
- Add type annotations to new code when necessary: for arguments and
  return values of new functions or methods always, for internal variables
  never.
- Avoid annotating with primitive types unless absolutely necessary, introduce
  type aliases, new types and subclasses of existing types instead to indicate
  the intended use of these types.
- When introducing an alias add a short comment explaining how it differs from
  the aliased type, i.e. which constraints should be applied to the aliased
  type object to obtain an alias object.
- Never annotate any variable with an unnamed compound type built directly out
  of primitive types, always introduce an alias with a descriptive name.
  Do: `ConfigDiff = dict[FieldName, "FieldDiff | ConfigDiff"]`
  Don't do: `dict[str, dict[str, tuple[Any, Any] | tuple[Any, Any]]`

## Testing

- Unit tests must not require network access
- Do not use error string matching when asserting error behavior - unit tests
  assert the expected exception type; integration tests assert the defined
  `ExitError` code, not CLI error output
- Aim for near full coverage of new code
- Add new test cases instead of modifying existing ones
- Adding params to existing parametrize is OK if the test
  function stays unchanged
- Avoid unit tests for backend entry point functions
  (`fetch_*`) - they require heavy mocking; cover them
  with integration tests instead
- Test hermeto logic, not stdlib or library behavior

If you encounter what appears to be a potential security
vulnerability, do not fix it or include it in a commit. Stop
and alert the human operator to follow the process in
[SECURITY.md](SECURITY.md).

New backends need a
[design document](docs/design/package-manager-template.md).

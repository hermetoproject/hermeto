# Contributing to Hermeto

## Table of contents

* [How to start a contribution](#how-to-start-a-contribution)
  * [I would like to contribute, but I am not sure where to start](#i-would-like-to-contribute-but-i-am-not-sure-where-to-start)
  * [How we deal with larger features](#how-we-deal-with-larger-features)
  * [Hermeto's ethos](#hermetos-ethos)
* [Development](#development)
  * [Virtual environment](#virtual-environment)
  * [Toolbox image](#toolbox-image)
  * [Experimental features](#experimental-features)
  * [Coding standards](#coding-standards)
  * [Pull request guidelines](#pull-request-guidelines)
  * [Error message guidelines](#error-message-guidelines)
  * [Test guidelines](#test-guidelines)
  * [Comment guidelines](#comment-guidelines)
  * [Unit tests](#unit-tests)
  * [Integration tests](#integration-tests)
  * [Adding new dependencies to the project](#adding-new-dependencies-to-the-project)
* [Releasing](#releasing)

## How to start a contribution

The team always encourages early communication for all types of contributions. Found a bug or see something that could be improved? Open an issue. Want to address something bigger like adding new package manager support or overhauling the entire project? Open an issue or start a Discussion on Github. This way, we can give you guidance and avoid your work being wasted on an implementation which does not fit the project's scope and goal.

Alternatively, submit a pull request with one of the following

* A high-level design of the feature, highlighting goals and key decision points.
* A proof-of-concept implementation.
* In case the change is trivial, you can start with a draft or even provide a PR with the final implementation.

When working on a pull request please make sure that you have followed [pull
request guidelines](#pull-request-guidelines). For AI-assisted contributions,
make sure to comply with the [AI Contribution Policy](AI_CONTRIBUTION_POLICY.md).
Please consult [Development](#development) section, it contains a lot of helpful
information which will make contributing fast and pleasant process.

### I would like to contribute, but I am not sure where to start

Do not pick issues right away, especially those which look complex or
partially defined. For starters consider working on easier fixes to
get familiar with review and contribution processes. Begin with
reading the documentation and trying to follow the examples.
If you find something factually wrong or unclear or even a typo then
create a pull request to address that (note, no need to create a separate
issues for small changes like that). Any behavior oddities like inconsistent
error messages or confusing error messages found this way
could also be good candidates for the first (or second) pull request.

Once it is clear how to run the project, the tests, and how to contribute changes
one could venture deeper into the code: find a package manager that is familiar or
sparks the brightest interest and study its implementation. The code is meant to
be easy to comprehend, if it is not, if, for example, naming or separation
of concerns is confusing, or a docstring is misleading, then it is a good candidate for
a small refactoring pull request. After a few such changes it will make sense to
revisit the issues tracker and pick something more substantial.

### How we deal with larger features

Implementing a larger feature (such as adding a new package manager) is usually a very long and
detailed effort. This type of work does not fit well into a single pull request; after several
comment threads it becomes almost unmanageable (for you) and very hard to review (for us). For that
reason, we request the following:

- Submit a design document that supplements the code. For new package managers, we have a
  [design template](docs/design/package-manager-template.md) that can help guide the implementation.
- New package managers should mark themselves as "experimental" by adding the `x-` prefix to its name.
- Submit small pull requests, with each one implementing a single piece of the overall feature.
  Experimental features do not need to work end to end, though these should provide warnings/errors
  for missing functionality when possible.

Note the following:

* Experimental features are not fully endorsed by the maintainers, and maintainers will not provide support.
* Experimental features are not production-ready and should never be used in production.
* Always expect that an experimental feature can be fully dropped from this project without any prior notice.
* A feature toggle is needed to allow users to opt-in. This is currently handled by prefixing the package manager name with `x-`
  (e.g.`"type": "x-foo"` instead of `"type": "foo"`).
* All SBOMs produced when an experimental feature is used will be marked as such.

If, for some reason, you feel this proposed workflow does not fit the feature you're contributing, please reach out to the maintainers so we can provide an alternative.

#### Making experimental features production-ready

When a feature's development has reached a stable point, you can propose making it an official part of the project. This signals to users that the feature is production-ready. To communicate this intent to the maintainers, open a pull request containing a Design Document with an outline of the implementation, and a clear statement of all decisions which were made (as well as their rationale).

Once maintainers are confident that they have enough information to maintain the new feature as officially supported they will accept it and help with moving it out from under experimental flag.

### Hermeto's Ethos

Whenever adding a new feature to Hermeto, it is important to keep these fundamental aspects in mind

1. Report prefetched dependencies as accurately as possible

    Hermeto's primary goal is to prefetch content and enable hermetic builds. But hermetic builds are only useful if they end up providing a more accurate SBOM than a non-hermetic build would. Hermeto strives to download only what's explicitly declared in a project's source code, and accurately report it in the resulting SBOM.

2. Avoid arbitrary code execution

    Some package manager implementations rely on third-party tools to gather data or even for fetching dependencies. This brings the risk of arbitrary code execution, which opens the door for random things to be part of the prefetched content. This undermines the accuracy of the SBOM, and must be avoided at all costs.

3. Always perform checksum validation

    The content provided to the build will only be safe if all of the downloaded packages have their checksums verified. In case a mismatch is found, the entire request must be failed, since the prefetched content is tainted and is potentially malicious. There are two types of checksums: server-provided and user-provided. Hermeto prefers but does not require the latter. Every dependency which does not have a user-provided checksum verified, must be clearly marked as such in the resulting SBOM (e.g. see 'pip' support). All dependencies must have at least one checksum in order to be considered validated.

4. Favor reproducibility

    Always use fully resolved lockfiles or similar input files to determine what content needs to be download for a specific project (e.g. npm's `package-lock.json`, a `pip-compile` generated `requirements.txt`, etc). Resolving the dependencies during the prefetch will prevent its behavior from being deterministic—in other words, the same repository and the same commit hash should always result in identical prefetch results.

## Development

### Virtual environment

Set up a virtual environment that has everything you will need for development:

```shell
python3 -m venv venv
venv/bin/pip install --upgrade pip
venv/bin/pip install -r requirements-extras.txt
venv/bin/pip install -e .
```

This installs the Hermeto CLI in [editable mode](https://setuptools.pypa.io/en/latest/userguide/development_mode.html),
which means changes to the source code will reflect in the behavior of the CLI without the need for reinstalling.

The `python-3.11` Nox session tests the minimum supported Python
version. It uses uv to download that interpreter if needed, without changing your
system Python.
Other Python sessions use **locally installed interpreters only**, i.e. missing
interpreters are not downloaded for those.

Running `nox` includes the minimum supported Python version session as well as
the newer runtime sessions. You can select a particular python version session
with `nox -s python-3.X`.

The CLI also depends on the following non-Python dependencies:

```shell
dnf install golang-bin git
```

### Toolbox image

Hermeto depends on several language runtimes and tools (Go, Node.js, Rust, Ruby,
Python) which all need to be installed on your local system. To
make this easier, we publish a [toolbox](https://containertoolbx.org/) container
image that ships all of them pre-installed to make development of Hermeto more
convenient. The image is based on our production image with the necessary
toolbox bits layered on top, so it is not a full blown toolbox image (it lacks
some desktop integration features), but it provides everything you need for
command-line development and testing of Hermeto.

Pull the nightly build from our GitHub registry:

```shell
podman pull ghcr.io/hermetoproject/hermeto-toolbox:nightly
```

Or build it yourself from the current checkout:

```shell
podman build --target toolbox -t hermeto-toolbox .
```

Then create and enter a toolbox container (use the pulled image reference instead
of `localhost/hermeto-toolbox` if you didn't build it locally):

```shell
toolbox create --image localhost/hermeto-toolbox hermeto-toolbox
toolbox enter hermeto-toolbox
```

Once inside the container, install Hermeto in editable mode so that your source
changes take effect immediately:

```shell
/venv/bin/pip install -e ~/path/to/hermeto
```

A toolbox container persists across `toolbox enter` sessions, so this setup only
needs to be done once per container.

> [!CAUTION]
> Toolbox bind-mounts your home directory (`$HOME`) into the container. This is
> what makes your dotfiles, git checkouts, and editor configuration seamlessly
> available inside, but it also means that file operations in the container
> directly affect your host filesystem. Treat the toolbox as a convenience layer
> for dependencies, not as a sandbox.

### Experimental features
Use `x-<pkg>` in the request JSON to enable an experimental package manager (positional argument, not a CLI flag).
Example: `hermeto fetch-deps --source . '[{"type": "x-foo"}]'`
Please refer to other existing package managers to see how they're enabled and wired to the CLI.

From a user interface perspective, for CLI invocation, the only difference between regular and
experimental package managers is the `x-` prefix in the type name.
However experimental package managers are not fully supported which means that the functionality is
provided as a technical preview, with no stability, correctness, or backwards compatibility guarantees.
Experimental package managers must always be considered a work in progress and never be relied upon in
production.

> [!NOTE]
> `--dev-package-managers` is deprecated (no-op) and will be removed; use `x-<pkg>`.

### Coding standards

Hermeto's codebase relies on Ruff & other code quality tools to conform to common and widely used
standards:

* [Ruff](https://docs.astral.sh/ruff/rules/) for formatting, import sorting, and linting
* [mypy](https://mypy.readthedocs.io/en/stable/) for type-checking.
  Please include type annotations for new code when necessary (e.g. to function
  signature when introducing a new function).
  Please avoid annotations with primitive types whenever possible, introduce
  appropriate aliases or subtypes instead.
* [pytest](https://docs.pytest.org/en/7.1.x/) to run unit tests and report coverage stats. Please aim for (near) full
  coverage of new code.

Options for all the tools are configured in [pyproject.toml](./pyproject.toml).

Run all the checks that your pull request will be subjected to:

```shell
nox
```

### Pull request guidelines

Observe the following guidelines when submitting a pull request for review

**Do:**

* Write clear and informative *commit messages*, explain the "WHY"
* Strive to follow 50/72 rule for commit messages
* Use PR description to provide further explanation or context about the PR topic
* Sign off all your commits ([DCO](https://developercertificate.org))
* Use your full name and a valid, deliverable email address for commit
  authorship. The notion of a "known identity" is open to interpretation. We simply require a real full name
  rather than a pseudonym or handle (sorry, no anonymous contributions). The same applies to your DCO sign-off. If you set
  your `user.name` and `user.email` git configuration options, you can sign your commits
  automatically with `git commit -s`
* Split changes into several self-contained commits
* Rebase frequently
* Amend existing commits rather than add fixup commits during review
* Run linters & unit tests before opening a PR
* Ensure every single commit passes CI

**Don't:**

* Use gitmojis anywhere, they only add noise
* Squash all changes into a single massive commit unless it is a simple or self-contained change

**Tips:**

* Use GitHub comments to further clarify background for the implementation if needed
* Use diagrams, sample code, and links to specific parts of external documentation
* Respond to review comments - responding with "Done" is often enough to indicate that a thread can be resolved
* Resolve trivial (e.g. nitpicks) review threads yourself, leave the rest to the reviewers

### Error message guidelines

We try to keep error messages friendly and actionable.

* If there is a known solution, the error message should politely suggest the solution
  * Include a link to the documentation when suitable
* If there is no known solution, suggest where to look for help
* If retrying is a possible solution, suggest retrying and where to look for help if the issue persists

The error classes aim to encourage these guidelines. See the [errors.py](hermeto/core/errors.py) module.

### Comment guidelines

In general, consider adding comments to the code whenever there exists any context which is not obvious from the code alone. When writing a comment do not repeat how a piece of code works, do explain why this is needed.

If your code was inspired by any third-party sources, consider adding a comment with a link to these sources.

### Test guidelines

When extending an existing feature, please add a new test case instead of modifying any existing ones. Large test scenarios with many branching paths are very hard to understand and to maintain. It is ok to copy and paste large parts of an existing test if needed for a new scenario. It is also fine to add a new parameter group to an existing test, as long as the test function remains unchanged.

When contributing a new negative test please avoid string matching for
exception or log messages unless absolutely necessary, that creates coupling
between the code and tests. Use exception types in unit tests and exit codes in
integration tests instead. Add new exception types when there is a need to
differentiate between similar, but distinct failure modes.

### Unit tests

When implementing a unit test please avoid interactions with file system
unless absolutely necessary. File system is an entity external to the
written code and it should not matter where the data for a business
logic unit come from; file system access in Python is robust and well-tested
outside of the project's scope. Please consider restructuring your code first
by separating data retrieval and processing and add file system-interacting
tests only once it is clear it cannot be easily done some other way.

Run all unit tests (but no other checks):

```shell
nox -s python-3.11
```

For finer control over which tests get executed, e.g. to run all tests in a specific file, run:

```shell
nox -s python-3.11 -- tests/unit/test_cli.py
```

Even better, run it stepwise (exit on first failure, re-start from the failed test next time):

```shell
nox -s python-3.11 -- tests/unit/test_cli.py --stepwise
```

You can also run a single test class or a single test method:

```shell
nox -s python-3.11 -- tests/unit/test_cli.py::TestGenerateEnv
nox -s python-3.11 -- tests/unit/test_cli.py::TestGenerateEnv::test_invalid_format
nox -s python-3.11 -- tests/unit/extras/test_envfile.py::test_cannot_determine_format
```

In short, nox passes all arguments to the right of `--` directly to pytest.

### Integration tests

See [tests/integration/README.md](tests/integration/README.md) for full details
on running integration tests, available environment variables, adding new test
scenarios and more.

### Adding new dependencies to the project

Sometimes when working on adding a new feature you may need to add a new dependency to the project.
Usually, one commonly goes about it by adding the dependency to one of the ``requirements`` files
or the more modern and standardized ``pyproject.toml`` file.
In our case, dependencies must always be added to the ``pyproject.toml`` file as the
``requirements`` files are generated by the ``pip-compile`` tool to not only pin versions of all
dependencies but also to resolve and pin transitive dependencies. Since our ``pip-compile``
environment is tied to Python 3.11, we have a nox session that runs the tool in a container
image so you don't have to install another Python version locally just because of this. To
re-generate the set of dependencies, run the following in the repository and commit the changes:

```shell
nox -s pip-compile
```

### Troubleshooting

Below are common issues that you may encounter while developing your contribution to Hermeto.

#### Unable to compile `createrepo-c` wheel

In some circumstances your system may try to compile the `createrepo-c` Python wheel from source
code. Unfortunately this requires several C-headers to be present on your system, which can be
challenging to chase down.

This situation can usually be resolved in one of two ways:

1. Check if a new version of the `createrepo-c` wheel has been published. If yes, then update the
   dependency per instructions above.
2. Otherwise add the required C dependencies to your system. Below are the package names used by
   Fedora with the necessary dependencies. Note that package names may not be the same on other
   Linux distributions:
   - `bzip2-devel` (provides `bzip2` C headers)
   - `cmake`
   - `gcc` (C compiler)
   - `glib2-devel`
   - `libmodulemd-devel`
   - `libzstd-devel`
   - `ninja-build` (build tool)
   - `python3-devel` (Python development headers)
   - `rpm-devel`
   - `sqlite-devel`

On Fedora systems, these can be installed using `dnf`:

```shell
sudo dnf install -y bzip2-devel cmake gcc glib2-devel libmodulemd-devel libzstd-devel ninja-build python3-devel rpm-devel sqlite-devel
```

## Releasing

To release a new version of Hermeto, simply create a [GitHub release](https://github.com/hermetoproject/hermeto/releases).
Note that Hermeto follows [semantic versioning](https://semver.org/) rules.

## Release schedule

This project follows a weekly release schedule, with planned releases every Tuesday. If there is no
significant content to ship on a given release day, we may skip it. Urgent bug and security fixes
are released promptly as needed at the team’s discretion.
Should we encounter any CI issues on the day of a release, we either release immediately after the
issue is resolved or skip the release based on the nature of the changes (urgent vs regular).

# [uv][]

## Prerequisites

To use Hermeto with uv locally one must make sure that *pyproject.toml* and
*uv.lock* are present in the project directory. In case the project to be
built has build dependencies *uv* and *pybuild-deps* will be needed to
prepare for an offline build
(see [Limitation: build dependencies](#limitation-build-dependencies)
subsection), no additional tools or configuration files are necessary
otherwise.

## Usage

Each dependency is downloaded into `${output-directory}/deps/uv` directory
where `${output-directory}` is a directory chosen to store Hermeto output
{`hermeto-output` by default, it can be changed by passing `--output` option
to `fetch-deps` command). After fetching dependencies Hermeto creates
a set of modifications to *uv.lock* which must be applied for *uv* to be able
to build the project.

After prefetching the dependencies, one will need to patch the lock file
to make it ready for offline builds and generate environment variables
necessary to instruct *uv* to not attempt going online. To patch the lock file
`hermeto inject-files` subcommand should be used, it will replace all URLs
pointing to remote packages with URLs pointing to files in `hermeto-output`
directory.  Please refer to [Example](#example) section for examples of
how this could be done.

The following variables will be set to ensure the build process works
correctly:

- UV_FIND_LINKS=${output_dir}/deps/uv
- UV_FROZEN=true
- UV_NO_BINARY=true (unless binary filters are used, see below for details)
- UV_OFFLINE=true

**UV_FIND_LINKS:** the directory *uv* will be looking into for dependencies
when building the package.

**UV_FROZEN:** prevents *uv* from re-resolving *pyproject.toml*.

**UV_NO_BINARY:** when set instructs *uv* to ignore any wheels that are present
and build from sdists instead. This is the default behavior, however if a user
specifies binary filters requesting some or all packages to be consumed as
wheels it will not be emitted which will make *uv* consume provided wheels
(unless a user explicitly sets the variable to `true` for some reason).

**UV_OFFLINE:** disables network access for *uv* and its subcommands.

### Binary filtering

*uv* package manager supports binary filtering in the same way *pip* supports
it. Please refer to [pip documentation][] for further information.

### Limitation: build dependencies

At present there is no direct way to handle build dependencies in *uv*. In
case when a project to be built relies on any build dependencies they must be
resolved as a separate step.

To resolve build dependencies one will need to use [pybuild-deps][] tool.
At the time of writing `pybuild-deps` does not fully support *uv*-based
projects, so one must first extract dependencies into `requirements.txt`:

```bash
uv export --format requirements-txt  -o requirements.txt
```

After that one should use `pybuild-deps` to extract build dependencies data:

```bash
pybuild-deps compile -o requirements-build.txt requirements.txt
```

Once `requirements-build.txt` is generated Hermeto could be used to fetch
all dependencies. After that a build can be run as usual.

> [!NOTE]
> If a build fails due to *uv* complaining about a missing build
> dependency when this dependency is clearly present in the output directory
> it might require passing it a `--no-index` flag through CLI.

## Example

### Fetch dependencies

The following command should be run in a project's directory to prefetch the
project's dependencies specified in a *uv.lock*.

```bash
hermeto fetch-deps uv
```

### Generate environment variables

Running

```bash
hermeto generate-env hermeto-output/ -o hermeto.env  --for-output-dir /tmp/hermeto-output
```

will generate a file which, when sourced, will set several variables telling
*uv* where to look for dependencies.

### Inject project files

To update the lockfile to point to correct dependencies location one will need
to run the following command:

```bash
hermeto inject-files --for-output-dir /tmp/hermeto-output hermeto-output
```

`--for-output-dir` option could be used to specify the location where
`hermeto-output` will be mounted in container build environment:

### Build the image offline

After using the `fetch-deps`, `inject-files` and `generate-env` commands to set
up the directory, the project can be built hermetically. Below is a snippet
of a Dockerfile with basic instructions to build a uv-based project

```dockerfile
FROM docker.io/astral/uv:latest

WORKDIR /app
...

RUN . /tmp/hermeto.env && uv build
...
```

Assuming `hermeto-output` was chosen as the location to store the dependencies
and `hermeto.env` was chosen as the file name for storing environment options
the following command will build a container with the uv-based app:

```bash
podman build . \
  --volume "$(realpath ./hermeto-output)":/tmp/hermeto-output:Z \
  --volume "$(realpath ./hermeto.env)":/tmp/hermeto.env:Z \
  --network none \
  --tag my-python-uv-app
```

[uv]: https://docs.astral.sh/uv/
[pybuild-deps]: https://pybuild-deps.readthedocs.io/en/latest/index.html
[pip documentation]: https://github.com/hermetoproject/hermeto/blob/main/docs/pip.md#building-with-wheels

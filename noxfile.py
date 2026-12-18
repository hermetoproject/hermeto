"""
Flexible test automation with Python for this project.

To run all sessions, run the following command:
$ nox

To run a specific session, run the following command:
$ nox -s <session-name>

To run a session with additional arguments, run the following command:
$ nox -s <session-name> -- <additional-arguments>

To list all available sessions, run the following command:
$ nox -l
"""

import os
import re
from pathlib import Path

import nox
from nox.sessions import Session
from nox.virtualenv import HAS_UV

# TODO: Remove this hacky check when we bump Python version to 3.12
if not HAS_UV:
    raise SystemExit(
        "The Nox uv backend is required for Python 3.11.4 testing. "
        "Refresh the environment where Nox is installed:\n"
        "  python -m pip install -r requirements-extras.txt"
    )

# Run the minimum-version check before the optional newer-version checks.
nox.options.sessions = ["lint", "python-3.11", "python"]

# reuse virtual environment for all sessions
nox.options.reuse_venv = "always"

# use venv as the default virtual environment backend
nox.options.default_venv_backend = "venv"


def install_requirements(session: Session) -> None:
    """Install requirements for all sessions."""
    session.install("--no-deps", "-r", "requirements-extras.txt")


def parse_supported_python_versions() -> list[str]:
    """Parse supported Python versions from pyproject.toml."""
    pyproject = Path("pyproject.toml").read_text()
    versions = re.findall(r'"Programming Language :: Python :: (3\.\d+)"', pyproject)

    return versions


@nox.session()
def lint(session: Session) -> None:
    """Run linters."""
    exc = None
    install_requirements(session)
    cmds = [
        "ruff check hermeto tests noxfile.py skills/scripts/review-prep",
        "ruff format --check --diff hermeto tests noxfile.py skills/scripts/review-prep",
        "mypy --install-types --non-interactive hermeto tests noxfile.py skills/scripts/review-prep",
    ]

    for cmd in cmds:
        try:
            session.run(*cmd.split(), *session.posargs, silent=True)
        except Exception as e:
            exc = e
    if exc:
        raise exc


@nox.session(name="ruff-fix")
def ruff_fix(session: Session) -> None:
    """Run ruff with auto-fix for linting and formatting."""
    exc = None
    install_requirements(session)
    cmds = [
        "ruff check --fix hermeto tests noxfile.py skills/scripts/review-prep",
        "ruff format hermeto tests noxfile.py skills/scripts/review-prep",
    ]

    for cmd in cmds:
        try:
            session.run(*cmd.split(), *session.posargs, silent=True)
        except Exception as e:
            exc = e
    if exc:
        raise exc


def unit_tests(session: Session) -> None:
    """Run unit tests and generate coverage report."""
    if session.python == "cpython3.11.4":
        version = session.run(
            "python", "-c", "import platform; print(platform.python_version())", silent=True
        )
        # Nox reuses environments, which may predate the exact-version requirement.
        if version is not None and version.strip() != "3.11.4":
            session.error(
                "This session requires exactly Python 3.11.4. "
                "Recreate its environment with nox -s python-3.11 --reuse-venv=never."
            )

    install_requirements(session)
    # install the application package
    session.install(".")
    # disable color output in GitHub Actions
    env = {"TERM": "dumb"} if os.getenv("CI") == "true" else None
    cmd = "pytest --log-level=DEBUG --doctest-modules hermeto tests/unit"

    if not session.posargs:
        # enable coverage when no pytest positional arguments are passed through
        cmd += " --cov=hermeto --cov-config=pyproject.toml --cov-report=term --cov-report=html --cov-report=xml --no-cov-on-fail"

    session.run(*cmd.split(), *session.posargs, env=env)


# Production(current) and newer Python version session configurations differ and it has to be
# configured prior running a session, hence 2 separate invocations
# TODO: drop the following hunks when we bump Python version to 3.12
_session = nox.session(
    name="python-3.11",
    python="cpython3.11.4",
    venv_backend="uv",
    download_python="auto",
)
_session(unit_tests)

_session = nox.session(
    name="python",
    python=[version for version in parse_supported_python_versions() if version != "3.11"],
    download_python="never",
)
_session(unit_tests)


def _run_integration_tests(session: Session, env: dict[str, str]) -> None:
    install_requirements(session)
    cmd = "pytest --log-cli-level=WARNING tests/integration"
    session.run(*cmd.split(), *session.posargs, env=env)


@nox.session(name="integration-tests")
def integration_tests(session: Session) -> None:
    """Run integration tests."""
    _run_integration_tests(session, {})


@nox.session(name="all-integration-tests")
def all_integration_tests(session: Session) -> None:
    """Run all integration tests that are available."""
    _run_integration_tests(
        session,
        {
            "HERMETO_TEST_LOCAL_NEXUS": "1",
            "HERMETO_TEST_LOCAL_NEXUS_PROXY": "1",
        },
    )


@nox.session(name="generate-test-data")
def generate_test_data(session: Session) -> None:
    """Run all integration tests that are available and update SBOMs."""
    _run_integration_tests(
        session,
        {
            "HERMETO_TEST_GENERATE_DATA": "1",
        },
    )


@nox.session(name="pip-compile")
def pip_compile(session: Session) -> None:
    """Update requirements files."""
    compile_cmds = [
        "pip install uv",
        # requirements.txt
        "uv pip compile --generate-hashes --output-file=requirements.txt --python=3.11 --no-strip-markers pyproject.toml",
        # requirements-build.txt
        "uv pip compile --generate-hashes --output-file=requirements-build.txt --python=3.11 --no-strip-markers requirements-build.in",
        # requirements-extras.txt
        "uv pip compile --all-extras --generate-hashes --output-file=requirements-extras.txt --python=3.11 --no-strip-markers pyproject.toml",
    ]
    pwd = os.environ["PWD"]
    cmd = [
        "podman",
        "run",
        "--rm",
        "--volume",
        f"{pwd}:/hermeto:rw,Z",
        "--workdir",
        "/hermeto",
        "mirror.gcr.io/library/python:3.11-alpine",
        "sh",
        "-c",
        " && ".join(compile_cmds),
    ]
    session.run(*cmd, external=True)

# SPDX-License-Identifier: GPL-3.0-only
import filecmp
import tarfile
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import git
import pytest

from hermeto.core.errors import (
    FetchError,
    GitRemoteNotFoundError,
    NotAGitRepo,
    PackageRejected,
    UnsupportedFeature,
)
from hermeto.core.rooted_path import RootedPath
from hermeto.core.scm import RepoID, clone_as_tarball, get_repo_for_path, get_repo_id

INITIAL_COMMIT = "78510c591e2be635b010a52a7048b562bad855a3"


class TestRepoID:
    @pytest.mark.parametrize(
        "repo_url, expect_result",
        [
            # scp-style
            ("git.host.com:some/path", "ssh://git.host.com/some/path"),
            ("git.host.com:/some/path", "ssh://git.host.com/some/path"),
            ("user@git.host.com:some/path", "ssh://user@git.host.com/some/path"),
            # no-op
            ("ssh://user@git.host.com/some/path", "ssh://user@git.host.com/some/path"),
            ("https://git.host.com/some/path", "https://git.host.com/some/path"),
            # credentials
            (
                "https://student:password@github.com/student/repo.git",
                "https://github.com/student/repo.git",
            ),
            (
                "https://my-token@github.com/org/repo.git",
                "https://github.com/org/repo.git",
            ),
            (
                "https://my-token@github.enterprise.corp:8443/org/repo.git",
                "https://github.enterprise.corp:8443/org/repo.git",
            ),
            # unsupported
            (
                "./foo:bar",
                UnsupportedFeature("Could not canonicalize repository origin url: ./foo:bar"),
            ),
            (
                "/foo",
                UnsupportedFeature("Could not canonicalize repository origin url: /foo"),
            ),
        ],
    )
    @mock.patch("hermeto.core.scm.GitRepo", autospec=True)
    def test_get_repo_id_without_git(
        self, mock_repo: mock.Mock, repo_url: str, expect_result: str | Exception
    ) -> None:
        expect_commit_id = "4a481f0bae82adef3ea6eae3d167af6e74499cb2"
        mock_repo.return_value.remote.return_value.url = repo_url
        mock_repo.return_value.head.commit.hexsha = expect_commit_id
        repo_path = Path("repo")

        if isinstance(expect_result, str):
            repo_id = get_repo_id(repo_path)
            assert repo_id is not None
            assert repo_id.origin_url == expect_result
            assert repo_id.parsed_origin_url == urlsplit(expect_result)
            assert repo_id.commit_id == expect_commit_id
        else:
            with pytest.raises(type(expect_result)):
                get_repo_id(repo_path)

        mock_repo.assert_called_once_with(repo_path, search_parent_directories=True)
        mock_repo.return_value.remote.assert_called_once_with("origin")

    @mock.patch("hermeto.core.scm.GitRepo", autospec=True)
    def test_get_repo_id_no_origin_without_git(self, mock_repo: mock.Mock) -> None:
        mock_repo.return_value.remote.side_effect = GitRemoteNotFoundError("No origin remote")
        with pytest.raises(UnsupportedFeature):
            get_repo_id(Path("repo"))

    @pytest.mark.parametrize("error_type", [git.InvalidGitRepositoryError, git.NoSuchPathError])
    @mock.patch("git.Repo.__init__", autospec=True)
    def test_get_repo_id_invalid_path_without_git(
        self, mock_repo_init: mock.Mock, error_type: type[Exception]
    ) -> None:
        mock_repo_init.side_effect = error_type("repo")
        with pytest.raises(NotAGitRepo):
            get_repo_id(Path("repo"))

    def test_as_vcs_url_qualifier(self) -> None:
        origin_url = "ssh://git@github.com/foo/bar.git"
        commit_id = "abcdef1234"
        expect_vcs_url = "git+ssh://git@github.com/foo/bar.git@abcdef1234"
        assert RepoID(origin_url, commit_id).as_vcs_url_qualifier() == expect_vcs_url

    @pytest.mark.parametrize(
        "repo_url, expect_result",
        [
            ("git.host.com:some/path", "ssh://git.host.com/some/path"),
            ("git.host.com:/some/path", "ssh://git.host.com/some/path"),
            ("user@git.host.com:some/path", "ssh://user@git.host.com/some/path"),
            ("ssh://user@git.host.com/some/path", "ssh://user@git.host.com/some/path"),
            ("https://git.host.com/some/path", "https://git.host.com/some/path"),
            (
                "https://student:password@github.com/student/repo.git",
                "https://github.com/student/repo.git",
            ),
            ("https://my-token@github.com/org/repo.git", "https://github.com/org/repo.git"),
            (
                "https://my-token@github.enterprise.corp:8443/org/repo.git",
                "https://github.enterprise.corp:8443/org/repo.git",
            ),
            (
                "./foo:bar",
                UnsupportedFeature("Could not canonicalize repository origin url: ./foo:bar"),
            ),
            ("/foo", UnsupportedFeature("Could not canonicalize repository origin url: /foo")),
        ],
    )
    def test_get_repo_id_with_git_repo(
        self, repo_url: str, expect_result: str | Exception, golang_repo_path: Path
    ) -> None:
        git.Repo(golang_repo_path).create_remote("origin", repo_url)

        if isinstance(expect_result, str):
            repo_id = get_repo_id(golang_repo_path)
            assert repo_id is not None
            assert repo_id.origin_url == expect_result
            assert repo_id.parsed_origin_url == urlsplit(expect_result)
            assert repo_id.commit_id == "4a481f0bae82adef3ea6eae3d167af6e74499cb2"
        else:
            with pytest.raises(type(expect_result)):
                get_repo_id(golang_repo_path)

    def test_get_repo_id_no_origin_with_git_repo(self, golang_repo_path: Path) -> None:
        with pytest.raises(UnsupportedFeature):
            get_repo_id(golang_repo_path)

    def test_get_repo_id_invalid_path_with_git_repo(self, tmp_path: Path) -> None:
        with pytest.raises(NotAGitRepo):
            get_repo_id(tmp_path)


def test_clone_as_tarball(golang_repo_path: Path, tmp_path: Path) -> None:
    original_path = golang_repo_path
    to_path = tmp_path / "my-repo.tar.gz"

    clone_as_tarball(f"file://{original_path}", INITIAL_COMMIT, to_path)

    with tarfile.open(to_path) as tar:
        tar.extractall(tmp_path / "my-repo", filter="fully_trusted")

    my_path = tmp_path / "my-repo" / "app"

    original_repo = git.Repo(original_path)
    my_repo = git.Repo(my_path)

    assert original_repo.commit().hexsha != my_repo.commit().hexsha
    assert my_repo.commit().hexsha == INITIAL_COMMIT

    compare = filecmp.dircmp(original_path, my_path)
    assert compare.same_files == [
        ".gitignore",
        "README.md",
        "go.sum",
        "main.go",
    ]
    # go.mod is the only file that changed between the initial commit and the current one
    assert compare.diff_files == ["go.mod"]


def test_clone_as_tarball_with_subpath(rooted_tmp_path_repo: RootedPath, tmp_path: Path) -> None:
    repo_path = rooted_tmp_path_repo.path
    package_file = repo_path / "packages" / "example" / "module.py"
    package_file.parent.mkdir(parents=True)
    package_file.write_text("VALUE = 'example'\n")

    repo = git.Repo(repo_path)
    repo.index.add([package_file.relative_to(repo_path)])
    commit = repo.index.commit("Add nested package")
    to_path = tmp_path / "nested-package.tar.gz"

    clone_as_tarball(f"file://{repo_path}", commit.hexsha, to_path, subpath="packages/example")

    with tarfile.open(to_path) as tar:
        assert "app/module.py" in tar.getnames()


@pytest.mark.parametrize("subpath", ["missing", ".."])
def test_clone_as_tarball_rejects_invalid_subpath(
    rooted_tmp_path_repo: RootedPath, tmp_path: Path, subpath: str
) -> None:
    repo = git.Repo(rooted_tmp_path_repo.path)

    with pytest.raises(PackageRejected):
        clone_as_tarball(
            f"file://{rooted_tmp_path_repo.path}",
            repo.head.commit.hexsha,
            tmp_path / "invalid-subpath.tar.gz",
            subpath=subpath,
        )


def test_clone_as_tarball_wrong_url(tmp_path: Path) -> None:
    with pytest.raises(FetchError, match="Failed cloning the Git repository"):
        clone_as_tarball("file:///no/such/directory", INITIAL_COMMIT, tmp_path / "my-repo.tar.gz")


def test_clone_as_tarball_wrong_ref(golang_repo_path: Path, tmp_path: Path) -> None:
    bad_commit = "baaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaad"
    with pytest.raises(
        FetchError,
        match=f'Please verify the supplied reference of "{bad_commit}" is valid',
    ):
        clone_as_tarball(f"file://{golang_repo_path}", bad_commit, tmp_path / "my-repo.tar.gz")


@pytest.mark.parametrize(
    "path_to_check,expected_repo,expected_path_in_repo",
    [
        pytest.param(".", ".", ".", id="main_repo_root"),
        pytest.param("src", ".", "src", id="directory_in_main"),
        pytest.param("submodule", "submodule", ".", id="submodule_root"),
        pytest.param("submodule/src", "submodule", "src", id="directory_in_submodule"),
    ],
)
def test_get_repo_for_path(
    path_to_check: str,
    expected_repo: str,
    expected_path_in_repo: str,
    repo_with_submodule: git.Repo,
) -> None:
    main_repo_root = Path(repo_with_submodule.working_dir)
    expected_repo_root = main_repo_root / Path(expected_repo)

    absolute_target_path = main_repo_root / path_to_check
    absolute_target_path.mkdir(exist_ok=True, parents=True)
    relative_target_path = Path(path_to_check)

    for path_to_resolve in (absolute_target_path, relative_target_path):
        resolved_repo, resolved_relative_path = get_repo_for_path(main_repo_root, path_to_resolve)
        assert Path(resolved_repo.working_dir) == expected_repo_root
        assert resolved_relative_path == Path(expected_path_in_repo)

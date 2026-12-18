# SPDX-License-Identifier: GPL-3.0-only
import filecmp
import tarfile
from pathlib import Path
from urllib.parse import urlsplit

import git
import pytest

from hermeto.core.errors import FetchError, NotAGitRepo, PackageRejected, UnsupportedFeature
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
    def test_get_repo_id(
        self, repo_url: str, expect_result: str | Exception, rooted_tmp_path_repo: RootedPath
    ) -> None:
        repo_path = rooted_tmp_path_repo.path
        repo = git.Repo(repo_path)
        repo.create_remote("origin", repo_url)
        expect_commit_id = repo.head.commit.hexsha

        if isinstance(expect_result, str):
            repo_id = get_repo_id(repo_path)
            assert repo_id is not None
            assert repo_id.origin_url == expect_result
            assert repo_id.parsed_origin_url == urlsplit(expect_result)
            assert repo_id.commit_id == expect_commit_id
        else:
            with pytest.raises(type(expect_result), match=str(expect_result)):
                get_repo_id(repo_path)

    def test_get_repo_id_no_origin(self, rooted_tmp_path_repo: RootedPath) -> None:
        with pytest.raises(
            UnsupportedFeature,
            match="cannot process repositories that don't have an 'origin' remote",
        ):
            get_repo_id(rooted_tmp_path_repo.path)

    def test_get_repo_id_invalid_path(self, tmp_path: Path) -> None:
        with pytest.raises(NotAGitRepo):
            get_repo_id(tmp_path)

    def test_as_vcs_url_qualifier(self) -> None:
        origin_url = "ssh://git@github.com/foo/bar.git"
        commit_id = "abcdef1234"
        expect_vcs_url = "git+ssh://git@github.com/foo/bar.git@abcdef1234"
        assert RepoID(origin_url, commit_id).as_vcs_url_qualifier() == expect_vcs_url


def test_clone_as_tarball(rooted_tmp_path_repo: RootedPath, tmp_path: Path) -> None:
    original_path = rooted_tmp_path_repo.path
    original_repo = git.Repo(original_path)
    go_mod = original_path / "go.mod"
    main_go = original_path / "main.go"

    go_mod.write_text("module example.com/m\n")
    main_go.write_text("package main\n")
    original_repo.index.add([go_mod, main_go])
    initial_commit = original_repo.index.commit("Add Go module").hexsha

    go_mod.write_text("module example.com/m/v2\n")
    original_repo.index.add([go_mod])
    original_repo.index.commit("Bump to v2")

    to_path = tmp_path / "my-repo.tar.gz"

    clone_as_tarball(f"file://{original_path}", initial_commit, to_path)

    with tarfile.open(to_path) as tar:
        tar.extractall(tmp_path / "my-repo", filter="fully_trusted")

    my_path = tmp_path / "my-repo" / "app"

    my_repo = git.Repo(my_path)

    assert original_repo.commit().hexsha != my_repo.commit().hexsha
    assert my_repo.commit().hexsha == initial_commit

    compare = filecmp.dircmp(original_path, my_path)
    assert compare.same_files == ["README.md", "main.go"]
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


def test_clone_as_tarball_wrong_ref(rooted_tmp_path_repo: RootedPath, tmp_path: Path) -> None:
    repo_path = rooted_tmp_path_repo.path
    bad_commit = "baaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaad"
    with pytest.raises(
        FetchError,
        match=f'Please verify the supplied reference of "{bad_commit}" is valid',
    ):
        clone_as_tarball(f"file://{repo_path}", bad_commit, tmp_path / "my-repo.tar.gz")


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

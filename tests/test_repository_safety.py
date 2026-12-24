"""What an untrusted repository may see: not the user's files, not the login git keeps for a URL."""

import logging
import os
import tarfile
import tempfile

import git
import pytest

from novasystem import cli
from novasystem.docker import DockerExecutor
from novasystem.repository import RepositoryHandler

INSTALL_DOC = "## Installation\n\n```bash\necho ok\n```\n"
TOKEN = b"not-a-real-token"
LOGIN_URL = "https://someuser:not-a-real-token@git.invalid/acme/probe.git"


def test_documentation_link_that_leaves_the_repository_is_ignored(make_repo, tmp_path):
    private = tmp_path / "private.txt"
    private.write_text("private\n")
    repo = make_repo({"README.md": INSTALL_DOC})
    os.symlink(private, os.path.join(repo, "INSTALL.md"))
    os.symlink(tmp_path, os.path.join(repo, "docs"))
    (tmp_path / "setup.md").write_text("private\n")

    found = RepositoryHandler().find_documentation_files(repo)

    assert found == [os.path.join(repo, "README.md")]


def test_documentation_link_to_gits_own_files_is_ignored(make_repo):
    repo = make_repo({"README.md": INSTALL_DOC, "link/.git/setup.md": "private\n"}, git_repo=True)
    os.symlink(os.path.join(".git", "config"), os.path.join(repo, "INSTALL.md"))
    os.symlink(os.path.join("link", ".git"), os.path.join(repo, "docs"))

    assert RepositoryHandler().find_documentation_files(repo) == [os.path.join(repo, "README.md")]


def test_documentation_link_inside_the_repository_is_followed(make_repo):
    repo = make_repo({"guide/main.md": INSTALL_DOC})
    os.symlink(os.path.join("guide", "main.md"), os.path.join(repo, "README.md"))

    assert RepositoryHandler().find_documentation_files(repo) == [os.path.join(repo, "README.md")]


@pytest.fixture
def login_url(make_repo, tmp_path, monkeypatch):
    """A clone URL with a login, which git fetches from a local repository (no network)."""
    source = make_repo({"README.md": INSTALL_DOC}, git_repo=True)
    (tmp_path / ".gitconfig").write_text(
        f'[url "file://{source}"]\n\tinsteadOf = {LOGIN_URL}\n'
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    return LOGIN_URL


def test_login_in_the_clone_url_is_not_left_in_the_clone(login_url, tmp_path):
    clone = RepositoryHandler(work_dir=str(tmp_path / "work")).clone_repository(login_url)

    with_login = []
    for folder, _, names in os.walk(clone):
        for name in names:
            with open(os.path.join(folder, name), "rb") as f:
                if TOKEN in f.read():
                    with_login.append(name)
    assert with_login == []
    with open(os.path.join(clone, ".git", "config")) as f:
        assert "url = https://git.invalid/acme/probe.git" in f.read()


@pytest.mark.parametrize("url", [LOGIN_URL, "https://not-a-real-token@git.invalid/acme/probe.git",
                                 "https://someuser:p@not-a-real-token@git.invalid/acme/probe.git"])
def test_login_in_the_clone_url_is_not_logged(url, monkeypatch, caplog, capsys, tmp_path):
    def clone(*args, **kwargs):
        # What git says when the token in https://token@host/ is not accepted.
        login = url.split("/acme/")[0]
        raise git.GitCommandError(["git", "clone", url], 128, f"fatal: could not read Password for '{login}'")

    monkeypatch.setenv("NOVASYSTEM_DB_PATH", str(tmp_path / "novasystem.db"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(git.Repo, "clone_from", clone)
    with caplog.at_level(logging.DEBUG):
        cli.install_repository(cli.configure_parser().parse_args(["install", url]))

    output = capsys.readouterr()
    assert "could not read Password for 'https://***@git.invalid'" in output.out
    assert TOKEN.decode() not in caplog.text + output.out + output.err
    assert TOKEN not in (tmp_path / "novasystem.db").read_bytes()


@pytest.mark.parametrize("address", [
    "git+" + LOGIN_URL,
    "someuser:not-a-real-token@git.invalid/acme/probe.git",
    "not-a-real-token@git.invalid/acme/probe.git",
    "not-a-real-token@git.invalid:acme/probe.git",
])
def test_login_in_a_mistyped_address_is_not_logged(address, monkeypatch, caplog, capsys, tmp_path):
    def clone(url, *args, **kwargs):
        # What ssh says when the token stands where a user name belongs.
        raise git.GitCommandError(["git", "clone", url], 128, url.split(":")[0] + ": Permission denied")

    monkeypatch.setenv("NOVASYSTEM_DB_PATH", str(tmp_path / "novasystem.db"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(git.Repo, "clone_from", clone)
    with caplog.at_level(logging.DEBUG):
        cli.install_repository(cli.configure_parser().parse_args(["install", address]))

    output = capsys.readouterr()
    assert "***@git.invalid" in output.out
    assert TOKEN.decode() not in caplog.text + output.out + output.err
    assert TOKEN not in (tmp_path / "novasystem.db").read_bytes()


@pytest.fixture
def copied_files():
    """Returns a function giving the files DockerExecutor copies into a container (no Docker needed)."""
    class Container:
        def exec_run(self, cmd, demux):
            return type("Result", (), {"exit_code": 0, "output": (b"1000", b"")})()

        def put_archive(self, path, archive):
            with tarfile.open(fileobj=archive) as tar:
                self.files = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
            return True

    def copy(repo_dir):
        container = Container()
        containers = type("Containers", (), {"get": lambda self, container_id: container})()
        executor = DockerExecutor(test_mode=True)
        executor.client = type("Client", (), {"containers": containers})()
        executor._copy_repository(repo_dir)
        return container.files

    return copy


def test_logins_git_keeps_in_a_local_repository_are_not_copied(make_repo, copied_files):
    repo = make_repo({"README.md": INSTALL_DOC}, git_repo=True)
    git_dir = os.path.join(repo, ".git")
    # The repository picks the names of its submodules and branches.
    submodules = ["lib", "objects", "objects/pack", "objects/ab"]
    branch_log = "logs/refs/heads/" + "ab" * 19
    for path in submodules:
        os.makedirs(os.path.join(git_dir, "modules", path))
    os.makedirs(os.path.join(git_dir, "logs", "refs", "heads"), exist_ok=True)
    for path, text in {
        "config": f'[remote "origin"]\n\turl = {LOGIN_URL}\n'
                  '[http "https://git.invalid/"]\n\textraheader = AUTHORIZATION: basic not-a-real-token\n',
        "logs/HEAD": f"0 1 A <a@b.invalid> 0 +0000\tpull {LOGIN_URL} main: Fast-forward\n",
        branch_log: f"0 1 A <a@b.invalid> 0 +0000\tpull {LOGIN_URL} main: Fast-forward\n",
        **{f"modules/{name}/config": f'[remote "origin"]\n\turl = {LOGIN_URL}\n' for name in submodules},
    }.items():
        with open(os.path.join(git_dir, path), "a") as f:
            f.write(text)

    files = copied_files(repo)

    assert [name for name, data in files.items() if TOKEN in data] == []
    assert b"url = https://git.invalid/acme/probe.git" in files["repo/.git/config"]
    # Everything else arrives unchanged, and the user's own files are not touched.
    unchanged = [name for name in files if name.startswith("repo/.git/objects/")] + ["repo/.git/index"]
    assert len(unchanged) > 3
    for name in unchanged:
        with open(os.path.join(repo, *name.split("/")[1:]), "rb") as f:
            assert files[name] == f.read()
    with open(os.path.join(git_dir, "config"), "rb") as f:
        assert TOKEN in f.read()


def test_repository_path_that_is_a_link_is_copied(make_repo, copied_files, tmp_path):
    os.symlink(make_repo({"README.md": INSTALL_DOC}), tmp_path / "link")

    assert "repo/README.md" in copied_files(str(tmp_path / "link"))

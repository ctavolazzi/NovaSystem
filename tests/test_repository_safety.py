"""What an untrusted repository may see: not the user's files."""

import os

from novasystem.repository import RepositoryHandler

INSTALL_DOC = "## Installation\n\n```bash\necho ok\n```\n"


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

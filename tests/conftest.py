"""Shared fixtures for the NovaSystem tests."""

import os
import subprocess
import textwrap
from typing import Dict

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "docker: needs a running Docker daemon; skipped when there is none"
    )


@pytest.fixture(scope="session")
def docker_client():
    """A client for the Docker daemon; skips the test when Docker is not available."""
    try:
        import docker
        client = docker.from_env()
        client.ping()
    except Exception as e:
        pytest.skip(f"Docker is not available: {e}")
    return client


@pytest.fixture(scope="session")
def docker_image(docker_client):
    """Returns a function that makes sure an image is present locally (pulling it if needed)."""
    def ensure(name: str) -> str:
        try:
            docker_client.images.get(name)
        except Exception:
            try:
                docker_client.images.pull(name)
            except Exception as e:
                pytest.skip(f"Docker image {name} is not available: {e}")
        return name
    return ensure


@pytest.fixture
def db_path(tmp_path):
    """Path of a database file of the test's own."""
    return str(tmp_path / "novasystem.db")


def write_files(root, files: Dict[str, str]) -> str:
    """Create files (dedented) under root; returns root as a string."""
    for relative_path, content in files.items():
        path = os.path.join(str(root), relative_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(content))
    return str(root)


def git(*args, cwd=None):
    """Run git with a fixed identity; returns its output."""
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
         "-c", "init.defaultBranch=main", *args],
        cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ).stdout


@pytest.fixture
def make_repo(tmp_path):
    """
    Returns a function that creates a repository directory from a {path: content} dict.

    With git=True the directory is a Git repository with one commit.
    """
    counter = [0]

    def make(files: Dict[str, str], name: str = "project", git_repo: bool = False) -> str:
        counter[0] += 1
        root = tmp_path / f"repos{counter[0]}" / name
        root.mkdir(parents=True)
        write_files(root, files)
        if git_repo:
            git("init", "-q", cwd=str(root))
            git("add", "-A", cwd=str(root))
            git("commit", "-q", "-m", "Initial commit", cwd=str(root))
        return str(root)

    return make

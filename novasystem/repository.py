"""
Repository Handler module for NovaSystem.

This module provides functionality for cloning Git repositories,
finding documentation files, and extracting relevant information.
"""

import os
import logging
import re
import shutil
import tempfile
from typing import List, Optional, Dict, Any, Tuple
from pathlib import Path
import git
import requests
from urllib.parse import urlparse

logger = logging.getLogger(__name__)
# At debug level GitPython logs git's commands and messages, which may hold a login.
logging.getLogger("git").setLevel(logging.INFO)

# URL schemes that name a repository to clone rather than a local directory.
REMOTE_URL_SCHEMES = ("http", "https", "git", "ssh", "git+ssh", "file")

# scp-like syntax accepted by git: user@host:owner/repo.git
_SCP_LIKE_URL = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:(?!//)(?P<path>.+)$")

# Documentation file names, in order of priority. Matching ignores case so
# that readme.md or Readme.md are found on case-sensitive file systems.
DOCUMENTATION_FILENAMES = [
    "README.md",
    "INSTALL.md",
    "INSTALLATION.md",
    "SETUP.md",
    "docs/README.md",
    "docs/INSTALL.md",
    "docs/installation.md",
    "docs/setup.md",
    "README.rst",
    "README.txt",
]


def _redact_url(url: str) -> str:
    """
    Hide the credentials of URLs (https://user:token@host/...) in a text.

    Also those of an address that lacks its https://, at the start of a line
    or of a quotation. The user name git@ is no secret.
    """
    return re.sub(r"(?m)(?:^|(?<=')|(?<=://))(?!git@)[^/\s]+@", "***@", url)


class RepositoryHandler:
    """
    Handles Git repository operations including cloning, file discovery, and content extraction.
    """

    def __init__(self, work_dir: Optional[str] = None):
        """
        Initialize the RepositoryHandler.

        Args:
            work_dir: Directory to clone repositories into. If None, a temporary
                directory is created the first time it is needed.
        """
        self._work_dir: Optional[str] = work_dir
        # Only a directory this handler created itself is ever deleted as a whole.
        self._owns_work_dir = False
        self.repo_dir: Optional[str] = None
        self.repo_url: Optional[str] = None

        logger.info("Repository handler initialized")

    @property
    def work_dir(self) -> str:
        """Directory repositories are cloned into (created on first use)."""
        if self._work_dir is None:
            self._work_dir = tempfile.mkdtemp(prefix="novasystem-")
            self._owns_work_dir = True
            logger.info(f"Created repository work directory: {self._work_dir}")
        return self._work_dir

    @work_dir.setter
    def work_dir(self, value: Optional[str]) -> None:
        self._work_dir = value
        self._owns_work_dir = False

    @staticmethod
    def is_remote_url(repo_url: str) -> bool:
        """
        Tell whether a repository reference is a URL to clone or a local path.

        Args:
            repo_url: URL or path given by the user.

        Returns:
            True for http(s)://, git://, ssh://, file:// and scp-like
            (user@host:owner/repo.git) URLs, False for anything else.
        """
        if _SCP_LIKE_URL.match(repo_url):
            return True
        scheme, separator, _ = repo_url.partition("://")
        return bool(separator) and scheme.lower() in REMOTE_URL_SCHEMES

    @staticmethod
    def _parse_repo_url(repo_url: str) -> Tuple[str, str]:
        """
        Extract the owner and repository name from a repository URL.

        Args:
            repo_url: URL of the repository.

        Returns:
            Tuple of (owner, name); the owner is empty when the URL has a
            single path segment.

        Raises:
            ValueError: If the URL does not name a repository.
        """
        scp_match = _SCP_LIKE_URL.match(repo_url)
        if scp_match:
            path = scp_match.group("path")
        else:
            parsed_url = urlparse(repo_url)
            if parsed_url.scheme.lower() not in REMOTE_URL_SCHEMES:
                raise ValueError(f"Invalid repository URL: {_redact_url(repo_url)}")
            if not parsed_url.netloc and parsed_url.scheme.lower() != "file":
                raise ValueError(f"Invalid repository URL: {_redact_url(repo_url)}")
            path = parsed_url.path

        path_parts = [part for part in path.strip('/').split('/') if part]
        if not path_parts:
            raise ValueError(f"Invalid repository URL: {_redact_url(repo_url)}")

        repo_name = path_parts[-1]
        if repo_name.endswith('.git'):
            repo_name = repo_name[:-4]
        repo_owner = path_parts[-2] if len(path_parts) > 1 else ""

        # The names become a directory name: keep them harmless.
        repo_name = re.sub(r"[^A-Za-z0-9._-]", "_", repo_name)
        repo_owner = re.sub(r"[^A-Za-z0-9._-]", "_", repo_owner)
        if not repo_name or set(repo_name) == {"."}:
            raise ValueError(f"Invalid repository URL: {_redact_url(repo_url)}")
        if set(repo_owner) == {"."}:
            repo_owner = ""

        return repo_owner, repo_name

    def clone_repository(self, repo_url: str) -> str:
        """
        Clone a Git repository.

        Args:
            repo_url: URL of the repository to clone.

        Returns:
            Path to the cloned repository directory.

        Raises:
            ValueError: If the URL is invalid or repository cannot be cloned.
        """
        self.repo_url = repo_url
        safe_url = _redact_url(repo_url)

        # Parse URL to get repository name
        repo_owner, repo_name = self._parse_repo_url(repo_url)

        # Create target directory. A repository cloned before (or another one
        # with the same owner and name) must not get in the way.
        os.makedirs(self.work_dir, exist_ok=True)
        base_name = f"{repo_owner}_{repo_name}" if repo_owner else repo_name
        target_dir = os.path.join(self.work_dir, base_name)
        if os.path.exists(target_dir):
            target_dir = tempfile.mkdtemp(prefix=f"{base_name}-", dir=self.work_dir)

        try:
            logger.info(f"Cloning repository {safe_url} into {target_dir}")

            # Clone the repository. Git must fail rather than wait for a
            # username or password when the repository is private or missing.
            repo = git.Repo.clone_from(repo_url, target_dir, env={"GIT_TERMINAL_PROMPT": "0"})
            if repo_url.lower().startswith(("http://", "https://")) and safe_url != repo_url:
                # Git keeps the login in .git/config, and the clone goes into
                # the container, where the repository's own commands run.
                repo.remotes[0].set_url(safe_url.replace("***@", "", 1))
            self.repo_dir = target_dir

            logger.info(f"Repository cloned successfully to {target_dir}")
            return target_dir

        except git.GitCommandError as e:
            # Git's own message may name the URL too, with a token used as user name.
            details = _redact_url(str(e).replace(repo_url, safe_url))
            error_msg = f"Failed to clone repository {safe_url}: {details}"
            logger.error(error_msg)
            raise ValueError(error_msg) from None

    def validate_github_repository(self, repo_url: str) -> Dict[str, Any]:
        """
        Validate that a GitHub repository exists and is accessible.

        Args:
            repo_url: URL of the GitHub repository.

        Returns:
            Dictionary with repository metadata.

        Raises:
            ValueError: If the URL is invalid or repository is not accessible.
        """
        # Extract owner and repo name from URL
        parsed_url = urlparse(repo_url)
        if (parsed_url.hostname or "").lower() not in ("github.com", "www.github.com"):
            raise ValueError(f"Not a GitHub URL: {repo_url}")

        path_parts = parsed_url.path.strip('/').split('/')
        if len(path_parts) < 2:
            raise ValueError(f"Invalid GitHub repository URL format: {repo_url}")

        owner, repo = path_parts[-2], path_parts[-1]
        if repo.endswith('.git'):
            repo = repo[:-4]

        # Call GitHub API to validate repository
        api_url = f"https://api.github.com/repos/{owner}/{repo}"

        try:
            response = requests.get(api_url, timeout=10)
            response.raise_for_status()
            repo_data = response.json()

            return {
                "owner": owner,
                "repo": repo,
                "full_name": repo_data["full_name"],
                "description": repo_data.get("description", ""),
                "default_branch": repo_data.get("default_branch", "main"),
                "stars": repo_data.get("stargazers_count", 0),
                "forks": repo_data.get("forks_count", 0),
                "language": repo_data.get("language", "Unknown"),
                "last_updated": repo_data.get("updated_at", ""),
            }

        except requests.RequestException as e:
            error_msg = f"Failed to validate GitHub repository: {str(e)}"
            logger.error(error_msg)
            raise ValueError(error_msg)

    def find_documentation_file(self, repo_dir: Optional[str] = None) -> str:
        """
        Find the primary documentation file in the repository.

        Args:
            repo_dir: Repository directory. If None, uses the last cloned repository.

        Returns:
            Path to the documentation file.

        Raises:
            ValueError: If no documentation file is found or repo_dir is not specified and no repository has been cloned.
        """
        doc_files = self.find_documentation_files(repo_dir)
        if doc_files:
            return doc_files[0]

        # If we reach here, no documentation file was found
        error_msg = f"No documentation file found in {repo_dir or self.repo_dir}"
        logger.error(error_msg)
        raise ValueError(error_msg)

    def find_documentation_files(self, repo_dir: Optional[str] = None) -> List[str]:
        """
        Find all documentation files in the repository.

        Args:
            repo_dir: Repository directory. If None, uses the last cloned repository.

        Returns:
            Paths to the documentation files that exist, most important first.
            The list is empty when the repository has none.

        Raises:
            ValueError: If repo_dir is not specified and no repository has been cloned.
        """
        if repo_dir is None:
            if self.repo_dir is None:
                raise ValueError("No repository directory specified and no repository has been cloned")
            repo_dir = self.repo_dir

        doc_files: List[str] = []
        seen = set()
        for filename in DOCUMENTATION_FILENAMES:
            file_path = self._find_file_ignoring_case(repo_dir, filename)
            if file_path is None:
                continue
            identity = os.path.realpath(file_path)
            root = os.path.join(os.path.realpath(repo_dir), "")
            if not identity.startswith(root) or ".git" in identity[len(root):].lower().split(os.sep):
                # A link to one of the user's own files, to /proc/self/environ,
                # or to .git, where git may keep a login.
                logger.warning(f"Ignoring {file_path}: it links to .git or out of the repository")
                continue
            if identity in seen:
                continue
            seen.add(identity)
            logger.info(f"Found documentation file: {file_path}")
            doc_files.append(file_path)

        return doc_files

    @staticmethod
    def _find_file_ignoring_case(repo_dir: str, relative_path: str) -> Optional[str]:
        """
        Locate a file below repo_dir, matching each path component ignoring case.

        Args:
            repo_dir: Directory to search in.
            relative_path: Path of the file relative to repo_dir, using "/".

        Returns:
            Path to the file, or None if there is no such file.
        """
        current = repo_dir
        for component in relative_path.split("/"):
            exact = os.path.join(current, component)
            if os.path.lexists(exact):
                current = exact
                continue
            try:
                entries = sorted(os.listdir(current))
            except OSError:
                return None
            matches = [entry for entry in entries if entry.lower() == component.lower()]
            if not matches:
                return None
            current = os.path.join(current, matches[0])

        return current if os.path.isfile(current) else None

    def find_configuration_files(self, repo_dir: Optional[str] = None) -> Dict[str, str]:
        """
        Find configuration files in the repository (requirements.txt, package.json, etc.).

        Args:
            repo_dir: Repository directory. If None, uses the last cloned repository.

        Returns:
            Dictionary mapping file types to their paths.
        """
        if repo_dir is None:
            if self.repo_dir is None:
                raise ValueError("No repository directory specified and no repository has been cloned")
            repo_dir = self.repo_dir

        config_files = {
            "python_requirements": None,
            "python_setup": None,
            "node_package": None,
            "node_package_lock": None,
            "docker_compose": None,
            "dockerfile": None,
        }

        # Check for Python files
        if os.path.isfile(os.path.join(repo_dir, "requirements.txt")):
            config_files["python_requirements"] = os.path.join(repo_dir, "requirements.txt")

        if os.path.isfile(os.path.join(repo_dir, "setup.py")):
            config_files["python_setup"] = os.path.join(repo_dir, "setup.py")

        # Check for Node.js files
        if os.path.isfile(os.path.join(repo_dir, "package.json")):
            config_files["node_package"] = os.path.join(repo_dir, "package.json")

        if os.path.isfile(os.path.join(repo_dir, "package-lock.json")):
            config_files["node_package_lock"] = os.path.join(repo_dir, "package-lock.json")

        # Check for Docker files
        if os.path.isfile(os.path.join(repo_dir, "docker-compose.yml")):
            config_files["docker_compose"] = os.path.join(repo_dir, "docker-compose.yml")
        elif os.path.isfile(os.path.join(repo_dir, "docker-compose.yaml")):
            config_files["docker_compose"] = os.path.join(repo_dir, "docker-compose.yaml")

        if os.path.isfile(os.path.join(repo_dir, "Dockerfile")):
            config_files["dockerfile"] = os.path.join(repo_dir, "Dockerfile")

        # Filter out None values
        return {k: v for k, v in config_files.items() if v is not None}

    def read_documentation(self, doc_file: str) -> str:
        """
        Read the content of a documentation file.

        Args:
            doc_file: Path to the documentation file.

        Returns:
            Content of the documentation file.

        Raises:
            ValueError: If the file cannot be read.
        """
        try:
            # utf-8-sig drops a byte order mark; undecodable bytes are replaced
            # rather than making the whole file unreadable.
            with open(doc_file, 'r', encoding='utf-8-sig', errors='replace') as f:
                content = f.read()
            return content
        except Exception as e:
            error_msg = f"Failed to read documentation file {doc_file}: {str(e)}"
            logger.error(error_msg)
            raise ValueError(error_msg)

    def cleanup(self, path: Optional[str] = None) -> None:
        """
        Clean up directories created by the repository handler.

        Args:
            path: A repository directory returned by clone_repository. If given,
                only that clone is removed. If None, the whole work directory is
                removed, provided this handler created it.
        """
        if self._work_dir is None:
            return

        if path is not None:
            self._remove_clone(path)
            return

        # Only clean up if we created a temporary directory
        if not self._owns_work_dir:
            return

        work_dir = self._work_dir
        if os.path.exists(work_dir):
            logger.info(f"Cleaning up repository handler work directory: {work_dir}")
            try:
                shutil.rmtree(work_dir)
            except Exception as e:
                logger.warning(f"Failed to clean up work directory: {str(e)}")
                return

        self._work_dir = None
        self._owns_work_dir = False
        self.repo_dir = None

    def _remove_clone(self, path: str) -> None:
        """Remove one cloned repository, which must be inside the work directory."""
        work_dir = os.path.realpath(self._work_dir)
        target = os.path.realpath(path)

        try:
            inside = target != work_dir and os.path.commonpath([work_dir, target]) == work_dir
        except ValueError:
            # Different drives on Windows.
            inside = False

        if not inside:
            logger.warning(f"Not removing {path}: it is not inside the work directory")
            return

        if os.path.isdir(target):
            logger.info(f"Removing cloned repository: {target}")
            try:
                shutil.rmtree(target)
            except Exception as e:
                logger.warning(f"Failed to remove cloned repository: {str(e)}")
                return

        if self.repo_dir and os.path.realpath(self.repo_dir) == target:
            self.repo_dir = None

        # Do not leave an empty temporary directory behind.
        if self._owns_work_dir:
            try:
                os.rmdir(work_dir)
            except OSError:
                return
            self._work_dir = None
            self._owns_work_dir = False

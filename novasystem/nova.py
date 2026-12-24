"""
Nova - Main orchestrator module for NovaSystem.

This module provides the core functionality for automating repository installation.
"""

import os
import logging
import time
from typing import Callable, List, Dict, Any, Optional, Set

from .repository import RepositoryHandler, _redact_url
from .parser import DocumentationParser, Command, repository_name_from_url
from .docker import DockerExecutor, CommandResult
from .database import DatabaseManager

logger = logging.getLogger(__name__)

# Image used when none is given. NovaSystem builds it from its own Dockerfile
# the first time it is needed.
DEFAULT_DOCKER_IMAGE = "novasystem/runner:latest"

# Network for installation containers. Installing dependencies needs one;
# "none" isolates the container completely.
DEFAULT_NETWORK_MODE = "bridge"

# Command statuses recorded for commands that did not run.
STATUS_SKIPPED = "skipped"
STATUS_NOT_RUN = "not run"


class Nova:
    """
    Main orchestrator class for NovaSystem.

    Coordinates the repository handling, documentation parsing, command execution,
    and result storage for automating the installation process.
    """

    def __init__(self, db_path: Optional[str] = None,
                docker_image: Optional[str] = None,
                test_mode: bool = False,
                network_mode: str = DEFAULT_NETWORK_MODE):
        """
        Initialize the Nova system.

        Docker is only contacted when a repository is installed, so the
        commands that read and manage previous runs work without it.

        Args:
            db_path: Optional path to the database file.
            docker_image: Optional name for the Docker image to use.
            test_mode: Whether to run in test mode (no actual Docker execution).
            network_mode: Docker network for installation containers
                ("bridge", "host" or "none").
        """
        self.repo_handler = RepositoryHandler()
        self.doc_parser = DocumentationParser()
        self.db_manager = DatabaseManager(db_path)
        self.docker_image = docker_image or DEFAULT_DOCKER_IMAGE
        self.network_mode = network_mode
        self._docker_executor: Optional[DockerExecutor] = None

        self.test_mode = test_mode
        logger.info(f"Nova system initialized (test_mode={test_mode})")

    @property
    def docker_executor(self) -> DockerExecutor:
        """The Docker executor, created (and connected to Docker) on first use."""
        if self._docker_executor is None:
            self._docker_executor = DockerExecutor(
                image_name=self.docker_image,
                network_mode=self.network_mode,
                test_mode=self.test_mode,
            )
        return self._docker_executor

    @docker_executor.setter
    def docker_executor(self, executor: DockerExecutor) -> None:
        self._docker_executor = executor

    def process_repository(self, repo_url: str,
                          mount_local: bool = False,
                          detect_type: bool = True,
                          network_mode: Optional[str] = None,
                          docker_image: Optional[str] = None,
                          timeout: Optional[int] = None,
                          progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
        """
        Process a repository to extract installation commands and execute them.

        The repository (cloned from a URL, or a local directory) is copied
        into a fresh container, and the installation commands of its
        documentation run there one after another, in the repository's root
        directory and in the order the documentation gives them. The first
        command that fails stops the installation.

        Args:
            repo_url: URL of the repository, or path to a local repository.
            mount_local: Bind-mount the repository into the container
                (read-only) instead of copying it.
            detect_type: Whether to detect the repository type automatically.
            network_mode: Docker network for this installation, instead of
                the one Nova was created with.
            docker_image: Docker image for this installation, instead of the
                one Nova was created with.
            timeout: Time limit for each command, in seconds.
            progress: Called with a line of text as the installation
                advances (the container starting, each command starting),
                so that a caller can show what is happening.

        Returns:
            A dictionary with the results of the process.
        """
        start_time = time.time()
        local_path = os.path.abspath(os.path.expanduser(repo_url))
        shown_url = repo_url if os.path.isdir(local_path) else _redact_url(repo_url)
        run_id = None
        clone_path = None
        executor = None
        saved_settings = None

        try:
            # Record the run in database
            run_id = self.db_manager.create_run(shown_url)

            # Clone repository
            logger.info(f"Processing repository: {shown_url}")
            if RepositoryHandler.is_remote_url(repo_url):
                self._report(progress, f"Cloning {shown_url}...")
                clone_path = self.repo_handler.clone_repository(repo_url)
                repo_path = clone_path
            else:
                repo_path = local_path
                if not os.path.isdir(repo_path):
                    raise ValueError(
                        f"{shown_url} is neither a directory nor a repository URL"
                    )

            # Auto-detect repository type if requested
            repo_type = None
            if detect_type:
                repo_type = self._detect_repository_type(repo_path)
                if repo_type:
                    logger.info(f"Detected repository type: {repo_type}")
                    self.db_manager.update_run(run_id, repository_type=repo_type)

            # Find documentation files and the commands in them
            doc_files = self.repo_handler.find_documentation_files(repo_path)
            logger.info(f"Found {len(doc_files)} documentation files")

            candidates: List[Command] = []
            for doc_file in doc_files:
                relative_path = os.path.relpath(doc_file, repo_path)
                logger.info(f"Processing documentation file: {relative_path}")

                doc_content = self.repo_handler.read_documentation(doc_file)
                self.db_manager.store_documentation(
                    run_id,
                    relative_path,
                    doc_content,
                    metadata={"file_size": len(doc_content)}
                )
                found = self.doc_parser.extract_commands(doc_content, file_path=relative_path)
                logger.info(f"Found {len(found)} commands in {relative_path}")
                candidates.extend(found)

            commands = self.doc_parser.select_installation_commands(candidates)
            commands = self.doc_parser.skip_repository_clone(
                commands, self._repository_names(repo_url, repo_path)
            )
            runnable = [cmd for cmd in commands if not cmd.skip_reason]

            # If no commands found
            if not runnable:
                if not doc_files:
                    message = "No documentation files found"
                else:
                    message = "No installation commands found in documentation"
                if commands:
                    message += f" ({len(commands)} found, all skipped)"
                logger.warning(message)
                results = [self._record_not_run(run_id, cmd) for cmd in commands]
                self._finish_run(run_id, status="completed", success=False, summary=message)
                return {
                    "success": False,
                    "message": message,
                    "run_id": run_id,
                    "repository": shown_url,
                    "repository_type": repo_type,
                    "execution_time": time.time() - start_time,
                    "results": results,
                }

            logger.info(f"Prepared {len(runnable)} commands for execution")

            # Start Docker container
            executor = self.docker_executor
            saved_settings = (executor.image_name, executor.network_mode, executor.timeout)
            if docker_image:
                executor.image_name = docker_image
            if network_mode:
                executor.network_mode = network_mode
            if timeout:
                executor.timeout = timeout

            skipped = len(commands) - len(runnable)
            self._report(progress, f"Found {len(runnable)} installation commands to run"
                                   + (f" ({skipped} skipped)" if skipped else ""))
            self._report(progress, f"Starting a container from {executor.image_name} "
                                   "(building or pulling the image first if needed)...")
            container_id = executor.start_container(repo_path, mount=mount_local)
            if not container_id:
                raise RuntimeError(executor.last_error or "Failed to start Docker container")
            logger.info(f"Started Docker container: {container_id}")

            # Execute commands
            results = []
            all_success = True
            position = 0

            for cmd in commands:
                if cmd.skip_reason or not all_success:
                    # Skipped, or after a failure: recorded, not run.
                    results.append(self._record_not_run(run_id, cmd))
                    continue

                position += 1
                lines = cmd.text.splitlines() or [""]
                self._report(progress, f"Running command {position} of {len(runnable)}: {lines[0]}"
                                       + (" ..." if len(lines) > 1 else ""))

                # Log in database before execution
                command_id = self.db_manager.log_command(
                    run_id,
                    cmd.text,
                    command_type=cmd.command_type.value if cmd.command_type else None,
                    priority=cmd.priority,
                    status="running"
                )

                # Execute command
                logger.info(f"Executing command: {cmd.text}")
                result = executor.execute_command(cmd.text)
                status = self._command_status(result)

                # Log result in database
                self.db_manager.update_command(
                    command_id,
                    exit_code=result.exit_code,
                    output=result.output,
                    error=result.error,
                    execution_time=result.execution_time,
                    status=status,
                )

                results.append({
                    "command": cmd.text,
                    "status": status,
                    "exit_code": result.exit_code,
                    "output": result.output,
                    "error": result.error,
                    "execution_time": result.execution_time,
                    "successful": result.successful,
                })

                # If command failed, stop execution
                if not result.successful:
                    all_success = False
                    logger.warning(f"Command failed: {cmd.text}, exit code: {result.exit_code}")

            # Generate summary
            executed = [r for r in results if r["status"] not in (STATUS_SKIPPED, STATUS_NOT_RUN)]
            successful_count = sum(1 for r in executed if r["successful"])
            skipped_count = sum(1 for r in results if r["status"] == STATUS_SKIPPED)
            not_run_count = sum(1 for r in results if r["status"] == STATUS_NOT_RUN)
            summary = (
                f"Executed {len(executed)} commands, "
                f"{successful_count} successful, "
                f"{len(executed) - successful_count} failed. "
            )
            if not_run_count:
                summary += f"{not_run_count} not run. "
            if skipped_count:
                summary += f"{skipped_count} skipped. "

            if all_success:
                summary += "Installation completed successfully."
            else:
                summary += "Installation failed."

            # Update run record
            self._finish_run(run_id, status="completed", success=all_success, summary=summary)

            # Prepare result
            execution_time = time.time() - start_time
            result = {
                "success": all_success,
                "message": summary,
                "run_id": run_id,
                "repository": shown_url,
                "repository_type": repo_type,
                "commands_executed": len(executed),
                "commands_successful": successful_count,
                "commands_skipped": skipped_count,
                "execution_time": execution_time,
                "results": results
            }

            logger.info(f"Repository processing completed in {execution_time:.2f} seconds")
            return result

        except KeyboardInterrupt:
            self._finish_run(run_id, status="error", success=False, summary="Interrupted")
            raise

        except Exception as e:
            logger.error(f"Error processing repository: {str(e)}")
            logger.debug("Details:", exc_info=True)
            self._finish_run(run_id, status="error", success=False, summary=f"Error: {str(e)}")

            return {
                "success": False,
                "message": f"Error processing repository: {str(e)}",
                "run_id": run_id,
                "repository": shown_url,
                "execution_time": time.time() - start_time
            }

        finally:
            if executor is not None:
                if executor.container_id:
                    executor.stop_container()
                executor.image_name, executor.network_mode, executor.timeout = saved_settings
            # Remove the clone, if one was made
            if clone_path:
                self.repo_handler.cleanup(clone_path)

    @staticmethod
    def _report(progress: Optional[Callable[[str], None]], message: str) -> None:
        """Pass a progress message to the caller's callback, if there is one; never raises."""
        logger.info(message)
        if progress is None:
            return
        try:
            progress(message)
        except Exception as e:
            logger.debug(f"Progress callback failed: {str(e)}")

    @staticmethod
    def _command_status(result: CommandResult) -> str:
        """Status recorded for a command that ran."""
        if result.successful:
            return "success"
        if result.status in ("timeout", "error"):
            return result.status
        return "failed"

    def _record_not_run(self, run_id: int, cmd: Command) -> Dict[str, Any]:
        """Record a command that was skipped or not reached; returns its result entry."""
        status = STATUS_SKIPPED if cmd.skip_reason else STATUS_NOT_RUN
        reason = cmd.skip_reason or "an earlier command failed"
        if cmd.skip_reason:
            logger.info(f"Skipping command ({cmd.skip_reason}): {cmd.text}")
        self.db_manager.log_command(
            run_id,
            cmd.text,
            error=reason,
            status=status,
            command_type=cmd.command_type.value if cmd.command_type else None,
            priority=cmd.priority,
        )
        return {
            "command": cmd.text,
            "status": status,
            "reason": reason,
            "exit_code": None,
            "output": "",
            "error": "",
            "execution_time": 0.0,
            "successful": None,
        }

    def _finish_run(self, run_id: Optional[int], status: str, success: bool, summary: str) -> None:
        """Record the outcome of a run; never raises."""
        if not run_id:
            return
        try:
            self.db_manager.update_run(
                run_id,
                status=status,
                success=success,
                summary=summary,
                end_time=True
            )
        except Exception as e:
            logger.error(f"Could not record the outcome of run {run_id}: {str(e)}")

    @staticmethod
    def _repository_names(repo_url: str, repo_path: str) -> Set[str]:
        """Names the documentation may use for the repository being installed."""
        names = set()
        if RepositoryHandler.is_remote_url(repo_url):
            names.add(repository_name_from_url(repo_url))
        else:
            names.add(os.path.basename(os.path.normpath(repo_path)))
            try:
                import git
                for remote in git.Repo(repo_path).remotes:
                    names.add(repository_name_from_url(remote.url))
            except Exception:
                pass    # not a Git repository, or no remotes
        return {name for name in names if name}

    def _detect_repository_type(self, repo_path: str) -> Optional[str]:
        """
        Detect the repository type based on files.

        Args:
            repo_path: Path to the repository.

        Returns:
            Repository type as a string or None if undetected.
        """
        # Check for Python
        if any(os.path.exists(os.path.join(repo_path, f)) for f in
               ["requirements.txt", "setup.py", "pyproject.toml", "Pipfile"]):
            return "python"

        # Check for JavaScript/Node.js
        if os.path.exists(os.path.join(repo_path, "package.json")):
            return "javascript"

        # Check for Ruby
        if os.path.exists(os.path.join(repo_path, "Gemfile")):
            return "ruby"

        # Check for Java/Maven
        if os.path.exists(os.path.join(repo_path, "pom.xml")):
            return "java"

        # Check for Go
        if os.path.exists(os.path.join(repo_path, "go.mod")):
            return "go"

        # Check for Rust
        if os.path.exists(os.path.join(repo_path, "Cargo.toml")):
            return "rust"

        # Check for PHP
        if os.path.exists(os.path.join(repo_path, "composer.json")):
            return "php"

        # Check for .NET (project files have the project's name)
        try:
            entries = os.listdir(repo_path)
        except OSError:
            entries = []
        if any(entry.endswith((".csproj", ".fsproj", ".vbproj", ".sln")) for entry in entries):
            return "dotnet"

        # Check for Docker
        if os.path.exists(os.path.join(repo_path, "Dockerfile")):
            return "docker"

        return None

    def get_run_details(self, run_id: int) -> Dict[str, Any]:
        """
        Get detailed information about a previous run.

        Args:
            run_id: ID of the run.

        Returns:
            Dictionary with run details.
        """
        # Get run data
        run_data = self.db_manager.get_run(run_id)
        if not run_data:
            return {"error": f"Run ID {run_id} not found"}

        # Get commands
        commands = self.db_manager.get_commands(run_id)

        # Get documentation
        docs = self.db_manager.get_documentation(run_id)

        return {
            "run": run_data,
            "commands": commands,
            "documentation": docs
        }

    def list_runs(self, limit: int = 10, offset: int = 0,
                status: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        List previous runs.

        Args:
            limit: Maximum number of runs to return.
            offset: Number of runs to skip.
            status: Filter by status.

        Returns:
            List of run records.
        """
        return self.db_manager.list_runs(limit, offset, status)

    def delete_run(self, run_id: int) -> bool:
        """
        Delete a run and its associated data.

        Args:
            run_id: ID of the run to delete.

        Returns:
            True if deletion was successful, False otherwise.
        """
        return self.db_manager.delete_run(run_id)

    def cleanup_old_runs(self, days: int = 30) -> int:
        """
        Delete runs older than a specified number of days.

        Args:
            days: Delete runs older than this many days.

        Returns:
            Number of deleted runs.
        """
        return self.db_manager.delete_old_runs(days)

    def close(self) -> None:
        """
        Close all resources.
        """
        db_manager = getattr(self, "db_manager", None)
        if db_manager is not None:
            db_manager.close()

    def __del__(self) -> None:
        """
        Ensure resources are closed when the object is destroyed.
        """
        try:
            self.close()
        except Exception:
            pass

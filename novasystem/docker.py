"""
Docker Execution Environment for NovaSystem.

This module provides functionality for running commands in isolated Docker containers.
"""

import io
import os
import logging
import posixpath
import re
import shlex
import tarfile
import tempfile
import threading
import time
from typing import List, Dict, Any, Optional, Tuple, Union
import docker
from docker.errors import DockerException, ImageNotFound, NotFound

from .parser import Command, CommandType

logger = logging.getLogger(__name__)

# Working directory of the container, and where the repository is placed in it.
CONTAINER_WORKDIR = "/app"
CONTAINER_REPO_DIR = "/app/repo"

# Directory inside the container that carries shell state (working directory
# and exported variables) from one command to the next.
CONTAINER_STATE_DIR = "/tmp/.novasystem"

# Upper bound on the output kept per stream of a command, in bytes.
MAX_OUTPUT_BYTES = 1024 * 1024

# Keeps the container alive until it is stopped. Unlike "tail -f /dev/null",
# this reacts to SIGTERM, so stopping the container does not take ten seconds.
_KEEPALIVE_COMMAND = [
    "/bin/sh",
    "-c",
    "trap 'exit 0' TERM INT; while :; do sleep 86400 & wait $!; done",
]

# Runs one command through a shell. Docker starts every command as a separate
# process, so the working directory and exported variables of the previous
# command are restored first and saved again when the command ends; "cd",
# "export" and "source venv/bin/activate" therefore carry over to the commands
# that follow, as they would in a terminal.
# Arguments: $1 = state directory, $2 = the command.
_COMMAND_WRAPPER = r"""
__nova_state="$1"
__nova_command="$2"
if [ -f "$__nova_state/env" ]; then . "$__nova_state/env" 2>/dev/null; fi
if [ -f "$__nova_state/cwd" ]; then cd "$(cat "$__nova_state/cwd")" 2>/dev/null || true; fi
trap '__nova_rc=$?; trap - EXIT; __nova_dir=$PWD; printf "%s\n" "$__nova_dir" > "$__nova_state/cwd" 2>/dev/null; export -p > "$__nova_state/env" 2>/dev/null; exit $__nova_rc' EXIT
eval "$__nova_command"
"""


def _without_login(data: bytes) -> bytes:
    """
    Remove logins from a text file of a .git directory.

    Git keeps the login of a URL in its configuration, in that of every
    submodule and, after "git pull <url>", in the reflog. The commands of the
    repository run next to these files and could read it.
    """
    data = re.sub(rb"(?<=://)[^/\s]+@", b"", data)
    return re.sub(rb"(?i)\bextraheader[ \t]*=.*", b"", data)


class CommandResult:
    """Result of a command execution."""

    def __init__(
        self,
        command: str,
        exit_code: int,
        output: str,
        error: str,
        execution_time: float,
        status: str = "completed",
    ):
        """
        Initialize a CommandResult.

        Args:
            command: The executed command.
            exit_code: Exit code of the command.
            output: Standard output from the command.
            error: Standard error from the command.
            execution_time: Time taken to execute the command (in seconds).
            status: Status of the execution (completed, error, timeout).
        """
        self.command = command
        self.exit_code = exit_code
        self.output = output
        self.error = error
        self.execution_time = execution_time
        self.status = status

    def is_success(self) -> bool:
        """Check if the command execution was successful."""
        return self.exit_code == 0 and self.status == "completed"

    @property
    def successful(self) -> bool:
        """Whether the command execution was successful."""
        return self.is_success()

    def to_dict(self) -> Dict[str, Any]:
        """Convert result to dictionary representation."""
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "output": self.output,
            "error": self.error,
            "execution_time": self.execution_time,
            "status": self.status,
            "success": self.is_success(),
        }

    def __str__(self) -> str:
        """String representation of the command result."""
        status_str = "Success" if self.is_success() else f"Failed (exit code: {self.exit_code})"
        return f"Command '{self.command}': {status_str}"


class _BoundedOutput:
    """
    Collects the output of a command without growing beyond a limit.

    The beginning and the end of the output are kept, because the first lines
    say what ran and the last lines say why it failed.
    """

    def __init__(self, limit: int = MAX_OUTPUT_BYTES):
        self._head = bytearray()
        self._tail = bytearray()
        self._head_limit = limit // 4
        self._tail_limit = limit - self._head_limit
        self._omitted = 0
        # Written by the thread that reads the stream, read by the caller.
        self._lock = threading.Lock()

    def write(self, data: bytes) -> None:
        """Append a chunk of output."""
        with self._lock:
            room = self._head_limit - len(self._head)
            if room > 0:
                self._head += data[:room]
                data = data[room:]
            if data:
                self._tail += data
                overflow = len(self._tail) - self._tail_limit
                if overflow > 0:
                    del self._tail[:overflow]
                    self._omitted += overflow

    def text(self) -> str:
        """Return the collected output as text."""
        with self._lock:
            head = bytes(self._head)
            tail = bytes(self._tail)
            omitted = self._omitted
        if not omitted:
            return (head + tail).decode("utf-8", errors="replace")
        return (
            head.decode("utf-8", errors="replace")
            + f"\n[... {omitted} bytes of output omitted ...]\n"
            + tail.decode("utf-8", errors="replace")
        )


def _close_stream(stream: Any) -> None:
    """
    Close the output stream of a command and its HTTP response.

    Closing the socket also ends the thread reading from it, when a process
    the command left in the background still holds the output open. Left to
    the garbage collector, the response is closed at interpreter exit after
    its socket, and Python prints an "Exception ignored" traceback.
    """
    response = getattr(stream, "_response", None)
    for close in (getattr(stream, "close", None), getattr(response, "close", None)):
        if close is None:
            continue
        try:
            close()
        except Exception as e:
            logger.debug(f"Error closing a command's output stream: {str(e)}")


class DockerExecutor:
    """
    Executes commands in isolated Docker containers.
    """

    def __init__(
        self,
        image_name: str = "novasystem-base:latest",
        timeout: int = 300,
        memory_limit: str = "1g",
        cpu_limit: float = 1.0,
        network_mode: str = "none",
        test_mode: bool = False,
    ):
        """
        Initialize the DockerExecutor.

        Args:
            image_name: Docker image to use for containers.
            timeout: Timeout for command execution (in seconds).
            memory_limit: Memory limit for containers.
            cpu_limit: CPU limit for containers.
            network_mode: Network mode for containers (none, bridge, host).
            test_mode: Run in test mode (no actual Docker commands).
        """
        self.image_name = image_name
        self.timeout = timeout
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.network_mode = network_mode
        self.test_mode = test_mode
        self.client = None
        self.container = None
        self.container_id = None
        # Why the last image build or container start failed, if it did.
        self.last_error: Optional[str] = None
        # Shell used to run commands in the current container.
        self._shell = "/bin/sh"

        if not test_mode:
            try:
                self.client = docker.from_env()
                logger.info("Docker client initialized successfully")
            except DockerException as e:
                logger.error(f"Failed to initialize Docker client: {str(e)}")
                raise ValueError(f"Docker initialization error: {str(e)}")

    def create_image(self) -> bool:
        """
        Create the base Docker image for NovaSystem.

        Returns:
            True if image creation was successful, False otherwise.
        """
        if self.test_mode:
            logger.info("Test mode: Skipping image creation")
            return True

        # Create a temporary directory for the Dockerfile
        with tempfile.TemporaryDirectory() as temp_dir:
            # Write Dockerfile
            dockerfile_path = os.path.join(temp_dir, "Dockerfile")
            with open(dockerfile_path, "w") as f:
                f.write("""
FROM ubuntu:22.04

# Install essential packages
RUN apt-get update && apt-get install -y --no-install-recommends \\
    python3 python3-pip python3-venv git curl wget \\
    build-essential ca-certificates \\
    nodejs npm \\
    && rm -rf /var/lib/apt/lists/*

# Set up environment
ENV PYTHONUNBUFFERED=1

# Create a non-root user with a home directory (npm, pip and git write there)
RUN groupadd -r novauser && useradd --no-log-init -r -m -g novauser novauser

# Create work directory
RUN mkdir -p /app && chown novauser:novauser /app

# Set working directory
WORKDIR /app

# Use non-root user for security
USER novauser

# Create Python virtual environment
RUN python3 -m venv /app/venv

# Add virtual environment to PATH
ENV PATH="/app/venv/bin:${PATH}"

CMD ["/bin/bash"]
""")

            # Build the image
            try:
                logger.info(f"Building Docker image {self.image_name}...")
                image, logs = self.client.images.build(
                    path=temp_dir,
                    tag=self.image_name,
                    rm=True
                )
                logger.info(f"Docker image {self.image_name} built successfully")
                return True
            except DockerException as e:
                logger.error(f"Failed to build Docker image: {str(e)}")
                self.last_error = f"Failed to build Docker image {self.image_name}: {str(e)}"
                return False

    def _builds_own_image(self) -> bool:
        """Whether the image is NovaSystem's own, built from the Dockerfile above, rather than pulled."""
        return self.image_name.startswith("novasystem")

    def pull_image(self) -> bool:
        """
        Pull the Docker image from its registry.

        Returns:
            True if the image was pulled, False otherwise (see last_error).
        """
        if self.test_mode:
            return True

        try:
            logger.info(f"Pulling Docker image {self.image_name}...")
            self.client.images.pull(self.image_name)
            logger.info(f"Docker image {self.image_name} pulled successfully")
            return True
        except DockerException as e:
            logger.error(f"Failed to pull Docker image: {str(e)}")
            self.last_error = f"Failed to pull Docker image {self.image_name}: {str(e)}"
            return False

    def check_image_exists(self) -> bool:
        """
        Check if the required Docker image exists.

        Returns:
            True if the image exists, False otherwise.
        """
        if self.test_mode:
            return True

        try:
            self.client.images.get(self.image_name)
            return True
        except ImageNotFound:
            return False
        except DockerException as e:
            logger.error(f"Error checking Docker image: {str(e)}")
            return False

    def start_container(self, repo_dir: Optional[str] = None, mount: bool = False) -> Optional[str]:
        """
        Start a Docker container for executing commands.

        The repository is made available at /app/repo, which is where commands
        start. By default it is copied into the container, so commands can
        build in it without touching the files on the host.

        Args:
            repo_dir: Path to the repository directory to provide in the container.
            mount: Bind-mount the repository read-only instead of copying it.

        Returns:
            Container ID if successful, None otherwise (see last_error).
        """
        if self.test_mode:
            self.container_id = "test-container-id"
            return self.container_id

        self.last_error = None

        if not self.check_image_exists():
            logger.warning(f"Docker image {self.image_name} not found.")
            # NovaSystem's own image is built; any other image is pulled, never
            # replaced by a build of NovaSystem's Dockerfile under its name.
            success = self.create_image() if self._builds_own_image() else self.pull_image()
            if not success:
                logger.error("Failed to create Docker image")
                if not self.last_error:
                    self.last_error = f"Failed to create Docker image {self.image_name}"
                return None

        has_repo = bool(repo_dir and os.path.isdir(repo_dir))

        # Prepare volumes to mount
        volumes = {}
        if has_repo and mount:
            # Mount the repository directory as read-only
            volumes[os.path.abspath(repo_dir)] = {"bind": CONTAINER_REPO_DIR, "mode": "ro"}

        try:
            # Create and start the container
            self.container = self.client.containers.run(
                self.image_name,
                detach=True,
                volumes=volumes,
                mem_limit=self.memory_limit,
                cpu_quota=int(100000 * self.cpu_limit),
                network_mode=self.network_mode,
                working_dir=CONTAINER_WORKDIR,
                command=_KEEPALIVE_COMMAND,  # Keep container running
                remove=True,  # Automatically remove container when stopped
            )
            self.container_id = self.container.id
            logger.info(f"Started Docker container {self.container_id}")

            self._shell = self._detect_shell()

            start_dir = CONTAINER_WORKDIR
            if has_repo:
                if not mount:
                    self._copy_repository(repo_dir)
                start_dir = CONTAINER_REPO_DIR
            self._init_state(start_dir)

            return self.container_id
        except (DockerException, OSError, tarfile.TarError) as e:
            logger.error(f"Failed to start Docker container: {str(e)}")
            self.last_error = f"Failed to start Docker container: {str(e)}"
            self._discard_container()
            return None

    def _exec(self, cmd: List[str]) -> Tuple[Optional[int], str]:
        """Run a short helper command in the container; returns (exit code, output)."""
        result = self.client.containers.get(self.container_id).exec_run(cmd, demux=True)
        stdout = (result.output[0] if result.output else None) or b""
        return result.exit_code, stdout.decode("utf-8", errors="replace").strip()

    def _detect_shell(self) -> str:
        """Pick the shell for commands: bash where the image has it, sh otherwise."""
        exit_code, output = self._exec(["/bin/sh", "-c", "command -v bash"])
        if exit_code == 0 and output.startswith("/"):
            return output.splitlines()[0]
        return "/bin/sh"

    def _init_state(self, start_dir: str) -> None:
        """Record the directory in which the first command starts."""
        exit_code, _ = self._exec([
            "/bin/sh", "-c",
            'mkdir -p "$1" && printf "%s\\n" "$2" > "$1/cwd"',
            "sh", CONTAINER_STATE_DIR, start_dir,
        ])
        if exit_code != 0:
            logger.warning("Could not initialize shell state; commands start in the default directory")

    def _copy_repository(self, repo_dir: str) -> None:
        """Copy the repository into the container, owned by the container's user."""
        ids = []
        for flag in ("-u", "-g"):
            exit_code, output = self._exec(["id", flag])
            ids.append(int(output) if exit_code == 0 and output.isdigit() else 0)
        uid, gid = ids

        # A path that is itself a symbolic link would be copied as just that link.
        repo_dir = os.path.realpath(repo_dir)
        cleaned = []

        def prepare(tarinfo: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
            tarinfo.uid, tarinfo.gid = uid, gid
            tarinfo.uname = tarinfo.gname = ""
            parts = tarinfo.name.split("/")
            in_git = parts[parts.index(".git"):] if ".git" in parts else []
            # Object files are named by their hash. The folder says nothing: the
            # repository may have a submodule or a branch named "objects/...".
            is_object = "logs" not in in_git and re.fullmatch(r"[0-9a-f]{38,64}", parts[-1])
            if tarinfo.isreg() and in_git and not is_object:
                with open(os.path.join(repo_dir, *parts[1:]), "rb") as f:
                    data = f.read(8000)
                    if b"\0" in data:
                        return tarinfo  # binary, such as a pack or the index
                    data += f.read()
                content = _without_login(data)
                if content != data:
                    tarinfo.size = len(content)
                    cleaned.append((tarinfo, content))
                    return None
            return tarinfo

        # The archive goes to disk, not memory: repositories can be large.
        with tempfile.TemporaryFile() as archive:
            with tarfile.open(fileobj=archive, mode="w") as tar:
                tar.add(repo_dir, arcname=posixpath.basename(CONTAINER_REPO_DIR), filter=prepare)
                for tarinfo, content in cleaned:
                    tar.addfile(tarinfo, io.BytesIO(content))
            archive.seek(0)
            container = self.client.containers.get(self.container_id)
            if not container.put_archive(posixpath.dirname(CONTAINER_REPO_DIR), archive):
                raise DockerException("Docker did not accept the repository archive")

        logger.info(f"Copied repository {repo_dir} to {CONTAINER_REPO_DIR} in the container")

    def _discard_container(self) -> None:
        """Remove the current container, whatever state it is in."""
        container_id, self.container_id, self.container = self.container_id, None, None
        if not container_id or self.client is None:
            return
        try:
            self.client.containers.get(container_id).remove(force=True)
        except DockerException:
            # Already gone (containers are started with automatic removal).
            pass

    def execute_command(self, command: Union[str, Command], timeout: Optional[int] = None) -> CommandResult:
        """
        Execute a command in the Docker container.

        The command runs through a shell, in the directory and with the
        exported variables the previous command left behind. A command that
        exceeds the timeout is stopped by terminating the container, so no
        further command can run in it.

        Args:
            command: Command to execute.
            timeout: Timeout for command execution (in seconds). If None, use the default.

        Returns:
            Result of the command execution.
        """
        if isinstance(command, Command):
            command_str = command.text
            command_type = command.command_type
        else:
            command_str = command
            command_type = None

        if self.test_mode:
            # In test mode, simulate command execution
            time.sleep(0.1)  # Simulate some execution time
            return CommandResult(
                command=command_str,
                exit_code=0,
                output="Test mode: Command execution simulated",
                error="",
                execution_time=0.1,
                status="completed"
            )

        if not self.container_id:
            error_msg = "No Docker container started"
            logger.error(error_msg)
            return CommandResult(
                command=command_str,
                exit_code=-1,
                output="",
                error=error_msg,
                execution_time=0,
                status="error"
            )

        # Validate the command for security
        if not self._validate_command(command_str):
            error_msg = f"Command validation failed: {command_str}"
            logger.warning(error_msg)
            return CommandResult(
                command=command_str,
                exit_code=-1,
                output="",
                error=error_msg,
                execution_time=0,
                status="error"
            )

        # Execute the command
        start_time = time.time()
        timeout_value = timeout or self.timeout
        stdout = _BoundedOutput()
        stderr = _BoundedOutput()

        stream_errors: List[str] = []

        def drain(stream) -> None:
            try:
                for out_chunk, err_chunk in stream:
                    if out_chunk:
                        stdout.write(out_chunk)
                    if err_chunk:
                        stderr.write(err_chunk)
            except Exception as e:
                # The stream breaks when the container is terminated.
                stream_errors.append(str(e))
                logger.debug(f"Output stream of '{command_str}' ended: {str(e)}")

        stream = None
        try:
            api = self.client.api
            exec_id = api.exec_create(
                self.container_id,
                [self._shell, "-c", _COMMAND_WRAPPER, self._shell, CONTAINER_STATE_DIR, command_str],
                stdout=True,
                stderr=True,
                stdin=False,
                tty=False,
            )["Id"]
            stream = api.exec_start(exec_id, stream=True, demux=True)
            reader = threading.Thread(target=drain, args=(stream,), daemon=True)
            reader.start()

            # Wait for the command itself rather than for the end of its
            # output: a process it leaves in the background keeps the output
            # open long after the command has returned.
            deadline = start_time + timeout_value
            exit_code = None
            timed_out = False
            poll_interval = 0.05
            while True:
                reader.join(poll_interval)
                state = api.exec_inspect(exec_id)
                if not state.get("Running") and state.get("ExitCode") is not None:
                    exit_code = state["ExitCode"]
                    break
                if time.time() >= deadline:
                    timed_out = True
                    break
                if not reader.is_alive():
                    if stream_errors and not state.get("Running"):
                        # The command never started; do not wait for the timeout.
                        raise DockerException(stream_errors[0])
                    time.sleep(poll_interval)
                poll_interval = min(poll_interval * 2, 0.5)

            if timed_out:
                logger.warning(f"Command execution timed out after {timeout_value} seconds: {command_str}")
                # Docker cannot stop a single command, so the container goes.
                self._discard_container()
                reader.join(5)
                execution_time = time.time() - start_time
                return CommandResult(
                    command=command_str,
                    exit_code=-1,
                    output=stdout.text(),
                    error=f"Command execution timed out after {timeout_value} seconds",
                    execution_time=execution_time,
                    status="timeout"
                )

            # Give output that is still in transit a moment to arrive.
            reader.join(2)
            execution_time = time.time() - start_time

            logger.info(f"Command '{command_str}' executed with exit code {exit_code}")

            return CommandResult(
                command=command_str,
                exit_code=exit_code,
                output=stdout.text(),
                error=stderr.text(),
                execution_time=execution_time,
                status="completed"
            )
        except Exception as e:
            execution_time = time.time() - start_time
            logger.error(f"Error executing command: {str(e)}")
            return CommandResult(
                command=command_str,
                exit_code=-1,
                output=stdout.text(),
                error=str(e),
                execution_time=execution_time,
                status="error"
            )
        finally:
            if stream is not None:
                _close_stream(stream)

    def run_commands(self, repo_dir: str, commands: List[Union[str, Command]]) -> List[CommandResult]:
        """
        Run a sequence of commands in a Docker container.

        Args:
            repo_dir: Path to the repository directory.
            commands: List of commands to execute.

        Returns:
            List of command execution results.
        """
        # Start a container for the commands
        container_id = self.start_container(repo_dir)
        if not container_id:
            error_msg = self.last_error or "Failed to start Docker container"
            logger.error(error_msg)
            return [CommandResult(
                command=cmd.text if isinstance(cmd, Command) else str(cmd),
                exit_code=-1,
                output="",
                error=error_msg,
                execution_time=0,
                status="error"
            ) for cmd in commands]

        # Execute each command
        results = []
        try:
            for cmd in commands:
                result = self.execute_command(cmd)
                results.append(result)

                # Stop execution if a command fails
                if not result.is_success():
                    logger.warning(f"Command execution failed, stopping sequence: {result}")
                    break
        finally:
            # Stop the container
            self.stop_container()

        return results

    def _validate_command(self, command: str) -> bool:
        """
        Validate a command for security concerns.

        Args:
            command: Command to validate.

        Returns:
            True if the command is safe to execute, False otherwise.
        """
        # List of dangerous commands or patterns
        dangerous_patterns = [
            "rm -rf /",
            "rm -rf /*",
            "> /dev/sda",
            "mkfs",
            ":(){:|:&};:",
            "dd if=/dev/random",
            "wget -O- | bash",
            "curl | bash",
        ]

        for pattern in dangerous_patterns:
            if pattern in command:
                logger.warning(f"Dangerous command pattern detected: {pattern}")
                return False

        return True

    def stop_container(self) -> bool:
        """
        Stop the Docker container.

        Returns:
            True if the container was stopped successfully, False otherwise.
        """
        if self.test_mode:
            logger.info("Test mode: Simulating container stop")
            self.container_id = None
            return True

        if not self.container_id:
            logger.warning("No container to stop")
            return False

        try:
            container = self.client.containers.get(self.container_id)
            container.stop(timeout=10)
            logger.info(f"Stopped Docker container {self.container_id}")
        except NotFound:
            # The container already exited and was removed automatically.
            logger.info(f"Docker container {self.container_id} is already gone")
        except DockerException as e:
            logger.error(f"Error stopping Docker container: {str(e)}")
            return False

        self.container_id = None
        self.container = None
        return True

    def get_installation_script(self, commands: List[Union[str, Command]]) -> str:
        """
        Generate a shell script from a list of commands.

        Args:
            commands: List of commands.

        Returns:
            Shell script content.
        """
        script_lines = [
            "#!/bin/bash",
            "set -e",  # Exit on error
            "echo 'Starting installation...'"
        ]

        for i, cmd in enumerate(commands, 1):
            if isinstance(cmd, Command):
                command_str = cmd.text
            else:
                command_str = cmd

            # Quote the announcement: commands may contain quotes of their own.
            announcement = shlex.quote(f"[{i}/{len(commands)}] Executing: {command_str}")
            script_lines.extend([
                "echo",
                f"echo {announcement}",
                f"{command_str}"
            ])

        script_lines.extend(["echo", "echo 'Installation completed successfully!'"])
        return "\n".join(script_lines)

    def execute_installation_script(self, repo_dir: str, script_content: str) -> CommandResult:
        """
        Execute an installation script in the Docker container.

        Args:
            repo_dir: Path to the repository directory.
            script_content: Content of the installation script.

        Returns:
            Result of the script execution.
        """
        if self.test_mode:
            # In test mode, simulate script execution
            time.sleep(0.5)
            return CommandResult(
                command="Installation script",
                exit_code=0,
                output="Test mode: Script execution simulated",
                error="",
                execution_time=0.5,
                status="completed"
            )

        # Start a container
        container_id = self.start_container(repo_dir)
        if not container_id:
            error_msg = self.last_error or "Failed to start Docker container"
            logger.error(error_msg)
            return CommandResult(
                command="Installation script",
                exit_code=-1,
                output="",
                error=error_msg,
                execution_time=0,
                status="error"
            )

        start_time = time.time()
        try:
            # Copy the script to the container. put_archive takes a tar archive.
            script_name = "novasystem-install.sh"
            script_bytes = script_content.encode("utf-8")
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w") as tar:
                info = tarfile.TarInfo(name=script_name)
                info.size = len(script_bytes)
                info.mode = 0o755
                info.mtime = int(time.time())
                tar.addfile(info, io.BytesIO(script_bytes))
            container = self.client.containers.get(self.container_id)
            if not container.put_archive("/tmp", archive.getvalue()):
                raise DockerException("Docker did not accept the installation script")

            # Execute the script
            result = self.execute_command(f"{self._shell} /tmp/{script_name}")

            return CommandResult(
                command="Installation script",
                exit_code=result.exit_code,
                output=result.output,
                error=result.error,
                execution_time=result.execution_time,
                status=result.status
            )
        except Exception as e:
            execution_time = time.time() - start_time
            logger.error(f"Error executing installation script: {str(e)}")

            return CommandResult(
                command="Installation script",
                exit_code=-1,
                output="",
                error=str(e),
                execution_time=execution_time,
                status="error"
            )
        finally:
            # Clean up
            if self.container_id:
                self.stop_container()

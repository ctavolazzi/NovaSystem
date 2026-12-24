"""
Documentation Parser module for NovaSystem.

This module provides functionality for extracting installation commands from documentation.

Commands come from shell code blocks (Markdown fences and reStructuredText code
blocks) and, when a document has none, from inline code. They are kept in the
order the documentation gives them, because installation steps depend on that
order. Code under installation headings ("Installation", "Getting started",
"Building from source", ...) is preferred over code elsewhere in the document,
such as usage examples.
"""

import re
import logging
import os
import json
import shlex
from typing import List, Dict, Any, Optional, Tuple, NamedTuple, Iterable
from enum import Enum

logger = logging.getLogger(__name__)


class CommandSource(Enum):
    """Source of an extracted command."""
    CODE_BLOCK = "code_block"
    INLINE_CODE = "inline_code"
    LLM_EXTRACTED = "llm_extracted"
    CONFIG_FILE = "config_file"


class CommandType(Enum):
    """Type of command."""
    SHELL = "shell"
    PYTHON = "python"
    JAVASCRIPT = "javascript"
    DOCKER = "docker"
    UNKNOWN = "unknown"


# How strongly the place where a command was found suggests that it is an
# installation step. select_installation_commands() takes the highest level
# that the documentation has.
RELEVANCE_OTHER_INLINE = 0      # inline code elsewhere in the document
RELEVANCE_OTHER_BLOCK = 1       # code block elsewhere in the document
RELEVANCE_INSTALL_INLINE = 2    # inline code under an installation heading
RELEVANCE_INSTALL_BLOCK = 3     # code block under an installation heading


class Command:
    """Represents a command extracted from documentation."""

    def __init__(
        self,
        text: str,
        source: CommandSource,
        command_type: CommandType = CommandType.UNKNOWN,
        context: str = "",
        line_number: Optional[int] = None,
        file_path: Optional[str] = None,
        priority: int = 50,
        section: Optional[str] = None,
        relevance: int = RELEVANCE_OTHER_BLOCK,
        skip_reason: Optional[str] = None,
    ):
        """
        Initialize a Command.

        Args:
            text: The command text. A command can span several lines (line
                continuations, here-documents, if/for blocks).
            source: Source of the command (code block, inline code, etc.).
            command_type: Type of command (shell, python, etc.).
            context: Context around the command from documentation.
            line_number: Line number in the source file.
            file_path: Path to the source file.
            priority: Priority of the command (0-100, higher = more important).
            section: Heading of the documentation section the command is in.
            relevance: How likely the command's location makes it an
                installation step (one of the RELEVANCE_* constants).
            skip_reason: Why the command should not be run, if it should not
                (for example, it is meant for Windows).
        """
        self.text = text
        self.source = source
        self.command_type = command_type
        self.context = context
        self.line_number = line_number
        self.file_path = file_path
        self.priority = priority
        self.section = section
        self.relevance = relevance
        self.skip_reason = skip_reason

    def to_dict(self) -> Dict[str, Any]:
        """Convert command to dictionary representation."""
        return {
            "text": self.text,
            "source": self.source.value,
            "command_type": self.command_type.value,
            "context": self.context,
            "line_number": self.line_number,
            "file_path": self.file_path,
            "priority": self.priority,
            "section": self.section,
            "relevance": self.relevance,
            "skip_reason": self.skip_reason,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Command':
        """Create Command instance from dictionary."""
        return cls(
            text=data["text"],
            source=CommandSource(data["source"]),
            command_type=CommandType(data["command_type"]),
            context=data.get("context", ""),
            line_number=data.get("line_number"),
            file_path=data.get("file_path"),
            priority=data.get("priority", 50),
            section=data.get("section"),
            relevance=data.get("relevance", RELEVANCE_OTHER_BLOCK),
            skip_reason=data.get("skip_reason"),
        )

    def copy_with_text(self, text: str) -> 'Command':
        """Return a copy of this command with different text."""
        data = self.to_dict()
        data["text"] = text
        copy = Command.from_dict(data)
        copy.command_type = _detect_type(text)
        return copy

    def __str__(self) -> str:
        """String representation of the command."""
        return f"Command({self.text}, {self.source.value}, priority={self.priority})"


# ---------------------------------------------------------------------------
# Languages and programs
# ---------------------------------------------------------------------------

# Info strings of code blocks whose lines are shell commands.
SHELL_LANGUAGES = frozenset({
    "bash", "sh", "shell", "zsh", "ksh", "dash", "shell-script", "shellscript",
})

# Info strings of terminal sessions: lines that start with a prompt ("$ ") are
# commands and the other lines are their output.
SESSION_LANGUAGES = frozenset({
    "console", "terminal", "shell-session", "shellsession", "sh-session",
    "bash-session", "session",
})

# Info strings that name no language. Such blocks hold commands as often as
# they hold output, directory trees or configuration, so their lines are taken
# as commands only when every one of them starts with a well-known program.
UNTAGGED_LANGUAGES = frozenset({
    "", "text", "txt", "plain", "plaintext", "none", "nohighlight", "no-highlight",
})

# Programs that commands in untagged blocks and inline code start with.
KNOWN_PROGRAMS = frozenset({
    # Python
    "pip", "pip3", "python", "python3", "pipx", "poetry", "pdm", "uv", "hatch",
    "conda", "mamba", "micromamba", "virtualenv", "pipenv", "tox", "nox",
    "pytest", "pre-commit", "maturin",
    # JavaScript
    "npm", "npx", "yarn", "pnpm", "node", "bun", "deno", "corepack",
    # Compiled languages and build tools
    "make", "cmake", "ninja", "meson", "cargo", "rustup", "go", "gcc", "g++",
    "clang", "javac", "java", "mvn", "gradle", "ant", "dotnet", "swift",
    "stack", "cabal", "mix", "rebar3", "opam", "dune", "zig", "nix",
    # Ruby, PHP and others
    "gem", "bundle", "bundler", "rake", "rails", "composer", "php", "perl",
    "cpanm", "Rscript", "julia", "luarocks",
    # System package managers
    "sudo", "apt", "apt-get", "yum", "dnf", "apk", "pacman", "zypper", "snap",
    "brew", "port",
    # Shell basics
    "cd", "mkdir", "git", "curl", "wget", "export", "source", "cp", "mv",
    "ln", "chmod", "tar", "unzip", "sh", "bash", "docker", "docker-compose",
})

_PYTHON_PROGRAMS = frozenset({
    "python", "python3", "pip", "pip3", "pytest", "pipx", "poetry", "pdm", "uv",
    "hatch", "conda", "mamba", "pipenv", "tox", "nox", "virtualenv",
})
_JAVASCRIPT_PROGRAMS = frozenset({"npm", "npx", "yarn", "pnpm", "node", "bun", "deno"})
_DOCKER_PROGRAMS = frozenset({"docker", "docker-compose", "podman"})

# Programs that need a container runtime or a virtual machine, neither of
# which exists inside the sandbox.
_CONTAINER_PROGRAMS = frozenset({
    "docker", "docker-compose", "podman", "nerdctl", "vagrant", "minikube", "kind",
})

_WINDOWS_PROGRAMS = frozenset({
    "py", "choco", "winget", "scoop", "setx", "powershell", "pwsh", "cmd", "xcopy", "del",
})
_MACOS_PROGRAMS = frozenset({"brew", "port"})
_DESKTOP_PROGRAMS = frozenset({"open", "xdg-open", "code"})

# Programs that serve or watch until they are stopped, and the script names
# and subcommands that mean the same for package managers and other tools.
_SERVER_PROGRAMS = frozenset({
    "uvicorn", "gunicorn", "hypercorn", "daphne", "waitress-serve", "nodemon",
    "http-server", "live-server", "browser-sync", "json-server",
    "webpack-dev-server", "redis-server", "mongod",
})
_PACKAGE_SCRIPT_RUNNERS = frozenset({"npm", "yarn", "pnpm", "bun"})
_SERVER_SUBCOMMANDS = frozenset({
    "serve", "server", "runserver", "start", "dev", "develop", "watch", "preview",
})
# Tools whose "dev", "start" or "watch" targets are often ordinary build steps.
_BUILD_TOOLS = frozenset({
    "git", "pip", "pip3", "make", "cmake", "cargo", "go", "mvn", "gradle", "poetry",
    "pdm", "uv", "hatch", "conda", "apt", "apt-get", "just", "task", "invoke", "nox", "tox",
})
_LONG_RUNNING = "starts a server or watcher that does not exit"

_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VERSIONED_PYTHON = re.compile(r"^(?:python|pip)\d+(?:\.\d+)?$")
_CHANGES_DIRECTORY = re.compile(r"(?:^|[;&|(]|\n)\s*(?:cd|pushd|popd)(?:\s|$|;)")

# A prompt at the start of a line of a terminal session: "$ ", "(venv) $ ",
# "user@host:~/dir$ ", and "% " or "\u276f " at the very start of the line. ("> " is
# not one: npm prints "> package@1.0.0 build" before running a script.)
_PROMPT = re.compile(
    r"^(?:[ \t]*(?:\([^()\n]*\)[ \t]*)?(?:[\w.-]+@[\w.-]+(?::[^\s$#%>]*)?[ \t]*)?\$"
    r"|(?:\([^()\n]*\)[ \t]*)?[%\u276f\u279c])"
    r"[ \t]+(?P<command>\S.*)$"
)
# The prompt bash shows on the continuation lines of a command.
_CONTINUATION_PROMPT = re.compile(r"^[ \t]*> ?")

# Statements longer than this many lines are not looked for.
_MAX_STATEMENT_LINES = 200


def _command_segments(text: str) -> List[List[str]]:
    """
    Split the first line of a command into its simple commands.

    "cd app && npm start" gives [["cd", "app"], ["npm", "start"]]. Variable
    assignments and wrappers such as sudo and env are left out, so the first
    word of each list is the program that runs.
    """
    first_line = text.strip().split("\n", 1)[0].rstrip("\\").strip()
    if not first_line:
        return []
    try:
        lexer = shlex.shlex(first_line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = first_line.split()

    segments: List[List[str]] = []
    current: List[str] = []
    for token in tokens:
        if token and all(c in "();<>|&" for c in token):
            if current:
                segments.append(current)
            current = []
            # Words after a redirection are file names, not commands.
            if any(c in "<>" for c in token):
                current = ["<redirect>"]
        else:
            current.append(token)
    if current:
        segments.append(current)
    return [words for words in (_strip_wrappers(s) for s in segments if s[0] != "<redirect>") if words]


def _strip_wrappers(words: List[str]) -> List[str]:
    """Drop leading variable assignments and wrappers (sudo, env, time, ...)."""
    i = 0
    while i < len(words):
        word = words[i]
        if _ENV_ASSIGNMENT.match(word):
            i += 1
        elif word == "sudo":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                # These sudo options take a value.
                i += 2 if words[i] in ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U") else 1
        elif word == "env":
            i += 1
            while i < len(words) and (words[i].startswith("-") or _ENV_ASSIGNMENT.match(words[i])):
                i += 1
        elif word in ("time", "nohup", "command", "builtin", "exec"):
            i += 1
        else:
            break
    return words[i:]


def _command_words(text: str) -> List[str]:
    """The words of the first simple command, without assignments and wrappers."""
    segments = _command_segments(text)
    return segments[0] if segments else []


def _is_known_program(program: str) -> bool:
    """Whether a command that starts with this word is probably a real command."""
    if program in KNOWN_PROGRAMS or _VERSIONED_PYTHON.match(program):
        return True
    # Scripts in the repository: ./configure, ../build.sh, scripts/setup.sh
    return program.startswith(("./", "../")) or (program.endswith(".sh") and "/" in program)


def _detect_type(text: str) -> CommandType:
    """Classify a command by the program it runs."""
    words = _command_words(text)
    program = os.path.basename(words[0]) if words else ""
    if program in _PYTHON_PROGRAMS or _VERSIONED_PYTHON.match(program):
        return CommandType.PYTHON
    if program in _JAVASCRIPT_PROGRAMS:
        return CommandType.JAVASCRIPT
    if program in _DOCKER_PROGRAMS:
        return CommandType.DOCKER
    return CommandType.SHELL


def _long_running_reason(words: List[str]) -> Optional[str]:
    """Why a simple command will not exit on its own, if it will not."""
    if not words:
        return None
    program = os.path.basename(words[0])
    args = words[1:]
    positional = [a for a in args if not a.startswith("-")]

    if program in ("npx", "pnpx", "bunx"):
        return _long_running_reason(positional)
    if program in _PACKAGE_SCRIPT_RUNNERS:
        script = positional[0] if positional else ""
        if script in ("run", "run-script") and len(positional) > 1:
            script = positional[1]
        if script.split(":")[0] in _SERVER_SUBCOMMANDS or "--watch" in args:
            return _LONG_RUNNING
        return None
    if program in _SERVER_PROGRAMS:
        return _LONG_RUNNING
    if program in ("python", "python3") or _VERSIONED_PYTHON.match(program):
        if "runserver" in args or args[:2] == ["-m", "http.server"]:
            return _LONG_RUNNING
        if args[:2] in (["-m", "uvicorn"], ["-m", "gunicorn"], ["-m", "flask"]):
            return _long_running_reason(args[1:])
        return None
    if program in ("flask", "streamlit") and positional[:1] == ["run"]:
        return _LONG_RUNNING
    if program == "jupyter" and positional[:1] and positional[0] in ("notebook", "lab", "server"):
        return _LONG_RUNNING
    if program == "php" and (positional[:2] == ["artisan", "serve"] or "-S" in args):
        return _LONG_RUNNING
    if program == "bundle" and positional[:1] == ["exec"]:
        return _long_running_reason(args[1:])
    if program == "vite" and (not positional or positional[0] in ("dev", "serve", "preview")):
        return _LONG_RUNNING
    if program == "rails" and positional[:1] and positional[0] in ("s", "server"):
        return _LONG_RUNNING
    if program == "cargo" and positional[:1] == ["watch"]:
        return _LONG_RUNNING
    if program == "tail" and "-f" in args:
        return _LONG_RUNNING
    if "--watch" in args or "--serve" in args:
        return _LONG_RUNNING
    if positional and positional[0] in _SERVER_SUBCOMMANDS and program not in _BUILD_TOOLS:
        return _LONG_RUNNING
    return None


def _skip_reason(text: str) -> Optional[str]:
    """Why a command cannot run in the sandbox, if it cannot."""
    if "\\Scripts\\" in text or "$env:" in text:
        return "meant for Windows"
    for words in _command_segments(text):
        program = words[0]
        name = os.path.basename(program).lower()
        if (
            name in _WINDOWS_PROGRAMS
            or program.startswith(".\\")
            or re.match(r"^[A-Za-z]:\\", program)
            or re.search(r"\.(?:exe|bat|cmd|ps1)$", name)
        ):
            return "meant for Windows"
        if name in _MACOS_PROGRAMS:
            return "meant for macOS"
        if name in _CONTAINER_PROGRAMS:
            return "needs Docker or a virtual machine, which the sandbox does not provide"
        if name in _DESKTOP_PROGRAMS:
            return "opens a browser or desktop application"
        reason = _long_running_reason(words)
        if reason:
            return reason
    return None


# ---------------------------------------------------------------------------
# Shell statements
# ---------------------------------------------------------------------------

class _Token(NamedTuple):
    """A word or operator of shell text."""
    kind: str    # "word", "op" or "newline"
    value: str
    start: int
    end: int
    depth: int   # nesting in compound commands, subshells and substitutions


class _ShellScan(NamedTuple):
    """Result of scanning shell text."""
    tokens: List[_Token]
    end: int        # end of the (first) statement
    complete: bool  # whether the text up to end is a complete statement


_RESERVED_OPENERS = {
    "if": "fi", "case": "esac", "for": "done", "select": "done",
    "while": "done", "until": "done", "{": "}",
}
_RESERVED_CLOSERS = frozenset({"fi", "esac", "done", "}"})
# Reserved words after which another command starts.
_LEADING_RESERVED = frozenset({"then", "do", "else", "elif", "!", "time"})
# Longest first, so that "&&" is not read as two "&".
_OPERATORS = ("&&", "||", ";;&", ";;", ";&", "|&", "$(", "&", ";", "|", "(", ")")
_CONTINUATION_OPERATORS = frozenset({"&&", "||", "|", "|&"})
_WORD_BREAKS = frozenset(" \t\n;&|()")


def _find_closing_quote(text: str, i: int, quote: str) -> int:
    """Index of the quote that closes a string starting at i, honouring backslashes; -1 if none."""
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == quote:
            return i
        i += 1
    return -1


def _read_heredoc_operator(text: str, i: int) -> Tuple[int, Optional[str], bool, bool]:
    """
    Read "<<WORD" or "<<-WORD" at i.

    Returns (end, delimiter, strip_tabs, closed); delimiter is None when the
    operator has none and closed is False when the delimiter has an unclosed quote.
    """
    n = len(text)
    i += 2
    strip_tabs = i < n and text[i] == "-"
    if strip_tabs:
        i += 1
    while i < n and text[i] in " \t":
        i += 1
    delimiter = []
    while i < n and text[i] not in _WORD_BREAKS and text[i] not in "<>":
        c = text[i]
        if c in "'\"":
            close = text.find(c, i + 1)
            if close < 0:
                return n, None, strip_tabs, False
            delimiter.append(text[i + 1:close])
            i = close + 1
        elif c == "\\" and i + 1 < n:
            delimiter.append(text[i + 1])
            i += 2
        else:
            delimiter.append(c)
            i += 1
    return i, "".join(delimiter) or None, strip_tabs, True


def _read_word(text: str, i: int) -> Tuple[int, bool, List[Tuple[str, bool]]]:
    """
    Read one shell word starting at i.

    Returns (end, closed, heredocs): closed is False when a quote or escape is
    left open, and heredocs lists the here-documents the word opens.
    """
    n = len(text)
    heredocs: List[Tuple[str, bool]] = []
    start = i
    while i < n:
        c = text[i]
        if c == "&" and text.startswith("&>", i):
            i += 2          # "&>file" redirects both output streams
            continue
        if c in _WORD_BREAKS:
            # "&" and "|" right after "<" or ">" belong to a redirection: 2>&1, >|
            if c in "&|" and i > start and text[i - 1] in "<>":
                i += 1
                continue
            break
        if c == "\\":
            if i + 1 >= n:
                return n, False, heredocs
            i += 2
            continue
        if c == "'":
            close = text.find("'", i + 1)
            if close < 0:
                return n, False, heredocs
            i = close + 1
            continue
        if c in "\"`":
            close = _find_closing_quote(text, i + 1, c)
            if close < 0:
                return n, False, heredocs
            i = close + 1
            continue
        if c == "$" and i + 1 < n:
            following = text[i + 1]
            if following == "(":
                break       # a command substitution: the scanner treats "$(" as an operator
            if following == "'":
                close = _find_closing_quote(text, i + 2, "'")
                if close < 0:
                    return n, False, heredocs
                i = close + 1
                continue
            if following == "{":
                close = text.find("}", i + 2)
                if close < 0:
                    return n, False, heredocs
                i = close + 1
                continue
        if c == "<" and text.startswith("<<", i) and not text.startswith("<<<", i):
            i, delimiter, strip_tabs, closed = _read_heredoc_operator(text, i)
            if not closed:
                return n, False, heredocs
            if delimiter is not None:
                heredocs.append((delimiter, strip_tabs))
            continue
        i += 1
    return i, True, heredocs


def _skip_heredoc_bodies(text: str, i: int, heredocs: List[Tuple[str, bool]]) -> int:
    """Skip the bodies of here-documents that start at i; returns their end, or -1 if one is unterminated."""
    n = len(text)
    for delimiter, strip_tabs in heredocs:
        while True:
            if i >= n:
                return -1
            newline = text.find("\n", i)
            end = n if newline < 0 else newline
            line = text[i:end]
            i = n if newline < 0 else newline + 1
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
    return i


def _match_operator(text: str, i: int) -> Optional[str]:
    """The shell operator at i, if any."""
    for op in _OPERATORS:
        if text.startswith(op, i):
            if op == "&" and text.startswith("&>", i):
                return None     # a redirection, read as part of a word
            return op
    return None


def _scan_shell(text: str, first_statement: bool = False) -> _ShellScan:
    """
    Tokenize shell text far enough to tell where its statements end.

    This is not a shell parser. It knows quoting, escapes, comments,
    here-documents, operators and the nesting of compound commands (if/fi,
    for/done, case/esac, braces, parentheses, command substitutions), which is
    what deciding whether a statement goes on after the end of a line takes.

    With first_statement, scanning stops at the end of the first complete
    statement, and the result's end says where that is.
    """
    tokens: List[_Token] = []
    stack: List[str] = []
    heredocs: List[Tuple[str, bool]] = []
    command_position = True
    after_function_keyword = False
    seen_word = False
    n = len(text)
    i = 0

    def statement_ends_here() -> bool:
        if stack or not seen_word:
            return False
        for token in reversed(tokens):
            if token.kind != "newline":
                return not (token.kind == "op" and token.value in _CONTINUATION_OPERATORS)
        return True

    while i < n:
        c = text[i]
        if c in " \t":
            i += 1
            continue
        if text.startswith("\\\n", i):
            i += 2          # line continuation
            continue
        if c == "\n":
            tokens.append(_Token("newline", "\n", i, i + 1, len(stack)))
            command_position = True
            i += 1
            if heredocs:
                i = _skip_heredoc_bodies(text, i, heredocs)
                heredocs = []
                if i < 0:
                    return _ShellScan(tokens, n, False)
            if first_statement and statement_ends_here():
                return _ShellScan(tokens, i, True)
            continue
        if c == "#":
            newline = text.find("\n", i)
            i = n if newline < 0 else newline
            continue

        op = _match_operator(text, i)
        if op:
            depth = len(stack)
            if op in ("(", "$("):
                stack.append(")")
                command_position = True
            elif op == ")":
                if stack and stack[-1] == ")":
                    stack.pop()
                    # "name()" is followed by the function's body.
                    previous = tokens[-1] if tokens else None
                    command_position = bool(previous and previous.kind == "op" and previous.value == "(")
                else:
                    command_position = True     # the end of a case pattern
            else:
                command_position = True
            tokens.append(_Token("op", op, i, i + len(op), depth))
            i += len(op)
            continue

        start = i
        i, closed, opened = _read_word(text, i)
        heredocs.extend(opened)
        if not closed:
            return _ShellScan(tokens, n, False)
        word = text[start:i]
        tokens.append(_Token("word", word, start, i, len(stack)))
        seen_word = True
        if after_function_keyword:
            after_function_keyword = False
            command_position = True             # "function name" is followed by its body
        elif command_position and word in _RESERVED_OPENERS:
            stack.append(_RESERVED_OPENERS[word])
            command_position = word not in ("for", "select", "case")
        elif command_position and word in _RESERVED_CLOSERS:
            if stack and stack[-1] == word:
                stack.pop()
            command_position = False
        elif command_position and word == "function":
            after_function_keyword = True
            command_position = False
        else:
            command_position = command_position and word in _LEADING_RESERVED

    if heredocs:
        return _ShellScan(tokens, n, False)
    return _ShellScan(tokens, n, statement_ends_here())


def _split_statements(lines: List[str], session: bool) -> List[Tuple[int, str]]:
    """
    Split the lines of a shell code block into statements.

    A statement continues on the following lines when the shell would read
    on: after a trailing backslash, "&&", "||" or "|", inside quotes, a
    here-document or an if/for/while/case block. In a terminal session only
    lines with a prompt start statements; the other lines are output.

    Returns (index of the statement's first line, statement text) pairs.
    """
    statements: List[Tuple[int, str]] = []
    following_lines = (
        [_CONTINUATION_PROMPT.sub("", line, count=1) for line in lines] if session else lines
    )
    i = 0
    while i < len(lines):
        line = lines[i]
        prompt = _PROMPT.match(line)
        if session and not prompt:
            i += 1          # output of the previous command
            continue
        first = prompt.group("command") if prompt else line
        if not first.strip() or first.lstrip().startswith("#"):
            i += 1
            continue

        candidate = "\n".join([first] + following_lines[i + 1:i + _MAX_STATEMENT_LINES])
        scan = _scan_shell(candidate, first_statement=True)
        if scan.complete:
            statement = candidate[:scan.end].rstrip("\n")
            line_count = statement.count("\n") + 1
        else:
            # An unbalanced quote or the like: take the line on its own rather
            # than let it swallow the rest of the block.
            logger.debug(f"Statement on line {i + 1} of a code block is incomplete; using the line alone")
            statement, line_count = first, 1
        # A continuation backslash on the last line continues into nothing.
        statement = re.sub(r"(?<!\\)\\\s*$", "", statement).strip()
        if statement:
            statements.append((i, statement))
        i += line_count
    return statements


def _and_list_segments(text: str) -> Optional[List[Tuple[int, int]]]:
    """
    Split a statement at its top-level "&&" operators.

    Returns the (start, end) offsets of the parts, or None when the statement
    uses any other operator at the top level (pipes, ";", "||", subshells).
    """
    scan = _scan_shell(text)
    if not scan.complete:
        return None
    segments = []
    start = 0
    for token in scan.tokens:
        if token.kind != "op" or token.depth != 0:
            continue
        if token.value != "&&":
            return None
        segments.append((start, token.start))
        start = token.end
    segments.append((start, len(text)))
    return segments


def _split_words(text: str) -> Optional[List[str]]:
    """Split a simple command into words; None if it cannot be split."""
    try:
        return shlex.split(text)
    except ValueError:
        return None


# Options of "git clone" that take a value as the next argument.
_GIT_CLONE_VALUE_OPTIONS = frozenset({
    "-b", "--branch", "--depth", "-o", "--origin", "-c", "--config", "--reference",
    "--reference-if-able", "--separate-git-dir", "-j", "--jobs", "--filter", "-u",
    "--upload-pack", "--template", "--shallow-since", "--shallow-exclude",
    "--server-option", "--bundle-uri",
})


def _git_clone_arguments(words: List[str]) -> Optional[Tuple[str, Optional[str]]]:
    """(url, directory) of a "git clone" command, or None for any other command."""
    if len(words) < 3 or words[0] != "git" or words[1] != "clone":
        return None
    positional = []
    i = 2
    while i < len(words):
        word = words[i]
        if word == "--":
            positional.extend(words[i + 1:])
            break
        if word.startswith("-"):
            i += 2 if word in _GIT_CLONE_VALUE_OPTIONS else 1
            continue
        positional.append(word)
        i += 1
    if not positional:
        return None
    return positional[0], (positional[1] if len(positional) > 1 else None)


def repository_name_from_url(url: str) -> str:
    """The directory name "git clone" gives a URL: "https://host/o/repo.git" -> "repo"."""
    path = url.strip().rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return re.split(r"[/:\\]", path)[-1]


def _cd_target(words: Optional[List[str]]) -> Optional[str]:
    """The directory of a plain "cd DIR" command, or None for any other command."""
    if not words or len(words) != 2 or words[0] != "cd":
        return None
    return words[1]


def _relative_to(directory: str, target: str) -> Optional[str]:
    """
    Where "cd directory" goes, relative to target, if it goes into target.

    Returns "" for target itself, "sub/dir" for a directory inside it and
    None for anywhere else.
    """
    def normalize(path: str) -> str:
        while path.startswith("./"):
            path = path[2:]
        return path.rstrip("/")

    path, target = normalize(directory), normalize(target)
    if path == target:
        return ""
    if path.startswith(target + "/"):
        return path[len(target) + 1:]
    return None


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

class _Block(NamedTuple):
    """A code block of a document."""
    language: str
    lines: List[str]        # with the block's indentation removed
    line_number: int        # line of the block's first content line (1-based)
    section: Optional[str]
    in_install_section: bool
    context: str


class _ProseLine(NamedTuple):
    """A line of a document outside its code blocks."""
    line_number: int
    text: str
    section: Optional[str]
    in_install_section: bool


# Headings of sections that describe installation.
_INSTALL_HEADING = re.compile(
    r"\b(?:install\w*|setup|set[\s-]?up|setting[\s-]up|getting[\s-]started|get[\s-]started|"
    r"quick[\s-]?start|build\w*|compil\w*|from[\s-]source|prerequisites?|requirements|"
    r"dependencies|bootstrap\w*)\b",
    re.IGNORECASE,
)

# Base names of documents that are about installation as a whole.
_INSTALL_DOCUMENT_NAMES = frozenset({
    "install", "installation", "installing", "setup", "build", "building",
    "getting-started", "getting_started", "quickstart",
})

_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_SETEXT_UNDERLINE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_HTML_HEADING = re.compile(r"^\s*<h([1-6])\b[^>]*>(.*?)</h\1>", re.IGNORECASE)
_LIST_OR_QUOTE = re.compile(r"^\s*(?:[-*+>]|\d+[.)])\s")
_FENCE_OPEN = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_INLINE_CODE = re.compile(r"(?<!`)(`{1,2})(?!`)(.+?)(?<!`)\1(?!`)")

_RST_DIRECTIVE = re.compile(
    r"^(?P<indent>[ \t]*)\.\.[ \t]+(?P<name>code-block|sourcecode|code|prompt)::[ \t]*(?P<argument>.*)$",
    re.IGNORECASE,
)
_RST_OPTION = re.compile(r"^[ \t]+:[\w-]+:")
_RST_ADORNMENT = re.compile(r"^([!-/:-@\[-`{-~])\1+[ \t]*$")


class _Sections:
    """Tracks the headings above the current position in a document."""

    def __init__(self, whole_document_is_install: bool):
        self._stack: List[Tuple[int, str]] = []
        self._seen_heading = False
        self._whole_document_is_install = whole_document_is_install

    def add(self, level: int, title: str) -> None:
        first = not self._seen_heading
        self._seen_heading = True
        if first and level == 1:
            return      # the document's title says nothing about its sections
        while self._stack and self._stack[-1][0] >= level:
            self._stack.pop()
        self._stack.append((level, title.strip()))

    @property
    def current(self) -> Optional[str]:
        return self._stack[-1][1] if self._stack else None

    @property
    def is_install(self) -> bool:
        return self._whole_document_is_install or any(
            _INSTALL_HEADING.search(title) for _, title in self._stack
        )


def _indent_width(text: str) -> int:
    """Width of leading whitespace, with tabs to the next multiple of four."""
    width = 0
    for c in text:
        if c == "\t":
            width += 4 - width % 4
        elif c == " ":
            width += 1
        else:
            break
    return width


def _dedent(line: str, width: int) -> str:
    """Remove up to width columns of leading whitespace."""
    column = 0
    i = 0
    while i < len(line) and column < width and line[i] in " \t":
        column += 4 - column % 4 if line[i] == "\t" else 1
        i += 1
    return line[i:]


def _language(info: str) -> str:
    """The language a code block's info string names: "{.bash}", "bash title=x" -> "bash"."""
    match = re.match(r"^[{.\s]*([A-Za-z0-9_+#-]*)", info.strip())
    language = match.group(1).lower() if match else ""
    return language[len("language-"):] if language.startswith("language-") else language


def _context(recent: List[str]) -> str:
    """Context for a block: the end of the text just before it."""
    return " ".join(recent)[-200:]


def _scan_markdown(content: str, whole_document_is_install: bool) -> Tuple[List[_Block], List[_ProseLine]]:
    """Find the fenced code blocks and the prose lines of a Markdown document."""
    lines = content.split("\n")
    sections = _Sections(whole_document_is_install)
    blocks: List[_Block] = []
    prose: List[_ProseLine] = []
    recent: List[str] = []
    paragraph_line: Optional[str] = None    # text a setext underline would make a heading
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        fence = _FENCE_OPEN.match(line)
        if fence and not (fence.group("fence")[0] == "`" and "`" in fence.group("info")):
            marker = fence.group("fence")
            closing = re.compile(
                r"^[ \t]*" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*$"
            )
            end = i + 1
            while end < n and not closing.match(lines[end]):
                end += 1
            if end >= n:
                # Markdown runs such a block to the end of the document; running
                # the rest of the document as commands is not worth the risk.
                logger.warning(f"Ignoring a code block on line {i + 1} that is never closed")
                break
            width = _indent_width(fence.group("indent"))
            blocks.append(_Block(
                language=_language(fence.group("info")),
                lines=[_dedent(body_line, width) for body_line in lines[i + 1:end]],
                line_number=i + 2,
                section=sections.current,
                in_install_section=sections.is_install,
                context=_context(recent),
            ))
            paragraph_line = None
            i = end + 1
            continue

        atx = _ATX_HEADING.match(line)
        html = None if atx else _HTML_HEADING.match(line)
        if atx:
            sections.add(len(atx.group(1)), atx.group(2) or "")
        elif html:
            sections.add(int(html.group(1)), re.sub(r"<[^>]+>", "", html.group(2)))
        elif paragraph_line is not None and _SETEXT_UNDERLINE.match(line):
            sections.add(1 if line.strip().startswith("=") else 2, paragraph_line)
        elif line.strip():
            prose.append(_ProseLine(i + 1, line, sections.current, sections.is_install))
            recent = (recent + [line.strip()])[-3:]
            paragraph_line = None if _LIST_OR_QUOTE.match(line) else line.strip()
            i += 1
            continue
        paragraph_line = None
        i += 1
    return blocks, prose


def _scan_rst(content: str, whole_document_is_install: bool) -> Tuple[List[_Block], List[_ProseLine]]:
    """Find the code blocks and the prose lines of a reStructuredText document."""
    lines = content.split("\n")
    sections = _Sections(whole_document_is_install)
    styles: List[Tuple[str, bool]] = []     # heading styles, in order of first use
    blocks: List[_Block] = []
    prose: List[_ProseLine] = []
    recent: List[str] = []
    i, n = 0, len(lines)

    def indented_block(start: int, indent: int) -> Tuple[List[str], int, int]:
        """The lines from start that are indented more than indent: (lines, first line, end)."""
        end = start
        while end < n and (not lines[end].strip() or _indent_width(lines[end]) > indent):
            end += 1
        body = lines[start:end]
        while body and not body[0].strip():
            body.pop(0)
            start += 1
        while body and not body[-1].strip():
            body.pop()
        width = min((_indent_width(line) for line in body if line.strip()), default=0)
        return [_dedent(line, width) for line in body], start, end

    def add_block(language: str, body: List[str], first_line: int) -> None:
        if body:
            blocks.append(_Block(language, body, first_line + 1, sections.current,
                                 sections.is_install, _context(recent)))

    while i < n:
        line = lines[i]
        directive = _RST_DIRECTIVE.match(line)
        if directive:
            argument = directive.group("argument").strip()
            language = _language(argument) if argument else ""
            start = i + 1
            while start < n and _RST_OPTION.match(lines[start]):
                start += 1
            body, first_line, end = indented_block(start, _indent_width(directive.group("indent")))
            add_block(language, body, first_line)
            i = end
            continue

        stripped = line.strip()
        # "Install it with::" introduces a literal block.
        if stripped.endswith("::") and not stripped.startswith(".."):
            following = i + 1
            while following < n and not lines[following].strip():
                following += 1
            if following > i + 1 and following < n and _indent_width(lines[following]) > _indent_width(line):
                if stripped != "::":
                    prose.append(_ProseLine(i + 1, line, sections.current, sections.is_install))
                    recent = (recent + [stripped])[-3:]
                body, first_line, end = indented_block(following, _indent_width(line))
                add_block("", body, first_line)
                i = end
                continue

        # Titles: underlined, or overlined and underlined with the same character.
        if (_RST_ADORNMENT.match(line) and i + 2 < n and lines[i + 1].strip()
                and lines[i + 2].strip() == stripped):
            style, title, step = (stripped[0], True), lines[i + 1].strip(), 3
        elif (stripped and not line[0].isspace() and i + 1 < n
                and _RST_ADORNMENT.match(lines[i + 1])
                and len(lines[i + 1].strip()) >= len(stripped)):
            style, title, step = (lines[i + 1].strip()[0], False), stripped, 2
        else:
            style = None
        if style is not None:
            if style not in styles:
                styles.append(style)
            sections.add(styles.index(style) + 1, title)
            i += step
            continue

        if stripped:
            prose.append(_ProseLine(i + 1, line, sections.current, sections.is_install))
            recent = (recent + [stripped])[-3:]
        i += 1
    return blocks, prose


def _is_installation_document(file_path: Optional[str]) -> bool:
    """Whether a document is about installation as a whole (INSTALL.md, SETUP.md, ...)."""
    if not file_path:
        return False
    name = os.path.splitext(os.path.basename(file_path))[0].lower()
    return name in _INSTALL_DOCUMENT_NAMES


class DocumentationParser:
    """
    Parses documentation to extract installation commands.
    """

    def __init__(self, llm_client=None):
        """
        Initialize the DocumentationParser.

        Args:
            llm_client: Optional LLM client for advanced parsing. If None, only regex-based parsing is used.
        """
        self.llm_client = llm_client

    def get_installation_commands(self, content: str, file_path: Optional[str] = None) -> List[Command]:
        """
        Extract installation commands from documentation.

        Args:
            content: Documentation content.
            file_path: Path to the documentation file.

        Returns:
            The commands to run, in the order the documentation gives them.
            Commands that cannot run in the sandbox are left out.
        """
        candidates = self.extract_commands(content, file_path)
        commands = [cmd for cmd in self.select_installation_commands(candidates) if not cmd.skip_reason]

        # Use LLM for additional extraction if available
        if self.llm_client and len(commands) < 3:  # Only use LLM if few commands found
            commands = self.deduplicate_commands(commands + self._extract_with_llm(content, file_path))

        return commands

    def extract_commands(self, content: str, file_path: Optional[str] = None) -> List[Command]:
        """
        Find every command in a document, in document order.

        Each command's relevance says whether it is in a code block or inline
        code, and whether it is under an installation heading; its skip_reason
        says why it cannot run in the sandbox, if it cannot. Use
        select_installation_commands() to pick the installation commands,
        across one or several documents.

        Args:
            content: Documentation content.
            file_path: Path to the documentation file. Files ending in .rst
                are read as reStructuredText, others as Markdown.

        Returns:
            List of candidate commands.
        """
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        whole_document_is_install = _is_installation_document(file_path)
        rst = bool(file_path and file_path.lower().endswith(".rst"))
        scan = _scan_rst if rst else _scan_markdown
        blocks, prose = scan(content, whole_document_is_install)

        commands: List[Command] = []
        for block in blocks:
            commands.extend(self._commands_from_block(block, file_path))
        commands.extend(self._commands_from_prose(prose, file_path))
        commands.sort(key=lambda cmd: cmd.line_number or 0)
        return commands

    def select_installation_commands(self, commands: Iterable[Command]) -> List[Command]:
        """
        Pick the installation commands among the candidates extract_commands() found.

        Code blocks under installation headings come first, then inline code
        under such headings, then code blocks and finally inline code anywhere
        else: the first of these that the documentation has is taken. Commands
        keep their document order and repeats are removed. Commands that
        cannot run in the sandbox are kept, with their skip_reason, so that
        they can be reported.

        Args:
            commands: Candidate commands, from one or more documents.

        Returns:
            The installation commands.
        """
        commands = list(commands)
        for relevance in (RELEVANCE_INSTALL_BLOCK, RELEVANCE_INSTALL_INLINE,
                          RELEVANCE_OTHER_BLOCK, RELEVANCE_OTHER_INLINE):
            chosen = [cmd for cmd in commands if cmd.relevance == relevance]
            if chosen:
                return self.deduplicate_commands(chosen)
        return []

    def skip_repository_clone(self, commands: List[Command], repository_names: Iterable[str]) -> List[Command]:
        """
        Skip the documentation's steps that clone the repository being installed.

        Instructions usually start with "git clone <url>" and "cd <name>".
        NovaSystem has already provided the repository, and commands start in
        its root directory, so running these steps would install a second copy
        of the project (and, for a local directory, the published version
        instead of the local one). A plain "cd" just before the clone, which
        picks where the clone goes, is skipped too.

        Args:
            commands: Installation commands, in order.
            repository_names: Names of the repository being installed
                (compared without regard to case).

        Returns:
            The commands, with those steps marked as skipped; a step joined to
            others with "&&" is removed from the command's text instead.
        """
        names = {name.lower() for name in repository_names if name}
        if not names:
            return list(commands)
        reason = "clones the repository, which NovaSystem has already provided"
        result: List[Command] = []
        clone_target: Optional[str] = None     # directory of the last skipped clone

        def skipped(cmd: Command, why: str) -> Command:
            copy = cmd.copy_with_text(cmd.text)
            copy.skip_reason = why
            return copy

        for cmd in commands:
            if cmd.skip_reason:
                result.append(cmd)
                continue
            # A clone's "cd" may be the command right after it, and only that one.
            pending, clone_target = clone_target, None
            segments = _and_list_segments(cmd.text)
            if not segments:
                result.append(cmd)
                continue
            parts = [cmd.text[start:end].strip() for start, end in segments]
            words = [_split_words(part) for part in parts]
            dropped = 0
            cloned = False

            clone = _git_clone_arguments(words[0]) if words[0] else None
            if clone and repository_name_from_url(clone[0]).lower() in names:
                previous = result[-1] if result else None
                if previous is not None and not previous.skip_reason and _cd_target(_split_words(previous.text)):
                    result[-1] = skipped(previous, "chooses where to clone the repository, which NovaSystem has already provided")
                pending = clone[1] or repository_name_from_url(clone[0])
                dropped = 1
                cloned = True

            replacement: Optional[str] = None
            if pending is not None and dropped < len(parts):
                directory = _cd_target(words[dropped])
                inside = _relative_to(directory, pending) if directory else None
                if inside is not None:
                    if inside:
                        replacement = f"cd {shlex.quote(inside)}"
                    dropped += 1
                    pending = None
            if cloned and dropped == len(parts):
                clone_target = pending

            if dropped == 0:
                result.append(cmd)
                continue
            remaining = cmd.text[segments[dropped][0]:].strip() if dropped < len(segments) else ""
            if replacement:
                remaining = f"{replacement} && {remaining}" if remaining else replacement
            if remaining:
                logger.info(f"Running '{remaining}' instead of '{cmd.text}': the repository is already provided")
                result.append(cmd.copy_with_text(remaining))
            elif cloned:
                result.append(skipped(cmd, reason))
            else:
                result.append(skipped(cmd, "enters the clone of the repository, which NovaSystem has already provided"))
        return result

    def _commands_from_block(self, block: _Block, file_path: Optional[str]) -> List[Command]:
        """Commands of one code block."""
        language = block.language
        if language not in SHELL_LANGUAGES and language not in SESSION_LANGUAGES \
                and language not in UNTAGGED_LANGUAGES:
            return []   # Python, JSON, YAML, PowerShell, ...: not shell commands

        first = next((line for line in block.lines if line.strip() and not line.strip().startswith("#")), None)
        if first is None:
            return []
        session = bool(_PROMPT.match(first))
        statements = _split_statements(block.lines, session)
        if not session and language not in SHELL_LANGUAGES:
            # Without prompts, an untagged block or a session's output is only
            # taken for commands when every line of it starts with a program.
            if not statements or not all(
                _command_words(text) and _is_known_program(_command_words(text)[0])
                for _, text in statements
            ):
                return []

        relevance = RELEVANCE_INSTALL_BLOCK if block.in_install_section else RELEVANCE_OTHER_BLOCK
        return [
            Command(
                text=text,
                source=CommandSource.CODE_BLOCK,
                command_type=self._detect_command_type(text),
                context=block.context,
                line_number=block.line_number + index,
                file_path=file_path,
                priority=self._calculate_command_priority(text, block.context),
                section=block.section,
                relevance=relevance,
                skip_reason=_skip_reason(text),
            )
            for index, text in statements
        ]

    def _commands_from_prose(self, prose: List[_ProseLine], file_path: Optional[str]) -> List[Command]:
        """Commands written as inline code."""
        commands = []
        for line in prose:
            for match in _INLINE_CODE.finditer(line.text):
                code = match.group(2).strip()
                if not self._is_likely_command(code):
                    continue
                context = line.text.strip()
                # Inline commands have slightly lower priority than code blocks
                priority = max(1, self._calculate_command_priority(code, context) - 5)
                commands.append(Command(
                    text=code,
                    source=CommandSource.INLINE_CODE,
                    command_type=self._detect_command_type(code),
                    context=context,
                    line_number=line.line_number,
                    file_path=file_path,
                    priority=priority,
                    section=line.section,
                    relevance=RELEVANCE_INSTALL_INLINE if line.in_install_section else RELEVANCE_OTHER_INLINE,
                    skip_reason=_skip_reason(code),
                ))
        return commands

    def _extract_code_blocks(self, content: str, file_path: Optional[str] = None) -> List[Command]:
        """
        Extract commands from code blocks.

        Args:
            content: Documentation content.
            file_path: Path to the documentation file.

        Returns:
            List of extracted commands, including ones that cannot run in the sandbox.
        """
        return [cmd for cmd in self.extract_commands(content, file_path)
                if cmd.source == CommandSource.CODE_BLOCK]

    def _extract_inline_code(self, content: str, file_path: Optional[str] = None) -> List[Command]:
        """
        Extract commands from inline code (e.g., `pip install package`).

        Args:
            content: Documentation content.
            file_path: Path to the documentation file.

        Returns:
            List of extracted commands, including ones that cannot run in the sandbox.
        """
        return [cmd for cmd in self.extract_commands(content, file_path)
                if cmd.source == CommandSource.INLINE_CODE]

    def _extract_with_llm(self, content: str, file_path: Optional[str] = None) -> List[Command]:
        """
        Use LLM to extract commands from documentation.

        Args:
            content: Documentation content.
            file_path: Path to the documentation file.

        Returns:
            List of extracted commands.
        """
        if not self.llm_client:
            return []

        # Truncate content if it's too long
        truncated_content = content
        if len(content) > 8000:
            truncated_content = content[:8000] + "..."

        try:
            # Create prompt for LLM
            prompt = f"""
            Extract installation commands from the following documentation.
            Return only the commands in this exact JSON format:
            [
                {{
                    "command": "command text",
                    "type": "shell|python|javascript|docker",
                    "priority": 1-100 (higher is more important for installation),
                    "context": "brief explanation of what this command does"
                }}
            ]

            DOCUMENTATION:
            {truncated_content}
            """

            # Ask LLM to extract commands
            result = self.llm_client.extract_commands(prompt)

            # Parse the result as JSON
            try:
                # Try to find JSON in the response
                json_str = re.search(r'\[[\s\S]*\]', result)
                if json_str:
                    llm_commands = json.loads(json_str.group(0))
                else:
                    logger.warning("LLM response didn't contain valid JSON array")
                    return []

            except json.JSONDecodeError:
                logger.warning("Failed to parse LLM response as JSON")
                return []

            # Convert to Command objects
            commands = []
            for cmd_data in llm_commands:
                try:
                    command_type_str = cmd_data.get("type", "shell").lower()
                    if command_type_str == "shell":
                        command_type = CommandType.SHELL
                    elif command_type_str == "python":
                        command_type = CommandType.PYTHON
                    elif command_type_str == "javascript":
                        command_type = CommandType.JAVASCRIPT
                    elif command_type_str == "docker":
                        command_type = CommandType.DOCKER
                    else:
                        command_type = CommandType.UNKNOWN

                    cmd = Command(
                        text=cmd_data["command"],
                        source=CommandSource.LLM_EXTRACTED,
                        command_type=command_type,
                        context=cmd_data.get("context", ""),
                        file_path=file_path,
                        priority=cmd_data.get("priority", 50),
                        skip_reason=_skip_reason(cmd_data["command"]),
                    )
                    commands.append(cmd)
                except KeyError:
                    # Skip malformed command data
                    continue

            return commands

        except Exception as e:
            logger.warning(f"Error using LLM for command extraction: {str(e)}")
            return []

    def _is_likely_command(self, text: str) -> bool:
        """
        Check if inline code is likely to be a command.

        Inline code names files, options and programs far more often than it
        gives a command, so it counts as one only when it is a single line that
        starts with a well-known program and has arguments ("pip install foo",
        not "pip"), or runs a script of the repository ("./configure").

        Args:
            text: Text to check.

        Returns:
            True if text is likely a command, False otherwise.
        """
        text = text.strip()
        if not text or "\n" in text:
            return False
        words = _command_words(text)
        if not words:
            return False
        if len(text.split()) < 2 and not words[0].startswith(("./", "../")):
            return False
        return _is_known_program(words[0])

    def _detect_command_type(self, command: str) -> CommandType:
        """
        Detect the type of a command.

        Args:
            command: Command text.

        Returns:
            Command type.
        """
        return _detect_type(command)

    def _calculate_command_priority(self, command: str, context: str) -> int:
        """
        Calculate priority for a command based on its content and context.

        Args:
            command: Command text.
            context: Context around the command.

        Returns:
            Priority (0-100, higher = more important).
        """
        priority = 50  # Default priority
        text = command.lower()
        words = set(re.findall(r"[a-z0-9_+-]+", text))

        # Installation-related commands get higher priority
        if re.search(r"\b(?:install|setup|build|init)\b", text):
            priority += 20

        # Package managers get high priority
        if words & {"pip", "pip3", "npm", "yarn", "pnpm", "apt-get", "apt", "yum", "dnf",
                    "poetry", "conda", "cargo", "gem", "composer"}:
            priority += 15

        # Configuration commands get medium priority
        if re.search(r"\b(?:config|configure|settings)\b", text):
            priority += 10

        # Test commands get lower priority
        if re.search(r"\b(?:test|tests|check|lint)\b", text):
            priority -= 10

        # Context adjustments
        context_lower = context.lower()
        if re.search(r"\binstall", context_lower):
            priority += 10
        if re.search(r"\bsetup\b|\bset up\b|getting started", context_lower):
            priority += 10
        if re.search(r"\bprerequisites?\b|\brequirements\b", context_lower):
            priority += 15

        # Ensure priority is in range [1, 100]
        return max(1, min(100, priority))

    def deduplicate_commands(self, commands: List[Command]) -> List[Command]:
        """
        Remove repeated commands, keeping the first occurrence.

        A command is only a repeat if the working directory cannot have changed
        since it last appeared: "npm install" after "cd ../backend" is a step of
        its own. Commands that change directory are never removed.

        Args:
            commands: List of commands.

        Returns:
            Deduplicated list of commands, in their original order.
        """
        seen = set()
        unique_commands = []
        for cmd in commands:
            if _CHANGES_DIRECTORY.search(cmd.text):
                unique_commands.append(cmd)
                seen = set()
                continue
            key = " ".join(cmd.text.split())
            if key in seen:
                logger.debug(f"Dropping repeated command: {cmd.text}")
                continue
            seen.add(key)
            unique_commands.append(cmd)
        return unique_commands

    # Earlier name of deduplicate_commands.
    _deduplicate_commands = deduplicate_commands

    def prioritize_commands(self, commands: List[Command]) -> List[Command]:
        """
        Order commands for execution.

        Installation steps depend on each other in the order the documentation
        gives them (clone, enter the directory, create a virtual environment,
        install), so that order is kept; priority does not reorder commands.

        Args:
            commands: List of commands.

        Returns:
            The commands, in documentation order.
        """
        return list(commands)

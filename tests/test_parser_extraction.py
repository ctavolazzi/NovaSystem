"""
Tests for how DocumentationParser finds commands in documentation.

They cover Markdown fences, code block languages, multi-line shell
statements, terminal transcripts, headings and sections, relevance tiers and
select_installation_commands(), inline code, reStructuredText, line numbers
and document order, and finally get_installation_commands() on a realistic
README.
"""

import logging
import textwrap

import pytest

from novasystem.parser import (
    CommandSource,
    CommandType,
    DocumentationParser,
    RELEVANCE_INSTALL_BLOCK,
    RELEVANCE_INSTALL_INLINE,
    RELEVANCE_OTHER_BLOCK,
    RELEVANCE_OTHER_INLINE,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def doc(text):
    """A document written indented in a test: dedented, without its first newline."""
    text = textwrap.dedent(text)
    return text[1:] if text.startswith("\n") else text


# Line of the first body line of the code block that install_doc() writes.
BLOCK_FIRST_LINE = 6


def install_doc(body, language="bash"):
    """A README whose Installation section holds one code block with the given body."""
    return "# Project\n\n## Installation\n\n```" + language + "\n" + body + "\n```\n"


def extract(content, file_path=None):
    return DocumentationParser().extract_commands(content, file_path)


def texts(commands):
    return [cmd.text for cmd in commands]


def found(content, file_path=None):
    """Texts of every command extract_commands() finds."""
    return texts(extract(content, file_path))


def selected(content, file_path=None):
    parser = DocumentationParser()
    return parser.select_installation_commands(parser.extract_commands(content, file_path))


# ---------------------------------------------------------------------------
# Markdown fences
# ---------------------------------------------------------------------------

def test_backtick_fence_under_installation_heading_gives_one_command_per_line():
    content = doc("""
        # Project

        Some introduction.

        ## Installation

        ```bash
        pip install project
        npm install
        make
        ```
        """)
    commands = extract(content, "README.md")
    assert [
        (c.text, c.source, c.command_type, c.line_number, c.section, c.relevance, c.file_path)
        for c in commands
    ] == [
        ("pip install project", CommandSource.CODE_BLOCK, CommandType.PYTHON, 8,
         "Installation", RELEVANCE_INSTALL_BLOCK, "README.md"),
        ("npm install", CommandSource.CODE_BLOCK, CommandType.JAVASCRIPT, 9,
         "Installation", RELEVANCE_INSTALL_BLOCK, "README.md"),
        ("make", CommandSource.CODE_BLOCK, CommandType.SHELL, 10,
         "Installation", RELEVANCE_INSTALL_BLOCK, "README.md"),
    ]
    assert [c.skip_reason for c in commands] == [None, None, None]


def test_tilde_fence_is_a_code_block():
    content = doc("""
        ## Install

        ~~~sh
        ./configure
        make
        ~~~
        """)
    assert [(c.text, c.line_number, c.section) for c in extract(content)] == [
        ("./configure", 4, "Install"),
        ("make", 5, "Install"),
    ]


@pytest.mark.parametrize("outer_open, outer_close", [
    pytest.param("````markdown", "````", id="longer-backtick-fence"),
    pytest.param("~~~markdown", "~~~", id="tilde-fence"),
])
def test_fence_inside_a_longer_or_different_fence_does_not_close_it(outer_open, outer_close):
    # An example README shown in Markdown: the bash block inside it is not an instruction.
    content = doc("""
        ## Installation

        {open}
        ```bash
        rm -rf ~/.cache/project
        ```
        {close}

        ```bash
        pip install project
        ```
        """).format(open=outer_open, close=outer_close)
    assert [(c.text, c.line_number) for c in extract(content)] == [("pip install project", 10)]


def test_closing_fence_may_be_longer_than_the_opening_fence():
    content = doc("""
        ## Installation

        ```bash
        make
        `````

        ```bash
        make install
        ```
        """)
    assert [(c.text, c.line_number) for c in extract(content)] == [("make", 4), ("make install", 8)]


def test_fences_indented_in_list_items_are_dedented():
    content = doc(r"""
        ## Installation

        1. Configure the build:

           ```bash
           ./configure \
               --prefix=/usr/local
           ```

        2. Write the settings:

            ```bash
            cat > settings.ini <<EOF
            [core]
            debug = false
            EOF
            ```

        - Build it:
          ```sh
          make
          ```
        """)
    assert [(c.text, c.line_number) for c in extract(content)] == [
        ("./configure \\\n    --prefix=/usr/local", 6),
        ("cat > settings.ini <<EOF\n[core]\ndebug = false\nEOF", 13),
        ("make", 21),
    ]


def test_tab_indented_fence_is_dedented_by_its_indentation():
    content = (
        "## Installation\n\n1. Build:\n\n"
        "\t```bash\n\t./configure \\\n\t    --prefix=/usr\n\tmake\n\t```\n"
    )
    assert found(content) == ["./configure \\\n    --prefix=/usr", "make"]


@pytest.mark.parametrize("info", [
    "bash",
    "Bash",
    "zsh",
    " sh",
    'bash title="install.sh"',
    "bash {.line-numbers}",
    "{.bash}",
    "{.sh .numberLines}",
    "language-bash",
    "shell script",
])
def test_info_string_naming_a_shell_makes_a_shell_block(info):
    # "acme" is not a well-known program: only a shell block takes its lines as commands.
    assert found(install_doc("acme init\nacme sync", language=info)) == ["acme init", "acme sync"]


@pytest.mark.parametrize("info", [
    "python", "{.python}", 'python title="setup.py"', "json", "yaml", "toml", "ini",
    "dockerfile", "Dockerfile", "makefile", "javascript", "ruby", "diff", "r", "{r}",
    "powershell", "ps1", "bat", "cmd",
])
def test_code_blocks_in_other_languages_are_ignored(info):
    assert found(install_doc("pip install project\nmake", language=info)) == []


LINE_ENDINGS_DOC = (
    "Project\n"
    "=======\n"
    "\n"
    "Installation\n"
    "------------\n"
    "\n"
    "```bash\n"
    "./configure \\\n"
    "  --prefix=/usr\n"
    "cat > app.ini <<EOF\n"
    "[app]\n"
    "EOF\n"
    "```\n"
    "\n"
    "Then run `make install`.\n"
)


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["LF", "CRLF", "CR"])
def test_line_endings_do_not_change_what_is_found(newline):
    content = LINE_ENDINGS_DOC.replace("\n", newline)
    assert [(c.text, c.source, c.line_number, c.section, c.relevance) for c in extract(content)] == [
        ("./configure \\\n  --prefix=/usr", CommandSource.CODE_BLOCK, 8,
         "Installation", RELEVANCE_INSTALL_BLOCK),
        ("cat > app.ini <<EOF\n[app]\nEOF", CommandSource.CODE_BLOCK, 10,
         "Installation", RELEVANCE_INSTALL_BLOCK),
        ("make install", CommandSource.INLINE_CODE, 15,
         "Installation", RELEVANCE_INSTALL_INLINE),
    ]


def test_fence_that_is_never_closed_is_ignored_with_a_warning(caplog):
    content = doc("""
        ## Installation

        ```bash
        pip install project
        ```

        ```bash
        rm -rf build
        make

        Then run `make install`.
        """)
    with caplog.at_level(logging.WARNING, logger="novasystem.parser"):
        commands = extract(content)
    # Markdown runs an unclosed block to the end of the document: nothing after
    # its opening fence is taken, not even inline code.
    assert texts(commands) == ["pip install project"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "never closed" in warnings[0]
    assert "line 7" in warnings[0]


# ---------------------------------------------------------------------------
# Languages
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("language", [
    "bash", "sh", "shell", "zsh", "ksh", "dash", "shell-script", "shellscript",
])
def test_shell_blocks_take_every_statement_even_of_unknown_programs(language):
    body = "acme init --force\n./bin/acme sync"
    assert found(install_doc(body, language)) == ["acme init --force", "./bin/acme sync"]


UNTAGGED_LANGUAGES = ["", "text", "txt", "plain", "plaintext", "none", "nohighlight", "no-highlight"]


@pytest.mark.parametrize("language", UNTAGGED_LANGUAGES)
def test_untagged_block_of_well_known_programs_is_taken(language):
    body = "pip install project\nnpm install"
    assert found(install_doc(body, language)) == ["pip install project", "npm install"]


@pytest.mark.parametrize("language", UNTAGGED_LANGUAGES)
def test_untagged_block_with_a_line_that_is_not_a_command_is_ignored(language):
    body = "pip install project\nSuccessfully installed project-1.0"
    assert found(install_doc(body, language)) == []


def test_untagged_block_recognizes_the_forms_of_well_known_programs():
    body = "\n".join([
        "# System packages first",
        "sudo apt-get install -y build-essential",
        "CC=clang make",
        "python3.11 -m venv .venv",
        "pip3.12 install wheel",
        "./configure",
        "scripts/bootstrap.sh --dev",
        "pip install \\",
        "    project",
    ])
    assert found(install_doc(body, language="")) == [
        "sudo apt-get install -y build-essential",
        "CC=clang make",
        "python3.11 -m venv .venv",
        "pip3.12 install wheel",
        "./configure",
        "scripts/bootstrap.sh --dev",
        "pip install \\\n    project",
    ]


@pytest.mark.parametrize("body", [
    pytest.param("project/\n├── src/\n└── tests/", id="directory-tree"),
    pytest.param("[core]\ndebug = false", id="configuration"),
    pytest.param("> project@1.0.0 build\n> tsc -p .", id="npm-script-output"),
    pytest.param("Usage: project [OPTIONS] COMMAND", id="help-text"),
    pytest.param("pip install project\nThen restart your shell.", id="command-and-prose"),
])
def test_untagged_block_that_is_not_all_commands_is_ignored(body):
    assert found(install_doc(body, language="")) == []


@pytest.mark.parametrize("body, expected", [
    pytest.param("pip install project\nnpm install", ["pip install project", "npm install"],
                 id="well-known-programs"),
    pytest.param("Collecting project\nSuccessfully installed project-1.0", [], id="output"),
])
def test_session_block_without_prompts_follows_the_untagged_rule(body, expected):
    assert found(install_doc(body, "console")) == expected


def test_comment_lines_are_not_commands():
    body = "\n".join([
        "# Install the dependencies",
        "pip install -r requirements.txt",
        "",
        "    # an indented comment",
        "# make docs",
        "make",
    ])
    assert [(c.text, c.line_number) for c in extract(install_doc(body))] == [
        ("pip install -r requirements.txt", BLOCK_FIRST_LINE + 1),
        ("make", BLOCK_FIRST_LINE + 5),
    ]


@pytest.mark.parametrize("body", [
    pytest.param("# nothing to run here\n# pip install project", id="comments-only"),
    pytest.param("", id="empty"),
])
def test_block_without_statements_has_no_commands(body):
    assert found(install_doc(body)) == []


# ---------------------------------------------------------------------------
# Multi-line statements
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("statement", [
    pytest.param("./configure \\\n  --prefix=/usr \\\n  --enable-shared", id="backslash-continuation"),
    pytest.param("cat > config.yml <<EOF\nname: demo\nif: true\ndone: false\nEOF", id="here-document"),
    pytest.param("cat > run.sh <<'END'\necho \"$HOME\"\nfor x in y; do\nEND",
                 id="here-document-single-quoted-delimiter"),
    pytest.param("cat > notes.txt << \"MARK\"\nit's unbalanced\nMARK",
                 id="here-document-double-quoted-delimiter"),
    pytest.param("cat <<-EOF > settings.ini\n\t[core]\n\tdebug = false\n\tEOF",
                 id="here-document-stripping-tabs"),
    pytest.param("python3 - <<EOF\nprint('ready')\nEOF", id="here-document-on-stdin"),
    pytest.param("pip install project &&\n  pip install project-extras", id="trailing-and"),
    pytest.param("make ||\n  echo 'build failed'", id="trailing-or"),
    pytest.param("cat requirements.txt |\n  xargs -n 1 pip install", id="trailing-pipe"),
    pytest.param("if [ ! -d .venv ]; then\n  python3 -m venv .venv\nfi", id="if-fi"),
    pytest.param(
        "if command -v apt-get; then\n  sudo apt-get install -y gcc\n"
        "elif command -v dnf; then\n  sudo dnf install -y gcc\nelse\n  echo 'no package manager'\nfi",
        id="if-elif-else-fi"),
    pytest.param("for pkg in core cli web; do\n  pip install \"./$pkg\"\ndone", id="for-done"),
    pytest.param("while read -r pkg; do\n  pip install \"$pkg\"\ndone < packages.txt", id="while-done"),
    pytest.param("until pg_isready; do\n  sleep 1\ndone", id="until-done"),
    pytest.param(
        "case \"$(uname -s)\" in\n  Linux) sudo apt-get install -y gcc ;;\n"
        "  Darwin) xcode-select --install ;;\nesac",
        id="case-esac"),
    pytest.param("{\n  echo 'export PATH=$HOME/.local/bin:$PATH'\n  echo 'export EDITOR=vim'\n} >> ~/.bashrc",
                 id="brace-group"),
    pytest.param("(\n  cd frontend\n  npm ci\n)", id="subshell"),
    pytest.param("export VERSION=$(\n  git describe --tags\n)", id="command-substitution"),
    pytest.param("install_deps() {\n  pip install -r requirements.txt\n}", id="function-definition"),
    pytest.param("function build {\n  make -j4\n}", id="function-keyword"),
    pytest.param("echo \"first line\nsecond line\" > notes.txt", id="double-quotes-spanning-lines"),
    pytest.param("python3 -c 'import sys\nprint(sys.version)'", id="single-quotes-spanning-lines"),
    pytest.param("for d in core cli; do\n  if [ -d \"$d\" ]; then\n    (cd \"$d\" && make)\n  fi\ndone",
                 id="nested-blocks"),
])
def test_multi_line_statement_stays_one_command(statement):
    commands = extract(install_doc(statement + "\nmake install"))
    assert [(c.text, c.line_number) for c in commands] == [
        (statement, BLOCK_FIRST_LINE),
        ("make install", BLOCK_FIRST_LINE + statement.count("\n") + 1),
    ]


@pytest.mark.parametrize("body, expected", [
    pytest.param("echo if then\ngrep done build.log\npip install case",
                 ["echo if then", "grep done build.log", "pip install case"],
                 id="reserved-words-as-arguments"),
    pytest.param("cd build; cmake ..; make", ["cd build; cmake ..; make"], id="semicolons-on-one-line"),
    pytest.param("grep -q project <<< \"$PROJECTS\"\nmake", ["grep -q project <<< \"$PROJECTS\"", "make"],
                 id="here-string"),
    pytest.param("make 2>&1 | tee build.log\nmake &> all.log\nmake check",
                 ["make 2>&1 | tee build.log", "make &> all.log", "make check"],
                 id="redirections"),
])
def test_statements_that_end_on_their_line_are_not_joined(body, expected):
    assert found(install_doc(body)) == expected


def test_statement_with_an_unclosed_quote_is_taken_alone_without_swallowing_the_block():
    body = "echo \"unterminated\npip install project\nnpm install"
    assert found(install_doc(body)) == ['echo "unterminated', "pip install project", "npm install"]


def test_continuation_backslash_on_the_last_line_of_a_block_is_dropped():
    assert found(install_doc("pip install project \\")) == ["pip install project"]


# ---------------------------------------------------------------------------
# Terminal transcripts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("language", [
    "console", "terminal", "shell-session", "shellsession", "sh-session", "bash-session", "session",
    "Console", "ShellSession",
])
def test_session_block_takes_prompted_lines_and_skips_their_output(language):
    body = "\n".join([
        "$ pip install project",
        "Collecting project",
        "  Downloading project-1.0.tar.gz (10 kB)",
        "Successfully installed project-1.0",
        "$ project --version",
        "project 1.0",
    ])
    assert [(c.text, c.line_number) for c in extract(install_doc(body, language))] == [
        ("pip install project", BLOCK_FIRST_LINE),
        ("project --version", BLOCK_FIRST_LINE + 4),
    ]


@pytest.mark.parametrize("line", [
    "$ pip install project",
    "  $ pip install project",
    "(venv) $ pip install project",
    "(.venv) $ pip install project",
    "user@host:~/project$ pip install project",
    "me@laptop.local:~/src/my-project$ pip install project",
    "(base) user@host:~$ pip install project",
    "% pip install project",
    "\u276f pip install project",
    "\u279c pip install project",
    "(venv) \u276f pip install project",
])
def test_prompt_forms(line):
    body = line + "\nSuccessfully installed project-1.0"
    assert [(c.text, c.line_number) for c in extract(install_doc(body, "console"))] == [
        ("pip install project", BLOCK_FIRST_LINE),
    ]


@pytest.mark.parametrize("line", [
    pytest.param("> pip install project", id="greater-than"),
    pytest.param("  % pip install project", id="indented-percent"),
    pytest.param("  \u276f pip install project", id="indented-chevron"),
    pytest.param("$pip install project", id="no-space-after-dollar"),
    pytest.param("$", id="bare-dollar"),
    pytest.param("pip install project", id="no-prompt"),
])
def test_lines_without_a_prompt_are_output(line):
    body = "$ make\n" + line + "\nmore output"
    assert found(install_doc(body, "console")) == ["make"]


def test_npm_script_banner_lines_starting_with_greater_than_are_output():
    body = "\n".join([
        "$ npm run build",
        "",
        "> project@1.0.0 build",
        "> tsc -p .",
        "",
        "$ npm test",
    ])
    assert [(c.text, c.line_number) for c in extract(install_doc(body, "console"))] == [
        ("npm run build", BLOCK_FIRST_LINE),
        ("npm test", BLOCK_FIRST_LINE + 5),
    ]


def test_continuation_lines_of_a_session_command_are_joined():
    body = "\n".join([
        "$ ./configure \\",
        ">   --prefix=/usr/local",
        "checking for gcc... gcc",
        "$ for pkg in core cli; do",
        ">   pip install \"./$pkg\"",
        "> done",
        "Successfully installed core cli",
        "$ cat > setup.cfg <<EOF",
        "> [metadata]",
        "> name = project",
        "> EOF",
        "$ make \\",
        "    install",
        "install -m 755 project /usr/local/bin",
    ])
    assert [(c.text, c.line_number) for c in extract(install_doc(body, "console"))] == [
        ("./configure \\\n  --prefix=/usr/local", BLOCK_FIRST_LINE),
        ("for pkg in core cli; do\n  pip install \"./$pkg\"\ndone", BLOCK_FIRST_LINE + 3),
        ("cat > setup.cfg <<EOF\n[metadata]\nname = project\nEOF", BLOCK_FIRST_LINE + 7),
        ("make \\\n    install", BLOCK_FIRST_LINE + 11),
    ]


def test_prompt_on_the_first_line_makes_a_shell_block_a_session():
    body = "$ pip install project\nSuccessfully installed project-1.0\n$ project init"
    assert found(install_doc(body, "bash")) == ["pip install project", "project init"]


def test_untagged_block_with_prompts_is_a_session_whatever_its_programs():
    body = "$ acme init\nInitialized an empty configuration in ~/.acme\n$ acme sync"
    assert found(install_doc(body, "")) == ["acme init", "acme sync"]


def test_comment_before_the_first_prompt_still_makes_a_session():
    body = "# Install it:\n$ pip install project\nSuccessfully installed project-1.0"
    assert [(c.text, c.line_number) for c in extract(install_doc(body, "console"))] == [
        ("pip install project", BLOCK_FIRST_LINE + 1),
    ]


# ---------------------------------------------------------------------------
# Headings and sections
# ---------------------------------------------------------------------------

def test_subsections_of_an_installation_section_are_installation_sections():
    content = doc("""
        # Project

        ## Installation

        ### With pipx

        ```bash
        pipx install project
        ```

        ## Usage

        ### Examples

        ```bash
        project --help
        ```
        """)
    assert [(c.text, c.section, c.relevance) for c in extract(content)] == [
        ("pipx install project", "With pipx", RELEVANCE_INSTALL_BLOCK),
        ("project --help", "Examples", RELEVANCE_OTHER_BLOCK),
    ]


def test_setext_headings_are_sections():
    content = doc("""
        My Project
        ==========

        Installation
        ------------

        ```bash
        pip install project
        ```

        Usage
        -----

        ```bash
        project run
        ```
        """)
    assert [(c.text, c.section, c.relevance) for c in extract(content)] == [
        ("pip install project", "Installation", RELEVANCE_INSTALL_BLOCK),
        ("project run", "Usage", RELEVANCE_OTHER_BLOCK),
    ]


def test_html_headings_are_sections():
    content = doc("""
        <h1 align="center">Project</h1>

        <H2 id="installation">Installation</H2>

        ```bash
        pip install project
        ```

        <h2><img src="docs/usage.svg" height="20"> Usage</h2>

        ```bash
        project run
        ```
        """)
    assert [(c.text, c.section, c.relevance) for c in extract(content)] == [
        ("pip install project", "Installation", RELEVANCE_INSTALL_BLOCK),
        ("project run", "Usage", RELEVANCE_OTHER_BLOCK),
    ]


def test_closing_hashes_of_an_atx_heading_are_not_part_of_the_section_name():
    content = "# Project #\n\n## Installation ##\n\n```bash\nmake\n```\n"
    assert [(c.section, c.relevance) for c in extract(content)] == [("Installation", RELEVANCE_INSTALL_BLOCK)]


@pytest.mark.parametrize("title", [
    pytest.param("# Installer Toolkit", id="atx"),
    pytest.param("Installer Toolkit\n=================", id="setext"),
    pytest.param('<h1 align="center">Installer Toolkit</h1>', id="html"),
])
def test_first_heading_of_level_one_is_the_title_not_a_section(title):
    content = title + "\n\n```bash\nmake\n```\n\n## Installation\n\n```bash\nmake install\n```\n"
    assert [(c.text, c.section, c.relevance) for c in extract(content)] == [
        ("make", None, RELEVANCE_OTHER_BLOCK),
        ("make install", "Installation", RELEVANCE_INSTALL_BLOCK),
    ]


def test_first_heading_below_level_one_is_a_section():
    content = "## Installation\n\n```bash\nmake\n```\n"
    assert [(c.section, c.relevance) for c in extract(content)] == [("Installation", RELEVANCE_INSTALL_BLOCK)]


def test_later_heading_of_level_one_is_a_section():
    content = "# Project\n\n```bash\nproject --demo\n```\n\n# Installation\n\n```bash\nmake\n```\n"
    assert [(c.text, c.section, c.relevance) for c in extract(content)] == [
        ("project --demo", None, RELEVANCE_OTHER_BLOCK),
        ("make", "Installation", RELEVANCE_INSTALL_BLOCK),
    ]


@pytest.mark.parametrize("heading", [
    "Installation", "Install", "Installing", "INSTALLATION", "How to install", "Installing from PyPI",
    "Setup", "Set up", "Set-up", "Setting up", "Development setup",
    "Getting started", "Getting Started", "Get started",
    "Quick start", "Quickstart", "Quick-start",
    "Build", "Building", "Building from source", "Compile", "Compiling", "From source",
    "Prerequisites", "Prerequisite", "Requirements", "System requirements", "Dependencies",
    "Bootstrap", "Bootstrapping",
    "1. Installation", "\U0001F4E6 Installation", "**Installation**",
])
def test_installation_headings(heading):
    content = "# Project\n\n## " + heading + "\n\n```bash\nmake\n```\n"
    assert [(c.section, c.relevance) for c in extract(content)] == [(heading, RELEVANCE_INSTALL_BLOCK)]


@pytest.mark.parametrize("heading", [
    "Usage", "Examples", "Configuration", "Settings", "Contributing", "Running the tests",
    "Deployment", "Troubleshooting", "License", "Uninstall", "Uninstalling",
])
def test_other_headings_are_not_installation_sections(heading):
    content = "# Project\n\n## " + heading + "\n\n```bash\nmake\n```\n"
    assert [(c.section, c.relevance) for c in extract(content)] == [(heading, RELEVANCE_OTHER_BLOCK)]


@pytest.mark.parametrize("not_a_heading", [
    pytest.param("    ## Installation", id="indented-four-spaces"),
    pytest.param("#Installation", id="no-space-after-hash"),
    pytest.param("- Installation\n---", id="list-item-before-rule"),
    pytest.param("Installation\n\n---", id="rule-after-blank-line"),
    pytest.param("```bash\n# Installation\n```", id="comment-in-code-block"),
])
def test_lines_that_are_not_headings_do_not_start_a_section(not_a_heading):
    content = "# Project\n\n## Usage\n\n" + not_a_heading + "\n\n```bash\nmake\n```\n"
    assert [(c.text, c.section, c.relevance) for c in extract(content)] == [
        ("make", "Usage", RELEVANCE_OTHER_BLOCK),
    ]


INSTALL_DOCUMENT = doc("""
    # Installing Project

    ```bash
    make
    ```

    ## Troubleshooting

    Run `make check` if the build fails.
    """)


@pytest.mark.parametrize("file_path", [
    "INSTALL.md", "INSTALLATION.md", "SETUP.md", "install.md", "INSTALL", "INSTALL.txt",
    "docs/INSTALL.md", "docs/installation.md", "docs/setup.md",
    "BUILDING.md", "GETTING_STARTED.md", "getting-started.md", "QUICKSTART.md",
])
def test_installation_documents_are_installation_sections_throughout(file_path):
    assert [(c.text, c.section, c.relevance) for c in extract(INSTALL_DOCUMENT, file_path)] == [
        ("make", None, RELEVANCE_INSTALL_BLOCK),
        ("make check", "Troubleshooting", RELEVANCE_INSTALL_INLINE),
    ]


@pytest.mark.parametrize("file_path", [None, "README.md", "docs/README.md", "README.txt", "CONTRIBUTING.md"])
def test_other_documents_are_judged_by_their_headings(file_path):
    assert [(c.text, c.section, c.relevance) for c in extract(INSTALL_DOCUMENT, file_path)] == [
        ("make", None, RELEVANCE_OTHER_BLOCK),
        ("make check", "Troubleshooting", RELEVANCE_OTHER_INLINE),
    ]


# ---------------------------------------------------------------------------
# Relevance tiers and select_installation_commands()
# ---------------------------------------------------------------------------

def test_relevance_levels_are_ordered_from_install_blocks_down_to_other_inline_code():
    assert (RELEVANCE_INSTALL_BLOCK, RELEVANCE_INSTALL_INLINE, RELEVANCE_OTHER_BLOCK,
            RELEVANCE_OTHER_INLINE) == (3, 2, 1, 0)


TIER_PARTS = {
    "other-inline": "Try `pip install other-inline` first.\n\n",
    "other-block": "```bash\npip install other-block\n```\n\n",
    "install-inline": "Run `pip install install-inline` first.\n\n",
    "install-block": "```bash\npip install install-block\n```\n\n",
}


def tiered_doc(parts):
    """A README with the given kinds of commands, before and under its Installation heading."""
    content = "# Project\n\n"
    content += "".join(TIER_PARTS[name] for name in ("other-inline", "other-block") if name in parts)
    content += "## Installation\n\n"
    content += "".join(TIER_PARTS[name] for name in ("install-inline", "install-block") if name in parts)
    return content


def test_relevance_says_where_each_command_was_found():
    commands = extract(tiered_doc(list(TIER_PARTS)))
    assert [(c.text, c.source, c.section, c.relevance) for c in commands] == [
        ("pip install other-inline", CommandSource.INLINE_CODE, None, RELEVANCE_OTHER_INLINE),
        ("pip install other-block", CommandSource.CODE_BLOCK, None, RELEVANCE_OTHER_BLOCK),
        ("pip install install-inline", CommandSource.INLINE_CODE, "Installation", RELEVANCE_INSTALL_INLINE),
        ("pip install install-block", CommandSource.CODE_BLOCK, "Installation", RELEVANCE_INSTALL_BLOCK),
    ]


@pytest.mark.parametrize("parts, expected", [
    pytest.param(["other-inline", "other-block", "install-inline", "install-block"],
                 ["pip install install-block"], id="installation-block"),
    pytest.param(["other-inline", "other-block", "install-inline"],
                 ["pip install install-inline"], id="installation-inline-code-over-other-blocks"),
    pytest.param(["other-inline", "other-block"], ["pip install other-block"], id="other-block"),
    pytest.param(["other-inline"], ["pip install other-inline"], id="other-inline-code"),
    pytest.param([], [], id="nothing"),
])
def test_select_takes_the_highest_tier_the_documentation_has(parts, expected):
    assert texts(selected(tiered_doc(parts))) == expected


def test_select_keeps_document_order_across_installation_sections():
    content = doc("""
        # Project

        ## Prerequisites

        ```bash
        sudo apt-get install -y libpq-dev
        ```

        ## Usage

        ```bash
        project serve
        ```

        ## Building from source

        ```bash
        pip install -r requirements.txt
        make
        ```

        ## Installation

        ```bash
        pip install .
        ```
        """)
    assert texts(selected(content)) == [
        "sudo apt-get install -y libpq-dev",
        "pip install -r requirements.txt",
        "make",
        "pip install .",
    ]


def test_select_drops_repeated_commands_keeping_the_first():
    content = doc("""
        # Project

        ## Installation

        ```bash
        pip install -r requirements.txt
        ```

        ## Development setup

        ```bash
        pip install  -r requirements.txt
        pytest
        ```
        """)
    assert [(c.text, c.line_number) for c in selected(content)] == [
        ("pip install -r requirements.txt", 6),
        ("pytest", 13),
    ]


def test_select_across_documents_prefers_the_installation_document_to_readme_usage():
    parser = DocumentationParser()
    readme = doc("""
        # Project

        ## Usage

        ```bash
        project run --demo
        ```
        """)
    install = doc("""
        # Installing Project

        ```bash
        pip install project
        ```

        ## Troubleshooting

        ```bash
        pip install --upgrade pip
        ```
        """)
    candidates = parser.extract_commands(readme, "README.md") + parser.extract_commands(install, "INSTALL.md")
    assert [(c.text, c.file_path) for c in parser.select_installation_commands(candidates)] == [
        ("pip install project", "INSTALL.md"),
        ("pip install --upgrade pip", "INSTALL.md"),
    ]


def test_select_across_documents_keeps_their_order_and_drops_repeats():
    parser = DocumentationParser()
    readme = "# Project\n\n## Installation\n\n```bash\npip install -r requirements.txt\n```\n"
    setup = "# Setup\n\n```bash\npip install -r requirements.txt\npython manage.py migrate\n```\n"
    candidates = (parser.extract_commands(readme, "README.md")
                  + parser.extract_commands(setup, "docs/setup.md"))
    assert [(c.text, c.file_path) for c in parser.select_installation_commands(candidates)] == [
        ("pip install -r requirements.txt", "README.md"),
        ("python manage.py migrate", "docs/setup.md"),
    ]


def test_select_accepts_any_iterable():
    parser = DocumentationParser()
    candidates = parser.extract_commands(install_doc("pip install project\nmake"))
    assert texts(parser.select_installation_commands(iter(candidates))) == ["pip install project", "make"]
    assert parser.select_installation_commands(iter([])) == []


# ---------------------------------------------------------------------------
# Inline code
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("code", [
    "pip install project",
    "make install",
    "npm ci",
    "cmake ..",
    "git submodule update --init",
    "./configure",
    "../build.sh",
    "scripts/setup.sh --fast",
    "python3.11 -m pip install project",
    "pip3.12 install project",
    "sudo apt-get install -y libssl-dev",
    "CC=clang make all",
])
def test_inline_code_that_is_a_command(code):
    commands = extract("# Project\n\n## Installation\n\nRun `" + code + "` now.\n")
    assert [(c.text, c.source, c.line_number, c.section, c.relevance) for c in commands] == [
        (code, CommandSource.INLINE_CODE, 5, "Installation", RELEVANCE_INSTALL_INLINE),
    ]


@pytest.mark.parametrize("code", [
    pytest.param("pip", id="program-alone"),
    pytest.param("make", id="make-alone"),
    pytest.param("requirements.txt", id="file-name"),
    pytest.param("scripts/setup.sh", id="script-path-alone"),
    pytest.param("--user", id="option"),
    pytest.param("PATH", id="variable"),
    pytest.param("project init", id="unknown-program"),
    pytest.param("import project", id="python-code"),
    pytest.param("https://example.com/install.sh", id="url"),
    pytest.param("~/.config/project", id="path"),
])
def test_inline_code_that_is_not_a_command(code):
    assert extract("# Project\n\n## Installation\n\nSee `" + code + "` for details.\n") == []


def test_inline_code_split_across_lines_is_not_a_command():
    content = "# Project\n\n## Installation\n\nRun `pip install\nproject` to install it.\n"
    assert extract(content) == []


def test_double_backtick_inline_code():
    assert found("# Project\n\n## Installation\n\nRun ``npm ci`` first.\n") == ["npm ci"]


def test_inline_commands_keep_left_to_right_order_within_a_line():
    content = "# Project\n\n## Installation\n\nRun `make`, then `make install`, then `make check`.\n"
    assert [(c.text, c.line_number) for c in extract(content)] == [("make install", 5), ("make check", 5)]


def test_inline_code_in_lists_quotes_and_tables():
    content = doc("""
        # Project

        ## Installation

        - Install the package with `pip install project`.
        > On Debian, first run `sudo apt-get install -y python3-dev`.

        | Step | Command |
        |------|---------|
        | 1    | `npm install` |
        """)
    assert [(c.text, c.line_number) for c in extract(content)] == [
        ("pip install project", 5),
        ("sudo apt-get install -y python3-dev", 6),
        ("npm install", 10),
    ]


def test_get_installation_commands_falls_back_to_inline_code_when_there_are_no_code_blocks():
    content = doc("""
        # Project

        Install it with `pip install project`, then run `project init` and
        `make install` to finish.
        """)
    assert texts(DocumentationParser().get_installation_commands(content)) == [
        "pip install project",
        "make install",
    ]


# ---------------------------------------------------------------------------
# reStructuredText
# ---------------------------------------------------------------------------

def test_rst_code_directives():
    content = doc("""
        =======
        Project
        =======

        Installation
        ============

        .. code-block:: bash

            pip install project
            project init

        .. code:: sh

           make

        .. sourcecode:: console
           :caption: Check the version

           $ project --version
           project 1.0

        .. code-block:: python

            import project

        Usage
        =====

        .. code-block:: bash

            project run
        """)
    commands = extract(content, "README.rst")
    assert [(c.text, c.source, c.line_number, c.section, c.relevance) for c in commands] == [
        ("pip install project", CommandSource.CODE_BLOCK, 10, "Installation", RELEVANCE_INSTALL_BLOCK),
        ("project init", CommandSource.CODE_BLOCK, 11, "Installation", RELEVANCE_INSTALL_BLOCK),
        ("make", CommandSource.CODE_BLOCK, 15, "Installation", RELEVANCE_INSTALL_BLOCK),
        ("project --version", CommandSource.CODE_BLOCK, 20, "Installation", RELEVANCE_INSTALL_BLOCK),
        ("project run", CommandSource.CODE_BLOCK, 32, "Usage", RELEVANCE_OTHER_BLOCK),
    ]


def test_rst_prompt_directive_lines_are_commands():
    content = doc("""
        Project
        =======

        Install
        -------

        .. prompt:: bash $

           pip install project
           project init
        """)
    assert [(c.text, c.line_number) for c in extract(content, "docs/README.rst")] == [
        ("pip install project", 9),
        ("project init", 10),
    ]


def test_rst_literal_blocks_follow_the_untagged_rule():
    content = doc("""
        Project
        =======

        Setup
        -----

        Install it with::

            pip install project
            make

        The files end up like this::

            project/
                __init__.py

        ::

            npm install

        Or with Yarn ::

            yarn install
        """)
    assert [(c.text, c.line_number, c.section) for c in extract(content, "README.rst")] == [
        ("pip install project", 9, "Setup"),
        ("make", 10, "Setup"),
        ("npm install", 19, "Setup"),
        ("yarn install", 23, "Setup"),
    ]


def test_rst_section_levels_follow_the_order_of_adornment_styles():
    content = doc("""
        Project
        #######

        Getting started
        ***************

        On Linux
        ========

        .. code-block:: bash

           sudo apt-get install -y libfoo-dev

        Usage
        *****

        .. code-block:: bash

           project run
        """)
    assert [(c.text, c.section, c.relevance) for c in extract(content, "README.rst")] == [
        ("sudo apt-get install -y libfoo-dev", "On Linux", RELEVANCE_INSTALL_BLOCK),
        ("project run", "Usage", RELEVANCE_OTHER_BLOCK),
    ]


def test_rst_inline_literal_is_inline_code():
    content = "Project\n=======\n\nInstallation\n------------\n\nRun ``pip install project`` to install it.\n"
    assert [(c.text, c.source, c.line_number, c.relevance) for c in extract(content, "README.rst")] == [
        ("pip install project", CommandSource.INLINE_CODE, 7, RELEVANCE_INSTALL_INLINE),
    ]


def test_rst_code_block_nested_in_another_directive():
    content = doc("""
        Project
        =======

        Installation
        ------------

        .. note::

           On Linux:

           .. code-block:: bash

              pip install project

        Done.
        """)
    assert [(c.text, c.line_number, c.section) for c in extract(content, "README.rst")] == [
        ("pip install project", 13, "Installation"),
    ]


@pytest.mark.parametrize("file_path, expected", [
    ("README.rst", ["pip install project"]),
    ("docs/README.RST", ["pip install project"]),
    ("README.md", []),
    (None, []),
])
def test_rst_is_recognized_by_the_file_extension(file_path, expected):
    content = (
        "Project\n=======\n\nInstallation\n------------\n\n"
        ".. code-block:: bash\n\n   pip install project\n"
    )
    assert found(content, file_path) == expected


def test_rst_installation_document_is_an_installation_section_throughout():
    content = "Project\n=======\n\nNotes\n-----\n\n.. code-block:: bash\n\n   pip install project\n"
    assert [(c.text, c.section, c.relevance) for c in extract(content, "INSTALL.rst")] == [
        ("pip install project", "Notes", RELEVANCE_INSTALL_BLOCK),
    ]


# ---------------------------------------------------------------------------
# Line numbers and document order
# ---------------------------------------------------------------------------

def test_line_numbers_are_those_of_each_statements_first_line():
    content = doc(r"""
        # Project

        ## Installation

        ```bash
        # create the environment
        if [ ! -d .venv ]; then
          python3 -m venv .venv
        fi

        cat > .env <<EOF
        DEBUG=1
        EOF
        pip install \
          -r requirements.txt
        make
        ```

        Then run `make check`.

        ```console
        $ project init
        Created ~/.project
        $ project sync
        ```
        """)
    assert [(c.text.split("\n")[0], c.line_number) for c in extract(content)] == [
        ("if [ ! -d .venv ]; then", 7),
        ("cat > .env <<EOF", 11),
        ("pip install \\", 14),
        ("make", 16),
        ("make check", 19),
        ("project init", 22),
        ("project sync", 24),
    ]


def test_commands_come_in_document_order_across_code_blocks_and_inline_code():
    content = doc("""
        # Project

        First install the tools with `pip install tox`.

        ```bash
        tox -e build
        ```

        Then `npm install` the front end and build it:

        ```bash
        npm run build
        ```

        Finally run `make dist`.
        """)
    assert [(c.text, c.source, c.line_number) for c in extract(content)] == [
        ("pip install tox", CommandSource.INLINE_CODE, 3),
        ("tox -e build", CommandSource.CODE_BLOCK, 6),
        ("npm install", CommandSource.INLINE_CODE, 9),
        ("npm run build", CommandSource.CODE_BLOCK, 12),
        ("make dist", CommandSource.INLINE_CODE, 15),
    ]


# ---------------------------------------------------------------------------
# A realistic README, end to end
# ---------------------------------------------------------------------------

REALISTIC_README = doc(r'''
    <p align="center"><img src="docs/logo.png" alt="Acme"></p>
    <h1 align="center">Acme CLI</h1>

    [![Build](https://ci.example.com/acme/badge.svg)](https://ci.example.com/acme)

    Acme syncs your notes. Once it is installed, `acme --help` lists the commands,
    and `pip install acme-plugins` adds the optional plugins.

    ## Table of contents

    - [Prerequisites](#prerequisites)
    - [Installation](#installation)
    - [Usage](#usage)

    ## Prerequisites

    Acme needs Python 3.8 or later and the SSL headers:

    ```
    sudo apt-get update
    sudo apt-get install -y libssl-dev pkg-config
    ```

    On macOS:

    ```bash
    brew install openssl@3
    ```

    ## Installation

    1. Clone the repository:

       ```bash
       git clone https://github.com/acme/acme-cli.git
       cd acme-cli
       ```

    2. Create and activate a virtual environment:

       ```bash
       python3 -m venv .venv
       source .venv/bin/activate
       ```

       On Windows, run this instead:

       ```powershell
       .venv\Scripts\Activate.ps1
       ```

    3. Install Acme with its development extras:

       ```console
       $ pip install -e ".[dev]"
       Obtaining file:///home/me/acme-cli
       Successfully installed acme-cli-0.1.0
       ```

    4. Write a configuration file:

       ```bash
       mkdir -p ~/.config/acme && \
         cat > ~/.config/acme/config.toml <<EOF
       [sync]
       interval = 60
       EOF
       ```

    ### Using Docker

    ```bash
    docker build -t acme .
    ```

    ## Usage

    ```python
    import acme
    acme.sync()
    ```

    Start the web interface with:

    ```bash
    acme serve --port 8000
    ```

    ## Running the tests

    ```bash
    pytest -q
    ```

    ## License

    MIT
    ''')


def test_get_installation_commands_on_a_realistic_readme():
    commands = DocumentationParser().get_installation_commands(REALISTIC_README, "README.md")
    assert [(c.text, c.section, c.line_number) for c in commands] == [
        ("sudo apt-get update", "Prerequisites", 20),
        ("sudo apt-get install -y libssl-dev pkg-config", "Prerequisites", 21),
        ("git clone https://github.com/acme/acme-cli.git", "Installation", 35),
        ("cd acme-cli", "Installation", 36),
        ("python3 -m venv .venv", "Installation", 42),
        ("source .venv/bin/activate", "Installation", 43),
        ('pip install -e ".[dev]"', "Installation", 55),
        ("mkdir -p ~/.config/acme && \\\n  cat > ~/.config/acme/config.toml <<EOF\n"
         "[sync]\ninterval = 60\nEOF", "Installation", 63),
    ]
    assert all(c.source == CommandSource.CODE_BLOCK for c in commands)
    assert all(c.relevance == RELEVANCE_INSTALL_BLOCK and c.skip_reason is None for c in commands)
    assert all(c.file_path == "README.md" for c in commands)


def test_selection_from_the_realistic_readme_keeps_the_steps_it_cannot_run_for_reporting():
    skipped = [(c.text, c.section, c.line_number) for c in selected(REALISTIC_README, "README.md")
               if c.skip_reason]
    assert skipped == [
        ("brew install openssl@3", "Prerequisites", 27),
        ("docker build -t acme .", "Using Docker", 73),
    ]


def test_realistic_readme_usage_examples_and_prose_are_candidates_that_are_not_selected():
    commands = extract(REALISTIC_README, "README.md")
    assert [(c.text, c.source, c.relevance) for c in commands if c.relevance < RELEVANCE_INSTALL_BLOCK] == [
        ("pip install acme-plugins", CommandSource.INLINE_CODE, RELEVANCE_OTHER_INLINE),
        ("acme serve --port 8000", CommandSource.CODE_BLOCK, RELEVANCE_OTHER_BLOCK),
        ("pytest -q", CommandSource.CODE_BLOCK, RELEVANCE_OTHER_BLOCK),
    ]


# ---------------------------------------------------------------------------
# Suspected bugs
# ---------------------------------------------------------------------------

@pytest.mark.xfail(
    strict=True,
    reason="suspected bug: a trailing comment naming env\\Scripts\\activate or $env: makes the "
           "Linux command on its line 'meant for Windows'",
)
@pytest.mark.parametrize("line", [
    pytest.param("source env/bin/activate  # On Windows use `env\\Scripts\\activate`", id="scripts-path"),
    pytest.param("export API_URL=http://localhost:8000  # PowerShell: $env:API_URL = 'http://localhost:8000'",
                 id="powershell-variable"),
])
def test_linux_command_with_a_windows_hint_in_its_comment_is_still_run(line):
    # The first case is how the Django REST framework quickstart writes its activation step.
    content = install_doc("python3 -m venv env\n" + line + "\npip install -r requirements.txt")
    commands = DocumentationParser().get_installation_commands(content, "README.md")
    # Whether the comment is kept in the command's text does not matter here.
    assert [c.text.split("  #")[0] for c in commands] == [
        "python3 -m venv env",
        line.split("  #")[0],
        "pip install -r requirements.txt",
    ]


@pytest.mark.xfail(
    strict=True,
    reason="suspected bug: code blocks inside an HTML comment, which Markdown does not render, are extracted",
)
def test_code_block_inside_an_html_comment_is_not_an_instruction():
    content = doc("""
        # Project

        ## Installation

        <!--
        The instructions for version 0.1:

        ```bash
        pip install project==0.1
        ```
        -->

        ```bash
        pip install project
        ```
        """)
    assert found(content, "README.md") == ["pip install project"]


@pytest.mark.xfail(
    strict=True,
    reason="suspected bug: a code-block directive inside a reStructuredText comment is extracted",
)
def test_rst_code_block_inside_a_comment_is_not_an_instruction():
    content = doc("""
        Project
        =======

        Installation
        ------------

        ..
           .. code-block:: bash

              pip install project==0.1

        .. code-block:: bash

           pip install project
        """)
    assert found(content, "README.rst") == ["pip install project"]

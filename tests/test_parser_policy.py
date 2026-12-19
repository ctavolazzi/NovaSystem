"""
Tests of what NovaSystem does with the commands it finds in documentation.

Finding commands (fences, terminal sessions, sections, reStructuredText) is
tested elsewhere. These tests cover the policy applied to the commands found:
which ones are skipped and why, removal of repeats, skipping the
documentation's own clone of the repository, command types, the Command
record, ordering and priority, and the optional LLM fallback.
"""

import itertools
import json

import pytest

from novasystem.parser import (
    RELEVANCE_INSTALL_BLOCK,
    RELEVANCE_INSTALL_INLINE,
    RELEVANCE_OTHER_BLOCK,
    Command,
    CommandSource,
    CommandType,
    DocumentationParser,
    repository_name_from_url,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def readme(*commands, section="Installation"):
    """A README whose section (an installation section by default) has one bash block of these commands."""
    return (
        "# Widget\n\nA widget for the tests.\n\n"
        "## {}\n\n```bash\n{}\n```\n".format(section, "\n".join(commands))
    )


def found_commands(*texts):
    """The commands the parser finds in a bash block of these statements (one command each)."""
    commands = DocumentationParser().extract_commands(readme(*texts), "README.md")
    assert [cmd.text for cmd in commands] == list(texts), "precondition: one command per statement"
    return commands


def extract_one(text):
    """The command the parser finds for a single statement in a bash block."""
    return found_commands(text)[0]


def texts_of(commands):
    return [cmd.text for cmd in commands]


# Key words of the skip reasons, by kind of reason.
SKIP_KINDS = {
    "windows": "Windows",
    "macos": "macOS",
    "container": "Docker or a virtual machine",
    "desktop": "browser or desktop",
    "long-running": "server or watcher",
}


def skip_kind(reason):
    """The kind of a skip reason (a key of SKIP_KINDS), or None when there is no reason."""
    if reason is None:
        return None
    kinds = [kind for kind, words in SKIP_KINDS.items() if words in reason]
    assert len(kinds) == 1, "unexpected skip reason: {!r}".format(reason)
    return kinds[0]


# Key words of the reasons skip_repository_clone() gives.
CLONE_REASON_KINDS = {
    "clone": "clones the repository",
    "enter": "enters the clone",
    "choose": "chooses where to clone",
}


def clone_kind(reason):
    """The kind of a skip_repository_clone() reason (a key of CLONE_REASON_KINDS), or None."""
    if reason is None:
        return None
    kinds = [kind for kind, words in CLONE_REASON_KINDS.items() if words in reason]
    assert len(kinds) == 1, "unexpected skip reason: {!r}".format(reason)
    return kinds[0]


def suspected_bug(reason, *values, id=None):
    """A parametrize case that fails because of a suspected bug in the source."""
    return pytest.param(*values, marks=pytest.mark.xfail(strict=True, reason=reason), id=id)


WINDOWS_PATH_BUG = (
    "suspected bug: shlex drops the backslashes before the .\\ and C:\\ checks, "
    "so Windows program paths are not recognized"
)
NPX_SERVE_BUG = "suspected bug: `npx serve` (the serve static file server) is not recognized as long-running"
FLASK_APP_BUG = "suspected bug: `flask --app NAME run` is not recognized as `flask run`"
CONTINUATION_BUG = "suspected bug: skip reasons only look at the first line of a multi-line && chain"
LLM_SKIP_BUG = "suspected bug: get_installation_commands returns LLM commands that have a skip_reason"
MID_CHAIN_CLONE_BUG = (
    "suspected bug: a clone of the repository that is not the first step of an && chain is left in it"
)


# ---------------------------------------------------------------------------
# Skip reasons
# ---------------------------------------------------------------------------

SKIPPED_COMMANDS = [
    # Windows
    (r"venv\Scripts\activate", "windows"),
    (r".venv\Scripts\activate.bat", "windows"),
    ('$env:PYTHONPATH = "src"', "windows"),
    ("Setup.EXE /S", "windows"),
    ("build.bat", "windows"),
    ("install.cmd", "windows"),
    ("./install.ps1", "windows"),
    (r"C:\Python39\python.exe -m pip install .", "windows"),
    ("py -m pip install -r requirements.txt", "windows"),
    ("choco install nodejs", "windows"),
    ("winget install Git.Git", "windows"),
    ("scoop install python", "windows"),
    ('setx PATH "%PATH%;C:\\tools"', "windows"),
    ("powershell -ExecutionPolicy Bypass -File install.ps1", "windows"),
    ("pwsh ./build.ps1", "windows"),
    ("cmd /c build", "windows"),
    ("xcopy /E /I config build", "windows"),
    ("del build.log", "windows"),
    suspected_bug(WINDOWS_PATH_BUG, r".\gradlew build", "windows"),
    suspected_bug(WINDOWS_PATH_BUG, r"C:\vcpkg\vcpkg install zlib", "windows"),
    # macOS
    ("brew install cmake", "macos"),
    ("brew services start postgresql", "macos"),
    ("/opt/homebrew/bin/brew bundle", "macos"),
    ("sudo port install cmake", "macos"),
    # Containers and virtual machines
    ("docker build -t widget .", "container"),
    ("docker compose up -d", "container"),
    ("docker-compose up", "container"),
    ("sudo docker run --rm widget", "container"),
    ("podman run --rm widget", "container"),
    ("nerdctl build .", "container"),
    ("vagrant up", "container"),
    ("minikube start", "container"),
    ("kind create cluster", "container"),
    # Browsers and desktop applications
    ("open http://localhost:8000", "desktop"),
    ("xdg-open docs/_build/html/index.html", "desktop"),
    ("code .", "desktop"),
    # Package scripts that serve or watch
    ("npm start", "long-running"),
    ("npm run start", "long-running"),
    ("npm run dev", "long-running"),
    ("npm run dev:server", "long-running"),
    ("npm run watch", "long-running"),
    ("npm run preview", "long-running"),
    ("npm run build -- --watch", "long-running"),
    ("yarn start", "long-running"),
    ("yarn develop", "long-running"),
    ("pnpm run serve", "long-running"),
    ("bun run dev", "long-running"),
    ("npx next dev", "long-running"),
    ("npx webpack serve", "long-running"),
    ("npx vite", "long-running"),
    ("npx http-server -p 8080", "long-running"),
    suspected_bug(NPX_SERVE_BUG, "npx serve -s build", "long-running"),
    # Servers and watchers
    ("uvicorn app.main:app --reload", "long-running"),
    ("gunicorn app:app", "long-running"),
    ("nodemon server.js", "long-running"),
    ("live-server", "long-running"),
    ("redis-server", "long-running"),
    ("python manage.py runserver", "long-running"),
    ("python3.11 manage.py runserver 0.0.0.0:8000", "long-running"),
    ("python -m http.server 8000", "long-running"),
    ("python -m uvicorn app:app", "long-running"),
    ("python3 -m flask run", "long-running"),
    ("flask run --debug", "long-running"),
    suspected_bug(FLASK_APP_BUG, "flask --app hello run --debug", "long-running"),
    ("streamlit run app.py", "long-running"),
    ("jupyter notebook", "long-running"),
    ("jupyter lab", "long-running"),
    ("php artisan serve", "long-running"),
    ("php -S localhost:8000 -t public", "long-running"),
    ("bundle exec jekyll serve", "long-running"),
    ("bundle exec rails server", "long-running"),
    ("vite", "long-running"),
    ("vite preview", "long-running"),
    ("rails s", "long-running"),
    ("cargo watch -x run", "long-running"),
    ("tail -f logs/app.log", "long-running"),
    ("tsc --watch", "long-running"),
    ("sass --watch src/style.scss dist/style.css", "long-running"),
    ("eleventy --serve", "long-running"),
    ("mkdocs serve", "long-running"),
    ("hugo server", "long-running"),
    # Variable assignments and wrappers do not hide the program
    ("PORT=3000 npm start", "long-running"),
    ("env NODE_ENV=development npm run dev", "long-running"),
    ("sudo -u www-data npm start", "long-running"),
]


@pytest.mark.parametrize("command, kind", SKIPPED_COMMANDS)
def test_command_that_cannot_run_in_the_sandbox_is_skipped_for_the_right_reason(command, kind):
    assert skip_kind(extract_one(command).skip_reason) == kind


NOT_SKIPPED_COMMANDS = [
    # Build tools, whose "dev" or "develop" targets are ordinary steps
    "make dev",
    "tox -e dev",
    "conda develop .",
    "cargo build --release",
    "go run ./cmd/tool",
    "go build ./...",
    # Installing a package is not running it, whatever the package is
    "pip install -e .[dev]",
    "pip install uvicorn",
    "pip install docker",
    "npm install --save-dev nodemon",
    "npm ci",
    "yarn install --frozen-lockfile",
    "pnpm install",
    "sudo apt-get install -y build-essential",
    "bundle install",
    "composer install",
    # Scripts that build or test, and end
    "npm run build",
    "npm run build:dev",
    "npm test",
    "npm run lint",
    "vite build",
    "npx vite build",
    "npx prisma generate",
    # Programs that can serve, with subcommands that end
    "python setup.py develop",
    "python -m pip install .",
    "python -m venv .venv",
    "python manage.py migrate",
    "flask db upgrade",
    "php artisan migrate",
    "bundle exec rake db:setup",
    "rails db:migrate",
    "tail -n 50 build.log",
    "git checkout develop",
    # The Unix counterparts of Windows steps, and plain chains
    "source .venv/bin/activate",
    ". venv/bin/activate",
    "./configure && make && sudo make install",
    "mkdir -p build && cd build && cmake .. && make",
    "pip install -r requirements.txt; python setup.py build",
    "git clone https://github.com/acme/docker-tools.git",
    # Here-document bodies and redirection targets are not programs
    "cat > start.sh <<'EOF'\nnpm start\nEOF",
    "echo hello > open",
]


@pytest.mark.parametrize("command", NOT_SKIPPED_COMMANDS)
def test_ordinary_installation_command_is_not_skipped(command):
    assert extract_one(command).skip_reason is None


SKIPPED_CHAINS = [
    ("cd frontend && npm start", "long-running"),
    ("cd app && npm install && npm run dev:watch", "long-running"),
    ("pip install -r requirements.txt && python manage.py runserver", "long-running"),
    ("npm install; npm run dev", "long-running"),
    ("(cd web && yarn dev)", "long-running"),
    ("npm run build > build.log 2>&1 && npm start", "long-running"),
    ("make && docker build -t widget .", "container"),
    (r"python -m venv venv && venv\Scripts\activate", "windows"),
    ("xcode-select --install && brew install cmake", "macos"),
    ("./configure && make && open build/index.html", "desktop"),
    suspected_bug(CONTINUATION_BUG, "pip install -r requirements.txt && \\\n    python manage.py runserver",
                  "long-running", id="backslash-continued-chain"),
    suspected_bug(CONTINUATION_BUG, "npm install &&\nnpm start", "long-running", id="chain-continued-after-&&"),
]


@pytest.mark.parametrize("command, kind", SKIPPED_CHAINS)
def test_step_that_cannot_run_anywhere_in_a_chain_skips_the_command(command, kind):
    assert skip_kind(extract_one(command).skip_reason) == kind


def test_get_installation_commands_leaves_out_commands_that_cannot_run():
    content = readme("pip install -r requirements.txt", "brew install libwidget", "npm start", "make")
    parser = DocumentationParser()

    # The selection keeps them, with their reasons, so that they can be reported ...
    selected = parser.select_installation_commands(parser.extract_commands(content, "README.md"))
    assert [(cmd.text, skip_kind(cmd.skip_reason)) for cmd in selected] == [
        ("pip install -r requirements.txt", None),
        ("brew install libwidget", "macos"),
        ("npm start", "long-running"),
        ("make", None),
    ]
    # ... and the commands to run leave them out.
    assert texts_of(parser.get_installation_commands(content, "README.md")) == [
        "pip install -r requirements.txt",
        "make",
    ]


def test_inline_commands_get_skip_reasons_too():
    content = "# Widget\n\n## Installation\n\nOn macOS run `brew install libwidget`, then `pip install widget`.\n"
    parser = DocumentationParser()

    found = parser.extract_commands(content, "README.md")
    assert [(cmd.text, cmd.source, skip_kind(cmd.skip_reason)) for cmd in found] == [
        ("brew install libwidget", CommandSource.INLINE_CODE, "macos"),
        ("pip install widget", CommandSource.INLINE_CODE, None),
    ]
    assert texts_of(parser.get_installation_commands(content, "README.md")) == ["pip install widget"]


def test_skipped_installation_steps_do_not_let_usage_examples_take_their_place():
    content = (
        "# Widget\n\n## Installation\n\n```bash\nbrew install widget\n```\n\n"
        "## Usage\n\n```bash\nwidget --help\n```\n"
    )
    parser = DocumentationParser()

    selected = parser.select_installation_commands(parser.extract_commands(content, "README.md"))
    assert [(cmd.text, skip_kind(cmd.skip_reason)) for cmd in selected] == [("brew install widget", "macos")]
    assert parser.get_installation_commands(content, "README.md") == []


# ---------------------------------------------------------------------------
# Removing repeats
# ---------------------------------------------------------------------------

def numbered_commands(*texts):
    """Commands whose line numbers tell them apart: the first is on line 1."""
    return [Command(text, CommandSource.CODE_BLOCK, line_number=index + 1) for index, text in enumerate(texts)]


def kept_lines(*texts):
    """Line numbers of the commands deduplicate_commands() keeps."""
    return [cmd.line_number for cmd in DocumentationParser().deduplicate_commands(numbered_commands(*texts))]


@pytest.mark.parametrize("texts, expected", [
    (["pip install -r requirements.txt", "npm install", "pip install -r requirements.txt"], [1, 2]),
    (["make", "make", "make"], [1]),
    (["npm ci", "make", "npm ci", "make", "pytest"], [1, 2, 5]),
    # "cd" as an argument does not change directory
    (["echo cd", "echo cd"], [1]),
])
def test_repeated_commands_are_removed_keeping_the_first(texts, expected):
    assert kept_lines(*texts) == expected


@pytest.mark.parametrize("repeat", [
    "pip  install   -r requirements.txt",
    "pip install\t-r requirements.txt",
    "  pip install -r requirements.txt\n",
])
def test_repeats_are_recognized_whatever_the_whitespace(repeat):
    assert kept_lines("pip install -r requirements.txt", repeat) == [1]


@pytest.mark.parametrize("texts", [
    ["cd app", "cd app"],
    ["cd app && npm install", "cd app && npm install"],
    ["pushd build", "pushd build"],
    ["popd", "popd"],
])
def test_commands_that_change_directory_are_never_removed(texts):
    assert kept_lines(*texts) == [1, 2]


@pytest.mark.parametrize("texts", [
    ["cd backend", "npm install", "cd ../frontend", "npm install"],
    ["npm install", "cd docs", "npm install"],
    ["make", "pushd build", "make", "popd", "make"],
    ["npm install", "npm run build && cd ..", "npm install"],
])
def test_a_command_repeated_after_a_change_of_directory_is_kept(texts):
    assert kept_lines(*texts) == list(range(1, len(texts) + 1))


def test_repeats_after_a_change_of_directory_are_removed_again():
    assert kept_lines("cd docs", "make html", "make html") == [1, 2]


def test_earlier_name_of_deduplicate_commands_still_works():
    commands = numbered_commands("make", "make", "cd src", "make")
    assert [cmd.line_number for cmd in DocumentationParser()._deduplicate_commands(commands)] == [1, 3, 4]


# ---------------------------------------------------------------------------
# Skipping the documentation's clone of the repository
# ---------------------------------------------------------------------------

URL = "https://github.com/acme/widget.git"
OTHER = "https://github.com/acme/other.git"

CLONE_CASES = [
    pytest.param(
        ["git clone " + URL, "cd widget", "pip install -e ."], ["widget"],
        [("git clone " + URL, "clone"), ("cd widget", "enter"), ("pip install -e .", None)],
        id="clone-and-cd-into-it-are-skipped"),
    pytest.param(
        ["git clone " + URL, "cd widget/backend", "pip install -e ."], ["widget"],
        [("git clone " + URL, "clone"), ("cd backend", None), ("pip install -e .", None)],
        id="cd-into-a-subdirectory-of-the-clone-becomes-relative"),
    pytest.param(
        ["git clone " + URL, 'cd "widget/user docs"', "make html"], ["widget"],
        [("git clone " + URL, "clone"), ("cd 'user docs'", None), ("make html", None)],
        id="relative-subdirectory-is-quoted"),
    pytest.param(
        ["mkdir -p ~/src", "cd ~/src", "git clone " + URL, "cd widget", "make"], ["widget"],
        [("mkdir -p ~/src", None), ("cd ~/src", "choose"), ("git clone " + URL, "clone"),
         ("cd widget", "enter"), ("make", None)],
        id="cd-choosing-where-to-clone-is-skipped"),
    pytest.param(
        ["git clone {} && cd widget && pip install -r requirements.txt && python setup.py install".format(URL)],
        ["widget"],
        [("pip install -r requirements.txt && python setup.py install", None)],
        id="chain-of-clone-cd-and-more-keeps-the-rest"),
    pytest.param(
        ["git clone {} && cd widget/src && make".format(URL)], ["widget"],
        [("cd src && make", None)],
        id="chain-entering-a-subdirectory-of-the-clone"),
    pytest.param(
        ["git clone {} && cd widget".format(URL), "make"], ["widget"],
        [("git clone {} && cd widget".format(URL), "clone"), ("make", None)],
        id="chain-of-only-clone-and-cd-is-skipped"),
    pytest.param(
        ["git clone " + URL, "cd widget && pip install ."], ["widget"],
        [("git clone " + URL, "clone"), ("pip install .", None)],
        id="cd-chained-to-the-next-step-is-removed"),
    pytest.param(
        ["git clone " + URL, "cd widget/frontend && npm install"], ["widget"],
        [("git clone " + URL, "clone"), ("cd frontend && npm install", None)],
        id="cd-into-subdirectory-chained-to-the-next-step"),
    # An explicit target directory
    pytest.param(
        ["git clone {} widget-src".format(URL), "cd widget-src", "make"], ["widget"],
        [("git clone {} widget-src".format(URL), "clone"), ("cd widget-src", "enter"), ("make", None)],
        id="explicit-target-directory"),
    pytest.param(
        ["git clone {} widget-src".format(URL), "cd widget", "make"], ["widget"],
        [("git clone {} widget-src".format(URL), "clone"), ("cd widget", None), ("make", None)],
        id="explicit-target-makes-cd-to-the-url-name-another-directory"),
    pytest.param(
        ["git clone {} widget-src && cd widget-src && make".format(URL)], ["widget"],
        [("make", None)],
        id="explicit-target-in-a-chain"),
    pytest.param(
        ["git clone {} build/widget".format(URL), "cd build/widget/src", "make"], ["widget"],
        [("git clone {} build/widget".format(URL), "clone"), ("cd src", None), ("make", None)],
        id="explicit-nested-target-and-subdirectory"),
    # Clone options, quoting and spelling of the directory
    pytest.param(
        ["git clone --depth 1 -b main --recurse-submodules " + URL, "cd widget"], ["widget"],
        [("git clone --depth 1 -b main --recurse-submodules " + URL, "clone"), ("cd widget", "enter")],
        id="clone-options"),
    pytest.param(
        ['git clone "{}"'.format(URL), "cd ./widget/"], ["widget"],
        [('git clone "{}"'.format(URL), "clone"), ("cd ./widget/", "enter")],
        id="quoted-url-and-dotted-cd"),
    # Other forms of the URL
    pytest.param(
        ["git clone git@github.com:acme/widget.git", "cd widget"], ["widget"],
        [("git clone git@github.com:acme/widget.git", "clone"), ("cd widget", "enter")],
        id="scp-like-url"),
    pytest.param(
        ["git clone ssh://git@github.com:2222/acme/widget.git", "cd widget"], ["widget"],
        [("git clone ssh://git@github.com:2222/acme/widget.git", "clone"), ("cd widget", "enter")],
        id="ssh-url"),
    pytest.param(
        ["git clone https://github.com/acme/widget", "cd widget"], ["widget"],
        [("git clone https://github.com/acme/widget", "clone"), ("cd widget", "enter")],
        id="url-without-dot-git"),
    pytest.param(
        ["git clone https://gitlab.com/acme/tools/widget.git/", "cd widget"], ["widget"],
        [("git clone https://gitlab.com/acme/tools/widget.git/", "clone"), ("cd widget", "enter")],
        id="url-with-subgroups-and-trailing-slash"),
    # Names are compared without regard to case
    pytest.param(
        ["git clone https://github.com/acme/Widget.git", "cd Widget"], ["widget"],
        [("git clone https://github.com/acme/Widget.git", "clone"), ("cd Widget", "enter")],
        id="url-name-in-another-case"),
    pytest.param(
        ["git clone " + URL, "cd widget"], ["WIDGET"],
        [("git clone " + URL, "clone"), ("cd widget", "enter")],
        id="given-name-in-another-case"),
    pytest.param(
        ["git clone " + URL, "cd widget"], ["widget-local-copy", "Widget"],
        [("git clone " + URL, "clone"), ("cd widget", "enter")],
        id="any-of-several-names"),
    # Clones of other repositories
    pytest.param(
        ["cd /opt", "git clone " + OTHER, "cd other", "make"], ["widget"],
        [("cd /opt", None), ("git clone " + OTHER, None), ("cd other", None), ("make", None)],
        id="clone-of-another-repository-is-untouched"),
    pytest.param(
        ["git clone " + URL, "cd widget", "git clone " + OTHER, "cd other", "make"], ["widget"],
        [("git clone " + URL, "clone"), ("cd widget", "enter"), ("git clone " + OTHER, None),
         ("cd other", None), ("make", None)],
        id="dependency-cloned-after-the-repository-is-untouched"),
    pytest.param(
        ["git clone {} && cd other && make".format(OTHER)], ["widget"],
        [("git clone {} && cd other && make".format(OTHER), None)],
        id="chain-cloning-another-repository-is-untouched"),
    # Directory changes that are not part of the clone
    pytest.param(
        ["git clone " + URL, "pip install -U pip", "cd widget"], ["widget"],
        [("git clone " + URL, "clone"), ("pip install -U pip", None), ("cd widget", None)],
        id="cd-not-right-after-the-clone-is-kept"),
    pytest.param(
        ["git clone " + URL, "cd docs"], ["widget"],
        [("git clone " + URL, "clone"), ("cd docs", None)],
        id="cd-elsewhere-right-after-the-clone-is-kept"),
    pytest.param(
        ["git clone " + URL, "cd widget", "cd src"], ["widget"],
        [("git clone " + URL, "clone"), ("cd widget", "enter"), ("cd src", None)],
        id="only-the-first-cd-enters-the-clone"),
    pytest.param(
        ["mkdir -p ~/src && cd ~/src", "git clone " + URL, "cd widget"], ["widget"],
        [("mkdir -p ~/src && cd ~/src", None), ("git clone " + URL, "clone"), ("cd widget", "enter")],
        id="cd-in-a-chain-before-the-clone-is-kept"),
]


@pytest.mark.parametrize("texts, names, expected", CLONE_CASES)
def test_skip_repository_clone_skips_or_rewrites_only_the_steps_that_fetch_the_repository(texts, names, expected):
    result = DocumentationParser().skip_repository_clone(found_commands(*texts), names)
    assert [(cmd.text, clone_kind(cmd.skip_reason)) for cmd in result] == expected


@pytest.mark.xfail(strict=True, reason=MID_CHAIN_CLONE_BUG)
def test_clone_of_the_repository_later_in_a_chain_is_removed_from_it():
    commands = found_commands(
        "sudo apt-get install -y libssl-dev && git clone {} && cd widget && make".format(URL)
    )
    result = DocumentationParser().skip_repository_clone(commands, ["widget"])
    assert [(cmd.text, cmd.skip_reason) for cmd in result] == [("sudo apt-get install -y libssl-dev && make", None)]


@pytest.mark.parametrize("names", [[], [""], set()])
def test_without_repository_names_nothing_is_skipped(names):
    commands = found_commands("git clone " + URL, "cd widget", "make")
    result = DocumentationParser().skip_repository_clone(commands, names)
    assert [(cmd.text, cmd.skip_reason) for cmd in result] == [(cmd.text, None) for cmd in commands]


def test_repository_names_can_be_any_iterable():
    commands = found_commands("git clone " + URL, "cd widget")
    result = DocumentationParser().skip_repository_clone(commands, (name for name in ["widget"]))
    assert [clone_kind(cmd.skip_reason) for cmd in result] == ["clone", "enter"]


def test_rewritten_command_keeps_its_place_and_gets_the_type_of_its_new_text():
    original = extract_one("git clone {} && cd widget && pip install -e .".format(URL))
    assert original.command_type == CommandType.SHELL   # precondition: the rewrite changes the type

    result = DocumentationParser().skip_repository_clone([original], ["widget"])

    assert len(result) == 1
    rewritten = result[0]
    assert (rewritten.text, rewritten.skip_reason, rewritten.command_type) == (
        "pip install -e .", None, CommandType.PYTHON)
    for field in ("source", "line_number", "file_path", "section", "relevance", "context"):
        assert getattr(rewritten, field) == getattr(original, field), field


@pytest.mark.parametrize("texts", [
    ["cd ~/src", "git clone " + URL, "cd widget/src && make"],
    ["git clone {} && cd widget && make".format(URL)],
])
def test_skip_repository_clone_does_not_change_the_commands_it_is_given(texts):
    commands = found_commands(*texts)
    before = [cmd.to_dict() for cmd in commands]

    result = DocumentationParser().skip_repository_clone(commands, ["widget"])

    assert [cmd.to_dict() for cmd in result] != before, "precondition: some commands are skipped or rewritten"
    assert [cmd.to_dict() for cmd in commands] == before


def test_commands_skipped_for_other_reasons_keep_their_reason():
    commands = found_commands("brew install git", "git clone " + URL, "cd widget")
    result = DocumentationParser().skip_repository_clone(commands, ["widget"])

    assert skip_kind(result[0].skip_reason) == "macos"
    assert result[0].text == "brew install git"
    assert [clone_kind(cmd.skip_reason) for cmd in result[1:]] == ["clone", "enter"]


def test_clone_steps_of_a_readme_are_skipped_after_selection():
    content = readme(
        "git clone https://github.com/acme/widget.git",
        "cd widget",
        "python3 -m venv .venv",
        "pip install -e .",
    )
    parser = DocumentationParser()

    commands = parser.skip_repository_clone(
        parser.select_installation_commands(parser.extract_commands(content, "README.md")), {"widget"}
    )

    assert [(cmd.text, clone_kind(cmd.skip_reason)) for cmd in commands] == [
        ("git clone https://github.com/acme/widget.git", "clone"),
        ("cd widget", "enter"),
        ("python3 -m venv .venv", None),
        ("pip install -e .", None),
    ]


@pytest.mark.parametrize("url, name", [
    ("https://github.com/acme/widget.git", "widget"),
    ("https://github.com/acme/widget", "widget"),
    ("https://github.com/acme/widget/", "widget"),
    ("https://github.com/acme/widget.git/", "widget"),
    ("  https://github.com/acme/widget.git\n", "widget"),
    ("https://user:token@github.com/acme/widget.git", "widget"),
    ("https://gitlab.com/acme/tools/widget.git", "widget"),
    ("http://git.example.org/widget.git", "widget"),
    ("git://git.example.org/widget.git", "widget"),
    ("ssh://git@github.com/acme/widget.git", "widget"),
    ("ssh://git@github.com:2222/acme/widget.git", "widget"),
    ("git@github.com:acme/widget.git", "widget"),
    ("git@github.com:acme/widget", "widget"),
    ("git@example.org:widget.git", "widget"),
    ("file:///srv/git/widget.git", "widget"),
    ("/home/me/src/widget", "widget"),
    (r"C:\src\widget", "widget"),
    ("https://github.com/acme/widget.js.git", "widget.js"),
    ("https://github.com/acme/my-widget_2", "my-widget_2"),
])
def test_repository_name_from_url(url, name):
    assert repository_name_from_url(url) == name


# ---------------------------------------------------------------------------
# Command types
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command, expected_type", [
    ("pip install -r requirements.txt", CommandType.PYTHON),
    ("pip3.11 install widget", CommandType.PYTHON),
    ("python3.12 -m venv .venv", CommandType.PYTHON),
    ("/usr/bin/python3 setup.py install", CommandType.PYTHON),
    (".venv/bin/pip install -e .", CommandType.PYTHON),
    ("sudo -H pip3 install widget", CommandType.PYTHON),
    ("env CC=clang python setup.py build_ext", CommandType.PYTHON),
    ("poetry install", CommandType.PYTHON),
    ("uv sync", CommandType.PYTHON),
    ("conda env create -f environment.yml", CommandType.PYTHON),
    ("tox -e py311", CommandType.PYTHON),
    ("npm install", CommandType.JAVASCRIPT),
    ("NODE_ENV=production npm run build", CommandType.JAVASCRIPT),
    ("yarn", CommandType.JAVASCRIPT),
    ("pnpm i", CommandType.JAVASCRIPT),
    ("npx prisma generate", CommandType.JAVASCRIPT),
    ("node scripts/build.js", CommandType.JAVASCRIPT),
    ("deno task build", CommandType.JAVASCRIPT),
    ("docker build -t widget .", CommandType.DOCKER),
    ("sudo docker-compose up -d", CommandType.DOCKER),
    ("podman build .", CommandType.DOCKER),
    ("make", CommandType.SHELL),
    ("cargo build --release", CommandType.SHELL),
    ("./configure --prefix=/usr/local", CommandType.SHELL),
    ("git submodule update --init", CommandType.SHELL),
    ("time make -j4", CommandType.SHELL),
])
def test_command_type_is_detected_from_the_program_that_runs(command, expected_type):
    assert extract_one(command).command_type == expected_type


# ---------------------------------------------------------------------------
# The Command record
# ---------------------------------------------------------------------------

def test_command_round_trips_through_a_dict_and_json_with_every_field():
    original = Command(
        text="brew install widget",
        source=CommandSource.INLINE_CODE,
        command_type=CommandType.SHELL,
        context="On macOS, run",
        line_number=42,
        file_path="docs/INSTALL.md",
        priority=77,
        section="From source",
        relevance=RELEVANCE_INSTALL_INLINE,
        skip_reason="meant for macOS",
    )

    data = json.loads(json.dumps(original.to_dict()))
    assert data == {
        "text": "brew install widget",
        "source": "inline_code",
        "command_type": "shell",
        "context": "On macOS, run",
        "line_number": 42,
        "file_path": "docs/INSTALL.md",
        "priority": 77,
        "section": "From source",
        "relevance": RELEVANCE_INSTALL_INLINE,
        "skip_reason": "meant for macOS",
    }
    assert vars(Command.from_dict(data)) == vars(original)


def test_command_round_trips_with_every_source_and_type():
    for source, command_type in itertools.product(CommandSource, CommandType):
        original = Command("make", source, command_type=command_type)
        restored = Command.from_dict(json.loads(json.dumps(original.to_dict())))
        assert (restored.source, restored.command_type) == (source, command_type)


def test_from_dict_gives_defaults_for_fields_a_record_does_not_have():
    command = Command.from_dict({"text": "make", "source": "code_block", "command_type": "shell"})

    assert (command.text, command.source, command.command_type) == (
        "make", CommandSource.CODE_BLOCK, CommandType.SHELL)
    assert command.context == ""
    assert command.line_number is None
    assert command.file_path is None
    assert command.priority == 50
    assert command.section is None
    assert command.relevance == RELEVANCE_OTHER_BLOCK
    assert command.skip_reason is None


def test_copy_with_text_changes_only_the_text_and_the_type():
    original = Command(
        "cd widget && pip install .",
        CommandSource.CODE_BLOCK,
        command_type=CommandType.SHELL,
        context="Then install it",
        line_number=12,
        file_path="README.md",
        priority=70,
        section="Installation",
        relevance=RELEVANCE_INSTALL_BLOCK,
    )
    before = original.to_dict()

    copy = original.copy_with_text("pip install .")

    assert copy is not original
    assert original.to_dict() == before
    assert copy.to_dict() == dict(before, text="pip install .", command_type="python")


@pytest.mark.parametrize("text, expected_type", [
    ("npm ci", CommandType.JAVASCRIPT),
    ("docker build .", CommandType.DOCKER),
    ("make", CommandType.SHELL),
    ("python3 -m pip install .", CommandType.PYTHON),
])
def test_copy_with_text_detects_the_type_of_the_new_text(text, expected_type):
    original = Command("cd widget", CommandSource.CODE_BLOCK, command_type=CommandType.UNKNOWN)
    assert original.copy_with_text(text).command_type == expected_type


# ---------------------------------------------------------------------------
# Order and priority
# ---------------------------------------------------------------------------

def test_prioritize_commands_keeps_documentation_order_whatever_the_priorities():
    commands = [
        Command("git clone " + URL, CommandSource.CODE_BLOCK, priority=20),
        Command("cd widget", CommandSource.CODE_BLOCK, priority=5),
        Command("python3 -m venv .venv", CommandSource.CODE_BLOCK, priority=95),
        Command("pip install -r requirements.txt", CommandSource.CODE_BLOCK, priority=100),
        Command("make test", CommandSource.CODE_BLOCK, priority=1),
    ]

    result = DocumentationParser().prioritize_commands(commands)

    assert len(result) == len(commands)
    assert all(got is expected for got, expected in zip(result, commands))


def test_installation_commands_keep_document_order_when_priorities_differ():
    steps = [
        "git clone " + URL,
        "cd widget",
        "python3 -m venv .venv",
        "source .venv/bin/activate",
        "pip install -r requirements.txt",
        "make test",
    ]

    commands = DocumentationParser().get_installation_commands(readme(*steps), "README.md")

    assert texts_of(commands) == steps
    priorities = [cmd.priority for cmd in commands]
    assert priorities != sorted(priorities, reverse=True), "precondition: ordering by priority would reorder"


@pytest.mark.parametrize("command, context", [
    ("", ""),
    ("ls", ""),
    ("pytest tests --check --lint", ""),
    ("make test check lint tests", "Run the tests: test, check, lint"),
    ("pip install setup build init configure config settings npm yarn cargo",
     "Install, set up, getting started, prerequisites and requirements"),
    ("sudo apt-get install -y build-essential", "Prerequisites: install the requirements to set up"),
    ("x" * 5000, "y" * 5000),
    ("pip install widget-\u00fcnic\u00f8de", "Installation: \u00abpr\u00e9requis\u00bb"),
])
def test_priority_is_an_integer_from_1_to_100(command, context):
    priority = DocumentationParser()._calculate_command_priority(command, context)
    assert isinstance(priority, int)
    assert 1 <= priority <= 100


def test_priority_is_capped_at_100():
    priority = DocumentationParser()._calculate_command_priority(
        "pip install setup build init configure", "Install: getting started, set up, prerequisites, requirements"
    )
    assert priority == 100


def test_installation_commands_get_a_higher_priority_than_other_and_test_commands():
    priority = DocumentationParser()._calculate_command_priority
    assert priority("pip install -r requirements.txt", "") > priority("ls -la", "") > priority("make test", "")


# ---------------------------------------------------------------------------
# The LLM fallback
# ---------------------------------------------------------------------------

class FakeLLM:
    """Stands in for an LLM client: records the prompts and answers with a fixed response."""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.prompts = []

    def extract_commands(self, prompt):
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.response


def llm_answer(*items):
    """An LLM response: a JSON array of command objects, with some chatter around it."""
    return "Here are the installation commands:\n" + json.dumps(list(items), indent=2) + "\nHope this helps!"


DOC_STEPS = ["pip install -r requirements.txt", "make", "make install", "python -m pytest"]


@pytest.mark.parametrize("found, consulted", [(0, True), (1, True), (2, True), (3, False), (4, False)])
def test_llm_is_consulted_only_when_fewer_than_three_commands_were_found(found, consulted):
    client = FakeLLM(llm_answer({"command": "pip install widget-extras", "type": "python"}))
    steps = DOC_STEPS[:found]

    commands = DocumentationParser(llm_client=client).get_installation_commands(readme(*steps), "README.md")

    assert len(client.prompts) == (1 if consulted else 0)
    assert texts_of(commands) == steps + (["pip install widget-extras"] if consulted else [])


def test_llm_commands_come_after_the_documentation_commands_without_repeats():
    client = FakeLLM(llm_answer(
        {"command": "pip  install -r requirements.txt", "type": "python"},
        {"command": "make", "type": "shell"},
        {"command": "make", "type": "shell"},
    ))

    commands = DocumentationParser(llm_client=client).get_installation_commands(
        readme("pip install -r requirements.txt"), "README.md"
    )

    assert [(cmd.text, cmd.source) for cmd in commands] == [
        ("pip install -r requirements.txt", CommandSource.CODE_BLOCK),
        ("make", CommandSource.LLM_EXTRACTED),
    ]


def test_llm_command_records_what_the_response_says():
    client = FakeLLM(llm_answer({
        "command": "pip install widget[extras]",
        "type": "python",
        "priority": 77,
        "context": "Installs the optional extras",
    }))

    commands = DocumentationParser(llm_client=client).get_installation_commands("# Widget\n", "docs/INSTALL.md")

    assert len(commands) == 1
    command = commands[0]
    assert command.text == "pip install widget[extras]"
    assert command.source == CommandSource.LLM_EXTRACTED
    assert command.command_type == CommandType.PYTHON
    assert command.priority == 77
    assert command.context == "Installs the optional extras"
    assert command.file_path == "docs/INSTALL.md"
    assert command.skip_reason is None


@pytest.mark.parametrize("item, expected_type, expected_priority", [
    ({"type": "shell"}, CommandType.SHELL, 50),
    ({"type": "python"}, CommandType.PYTHON, 50),
    ({"type": "javascript"}, CommandType.JAVASCRIPT, 50),
    ({"type": "docker"}, CommandType.DOCKER, 50),
    ({"type": "Python", "priority": 90}, CommandType.PYTHON, 90),
    ({"type": "ruby"}, CommandType.UNKNOWN, 50),
    ({}, CommandType.SHELL, 50),
])
def test_llm_command_type_and_priority_default_sensibly(item, expected_type, expected_priority):
    client = FakeLLM(llm_answer(dict(item, command="make widget")))

    commands = DocumentationParser(llm_client=client).get_installation_commands("# Widget\n", "README.md")

    assert [(cmd.text, cmd.command_type, cmd.priority) for cmd in commands] == [
        ("make widget", expected_type, expected_priority)
    ]


@pytest.mark.parametrize("response", [
    "I could not find any installation commands.",
    "[not valid json]",
    '[{"command": "make"',
    '{"command": "make"}',
    '["make"]',
    "[]",
    "",
    None,
])
def test_malformed_llm_response_adds_no_commands(response):
    client = FakeLLM(response)

    commands = DocumentationParser(llm_client=client).get_installation_commands(
        readme("pip install -r requirements.txt"), "README.md"
    )

    assert len(client.prompts) == 1
    assert [(cmd.text, cmd.source) for cmd in commands] == [
        ("pip install -r requirements.txt", CommandSource.CODE_BLOCK)
    ]


def test_llm_items_without_a_command_are_ignored():
    client = FakeLLM(llm_answer({"type": "shell", "context": "no command here"}, {"command": "make"}))

    commands = DocumentationParser(llm_client=client).get_installation_commands("# Widget\n", "README.md")

    assert texts_of(commands) == ["make"]


@pytest.mark.parametrize("error", [
    RuntimeError("service unavailable"),
    TimeoutError("timed out"),
    ConnectionError("no network"),
    KeyError("api_key"),
])
def test_llm_client_errors_are_tolerated(error):
    client = FakeLLM(error=error)

    commands = DocumentationParser(llm_client=client).get_installation_commands(
        readme("pip install -r requirements.txt"), "README.md"
    )

    assert len(client.prompts) == 1
    assert texts_of(commands) == ["pip install -r requirements.txt"]


def test_llm_prompt_contains_the_documentation():
    client = FakeLLM("[]")
    content = "# Widget\n\nWidget needs libfrobnicate 2.3 or later; install it from your package manager.\n"

    DocumentationParser(llm_client=client).get_installation_commands(content, "README.md")

    assert len(client.prompts) == 1
    assert "Widget needs libfrobnicate 2.3 or later" in client.prompts[0]


@pytest.mark.xfail(strict=True, reason=LLM_SKIP_BUG)
def test_llm_commands_that_cannot_run_in_the_sandbox_are_left_out():
    client = FakeLLM(llm_answer(
        {"command": "brew install libwidget", "type": "shell"},
        {"command": "docker build -t widget .", "type": "docker"},
        {"command": "npm start", "type": "javascript"},
        {"command": "make", "type": "shell"},
    ))

    commands = DocumentationParser(llm_client=client).get_installation_commands(
        readme("pip install -r requirements.txt"), "README.md"
    )

    assert texts_of(commands) == ["pip install -r requirements.txt", "make"]

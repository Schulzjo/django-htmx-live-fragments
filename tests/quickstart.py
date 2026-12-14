"""Runs the README's quick start, unchanged, against a built wheel in a fresh project.

`python tests/quickstart.py wheel <whl>` checks the wheel holds the JS asset and `py.typed`.
`python tests/quickstart.py run <whl>` installs it with the README's extras into a fresh
venv, applies every quick-start block to a fresh `startproject` with the app the README
assumes (`chat`: its models, `rooms_for`, a page), and serves it under uvicorn: the page
renders the fragment, the installed `client.js` is the repository's and is served, and a
`post_message()` from another process reaches an open stream through the README's bus,
after which the refresh view shows the message. The bus the README names must be running
(docs/spec/acceptance.md#packaging-and-documentation).

CI's package job runs both on the wheel it builds, and the release-candidate workflow on
the wheel it downloads back from TestPyPI. Standard library only: it runs before anything
but the wheel is installed.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
CLIENT_JS = "django_live_fragments/static/live_fragments/client.js"
PY_TYPED = "django_live_fragments/py.typed"

SECTION = "## Quick start"
PROJECT = "mysite"
APP = "chat"
# The README names settings.py and urls.py, which `startproject` puts in the project package.
PROJECT_FILES = {"settings.py": f"{PROJECT}/settings.py", "urls.py": f"{PROJECT}/urls.py"}
# The block that shows the base template has no file name: it becomes the page's template.
PAGE_TEMPLATE = f"{APP}/templates/{APP}/rooms.html"
PYTHON_HEADER = re.compile(r"^# (?P<path>[\w./-]+\.py)$")
TEMPLATE_HEADER = re.compile(r"^\{# (?P<path>[\w./-]+\.html) #\}$")
INSTALL = re.compile(r'^pip install "(?P<name>[\w.-]+)\[(?P<extras>[\w,-]+)\]"(?:\s+#.*)?$')
ELIDED = re.compile(r"^(?P<indent>[ \t]*)(?P<name>\w+) = \[(?P<gap>\s*)\.\.\.,", re.MULTILINE)
BUS_URL = re.compile(r'"BACKEND_URL": "(?P<url>[^"]+)"')

FRAGMENT = "chat.messages"
MESSAGE = "ada: hello from another process"
# Long enough for a loaded CI runner; each step takes well under a second.
TIMEOUT = 30.0

# The app the README assumes the reader has: its models, `rooms_for` and a page.
OWN_CODE = {
    f"{APP}/models.py": """\
from django.db import models


class Room(models.Model):
    name = models.CharField(max_length=50)


class Message(models.Model):
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="messages")
    author = models.CharField(max_length=50)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
""",
    f"{APP}/selectors.py": """\
from .models import Room


def rooms_for(user):
    return Room.objects.all()
""",
    f"{APP}/views.py": """\
from django.shortcuts import render

from .models import Room


def rooms(request):
    return render(request, "chat/rooms.html", {"rooms": Room.objects.all()})
""",
    f"{APP}/static/htmx.min.js": "// The reader's own copy of htmx; nothing here runs it.\n",
}
OWN_HTMX = f"{APP}/static/htmx.min.js"
OWN_SETTINGS = 'INSTALLED_APPS = [*INSTALLED_APPS, "chat"]\n'
OWN_URLS = """\
from django.contrib.staticfiles.urls import staticfiles_urlpatterns

from chat.views import rooms

urlpatterns = [*urlpatterns, path("", rooms), *staticfiles_urlpatterns()]
"""


class QuickStartError(Exception):
    """The README, the wheel or the running project isn't what the quick start promises."""


@dataclass(frozen=True)
class Block:
    lang: str
    text: str


@dataclass(frozen=True)
class Placement:
    path: str
    text: str


def quick_start_blocks(readme: str) -> list[Block]:
    """The fenced blocks of the README's quick start, in order."""
    blocks: list[Block] = []
    inside = False
    fence: tuple[str, list[str]] | None = None
    for line in readme.splitlines():
        if fence is not None:
            if line.startswith("```"):
                blocks.append(Block(fence[0], "\n".join(fence[1])))
                fence = None
            else:
                fence[1].append(line)
        elif line == SECTION:
            inside = True
        elif inside and line.startswith("## "):
            break
        elif inside and line.startswith("```"):
            fence = (line.removeprefix("```").strip(), [])
    if not blocks:
        msg = f"README.md has no code blocks under {SECTION!r}"
        raise QuickStartError(msg)
    return blocks


def install_requirement(blocks: list[Block]) -> tuple[str, list[str]]:
    """The project and extras of the quick start's `pip install` line."""
    name = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]
    for block in blocks:
        if block.lang == "bash":
            for line in block.text.splitlines():
                found = INSTALL.match(line.strip())
                if found and found["name"] == name:
                    return found["name"], found["extras"].split(",")
    msg = f'the quick start has no `pip install "{name}[<extra>]"` line'
    raise QuickStartError(msg)


def placements(blocks: list[Block]) -> list[Placement]:
    """Each quick-start block, or each file of one, with the project path it goes in."""
    placed: list[Placement] = []
    for block in blocks:
        if block.lang == "bash":
            continue
        if block.lang == "python":
            placed += _python_files(block.text)
        elif block.lang == "django":
            first = block.text.splitlines()[0] if block.text else ""
            header = TEMPLATE_HEADER.match(first)
            path = header["path"] if header else PAGE_TEMPLATE
            if any(placement.path == path for placement in placed):
                msg = f"a second template block for {path}: no file to place it in"
                raise QuickStartError(msg)
            placed.append(Placement(path, block.text))
        else:
            msg = f"a ```{block.lang} block in the quick start has no file to place it in"
            raise QuickStartError(msg)
    return placed


def _python_files(text: str) -> list[Placement]:
    files: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        header = PYTHON_HEADER.match(line)
        if header:
            files.append((PROJECT_FILES.get(header["path"], header["path"]), [line]))
        elif files:
            files[-1][1].append(line)
        elif line.strip():
            msg = f"the quick start's Python block starting {line!r} names no file to place it in"
            raise QuickStartError(msg)
    return [Placement(path, "\n".join(lines).rstrip("\n")) for path, lines in files]


def unelided(text: str) -> str:
    """`NAME = [..., x]`, the README's "what is there already", as `NAME = [*NAME, x]`."""
    return ELIDED.sub(r"\g<indent>\g<name> = [\g<gap>*\g<name>,", text)


def check_wheel(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    for required in (CLIENT_JS, PY_TYPED):
        if required not in names:
            msg = f"{wheel.name} lacks {required}"
            raise QuickStartError(msg)


def _environment() -> dict[str, str]:
    # A settings module from the caller (pytest-django exports one) would win over manage.py's.
    return {name: value for name, value in os.environ.items() if name not in {"DJANGO_SETTINGS_MODULE", "PYTHONPATH"}}


def _run(*command: str | Path, cwd: Path | None = None) -> str:
    result = subprocess.run(  # noqa: S603
        [str(part) for part in command],
        cwd=cwd,
        env=_environment(),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        msg = f"{' '.join(map(str, command))} failed:\n{result.stdout}\n{result.stderr}"
        raise QuickStartError(msg)
    return result.stdout


def _append(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    before = path.read_text(encoding="utf-8").rstrip("\n") + "\n\n\n" if path.exists() else ""
    path.write_text(before + text.rstrip("\n") + "\n", encoding="utf-8")


def create_project(python: str | Path, directory: Path, *, readme: str | None = None, htmx: Path | None = None) -> Path:
    """A fresh `startproject` with the reader's own app and every quick-start block in place.

    `readme` stands in for README.md's text, and `htmx` for the stub the reader's htmx is
    otherwise: a browser runs the page only with a real one.
    """
    project = directory / "project"
    project.mkdir()
    _run(python, "-m", "django", "startproject", PROJECT, project)
    _run(python, "manage.py", "startapp", APP, cwd=project)
    for path, text in OWN_CODE.items():
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text(text, encoding="utf-8")
    _append(project / PROJECT_FILES["settings.py"], OWN_SETTINGS)
    _append(project / PROJECT_FILES["urls.py"], OWN_URLS)
    if htmx is not None:
        (project / OWN_HTMX).write_bytes(htmx.read_bytes())
    text = README.read_text(encoding="utf-8") if readme is None else readme
    for placement in placements(quick_start_blocks(text)):
        _append(project / placement.path, unelided(placement.text))
    return project


def prepare(python: str | Path, project: Path) -> None:
    """The reader's migrations, a clean `check`, and room 1, which the page lists."""
    _run(python, "manage.py", "makemigrations", APP, cwd=project)
    _run(python, "manage.py", "migrate", cwd=project)
    _run(python, "manage.py", "check", "--fail-level", "WARNING", cwd=project)
    _run(
        python,
        "manage.py",
        "shell",
        "-c",
        "from chat.models import Room; Room.objects.create(pk=1, name='lobby')",
        cwd=project,
    )


def post(python: str | Path, project: Path, message: str) -> None:
    """`post_message()` to room 1, from a process other than the server's: `author: text`."""
    author, _, text = message.partition(": ")
    code = "from chat.models import Room; from chat.services import post_message; "
    _run(
        python,
        "manage.py",
        "shell",
        "-c",
        f"{code}post_message(Room.objects.get(pk=1), {author!r}, {text!r})",
        cwd=project,
    )


# ---- the run on an installed wheel ----


class _Page(HTMLParser):
    """The fragment's wrapper and the client's script tag of the rendered page."""

    def __init__(self) -> None:
        super().__init__()
        self.wrappers: list[dict[str, str | None]] = []
        self.client: dict[str, str | None] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if found.get("data-lf-fragment") == FRAGMENT:
            self.wrappers.append(found)
        if tag == "script" and "data-lf-stream-url" in found:
            self.client = found


@contextlib.contextmanager
def _get(port: int, path: str) -> Iterator[http.client.HTTPResponse]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
    try:
        connection.request("GET", path)
        yield connection.getresponse()
    finally:
        connection.close()


def _expect(port: int, path: str) -> bytes:
    with _get(port, path) as response:
        body = response.read()
    if response.status != 200:  # noqa: PLR2004
        msg = f"GET {path} answered {response.status}: {body[:500]!r}"
        raise QuickStartError(msg)
    return body


def _frames(response: http.client.HTTPResponse) -> Iterator[dict[str, str]]:
    fields: dict[str, str] = {}
    for raw in response:
        line = raw.decode().rstrip("\r\n")
        if not line:
            if fields:
                yield fields
            fields = {}
            continue
        name, _, value = line.partition(":")
        fields[name] = value.removeprefix(" ")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def bus_is_up(blocks: list[Block]) -> None:
    found = next((BUS_URL.search(block.text) for block in blocks if BUS_URL.search(block.text)), None)
    if found is None:
        msg = "the quick start names no BACKEND_URL"
        raise QuickStartError(msg)
    url = urlsplit(found["url"])
    try:
        socket.create_connection((url.hostname or "localhost", url.port or 6379), timeout=5).close()
    except OSError as error:
        msg = f"the quick start's bus, {found['url']}, isn't running: {error}"
        raise QuickStartError(msg) from error


def _installed(python: Path) -> Path:
    found = _run(python, "-c", "import django_live_fragments as p, pathlib; print(pathlib.Path(p.__file__).parent)")
    package = Path(found.strip())
    for required in (CLIENT_JS, PY_TYPED):
        path = package.parent / required
        if not path.is_file():
            msg = f"the installed package lacks {required}"
            raise QuickStartError(msg)
    if (package.parent / CLIENT_JS).read_bytes() != (ROOT / "src" / CLIENT_JS).read_bytes():
        msg = f"the installed {CLIENT_JS} isn't the repository's"
        raise QuickStartError(msg)
    return package


@contextlib.contextmanager
def served(python: str | Path, project: Path, log: Path) -> Iterator[int]:
    port = _free_port()
    with log.open("wb") as output:
        server = subprocess.Popen(  # noqa: S603
            [
                str(python),
                *("-m", "uvicorn", f"{PROJECT}.asgi:application", "--host", "127.0.0.1", "--port", str(port)),
                *("--timeout-graceful-shutdown", "5"),
            ],
            cwd=project,
            env=_environment(),
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + TIMEOUT
        while True:
            try:
                with _get(port, "/") as response:
                    response.read()
                break
            except OSError:
                if server.poll() is not None or time.monotonic() > deadline:
                    msg = "uvicorn didn't start"
                    raise QuickStartError(msg) from None
                time.sleep(0.2)
        yield port
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def _refreshed(frames: Iterator[dict[str, str]], ref: str, deadline: float) -> bool:
    """Whether a `refresh` of `ref` arrives before the deadline; heartbeats don't count."""
    for frame in frames:
        if frame.get("event") == "refresh" and ref in json.loads(frame.get("data") or "[]"):
            return True
        if time.monotonic() > deadline:
            return False
    msg = f"the stream ended without refreshing {ref}"
    raise QuickStartError(msg)


def _post_and_await_refresh(python: str | Path, project: Path, port: int, url: str, timeout: float) -> None:
    ref = f"{FRAGMENT}:1"
    # The socket's timeout bounds a silent stream, and the deadline one that only sends heartbeats.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", url)
        stream = connection.getresponse()
        if stream.status != 200:  # noqa: PLR2004
            msg = f"the stream answered {stream.status}: {stream.read()[:500]!r}"
            raise QuickStartError(msg)
        frames = _frames(stream)
        next(frames)  # the first frame, once the stream is subscribed
        post(python, project, MESSAGE)
        refreshed = _refreshed(frames, ref, time.monotonic() + timeout)
    except TimeoutError:
        refreshed = False
    finally:
        connection.close()
    if not refreshed:
        msg = f"no refresh of {ref} within {timeout:.0f} s of the post"
        raise QuickStartError(msg)


def check_live(
    python: str | Path, project: Path, port: int, *, timeout: float = TIMEOUT, client: bytes | None = None
) -> None:
    """The page, the served client script (`client`, the repository's unless given), and a
    post from another process reaching an open stream and then the refresh view."""
    page = _Page()
    html = _expect(port, "/").decode()
    page.feed(html)
    if len(page.wrappers) != 1 or page.wrappers[0].get("data-lf-key") != "1":
        msg = f"the page doesn't render {FRAGMENT} for room 1: {page.wrappers}"
        raise QuickStartError(msg)
    if page.client is None or not page.client.get("src"):
        msg = "the page has no client script tag"
        raise QuickStartError(msg)
    if MESSAGE in html:
        msg = "the message is on the page before it was posted"
        raise QuickStartError(msg)
    expected = (ROOT / "src" / CLIENT_JS).read_bytes() if client is None else client
    if _expect(port, str(page.client["src"])) != expected:
        msg = f"{page.client['src']} doesn't serve the package's client.js"
        raise QuickStartError(msg)

    ref = f"{FRAGMENT}:1"
    query = urlencode({"f": ref, "since": page.wrappers[0].get("data-lf-at") or ""})
    _post_and_await_refresh(python, project, port, f"{page.client['data-lf-stream-url']}?{query}", timeout)

    with _get(port, f"/_live/f/{FRAGMENT}/1/") as refreshed:
        body = refreshed.read().decode()
    if refreshed.status != 200 or refreshed.getheader("LF-Response") != "1" or MESSAGE not in body:  # noqa: PLR2004
        msg = f"the refresh view answered {refreshed.status} without the message: {body[:500]!r}"
        raise QuickStartError(msg)


def run(wheel: Path, workdir: Path) -> None:
    check_wheel(wheel)
    blocks = quick_start_blocks(README.read_text(encoding="utf-8"))
    bus_is_up(blocks)
    _, extras = install_requirement(blocks)
    environment = workdir / "venv"
    _run(sys.executable, "-m", "venv", environment)
    python = environment / "bin" / "python"
    _run(
        python,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        f"{wheel.resolve()}[{','.join(extras)}]",
        "uvicorn",
    )
    print("installed in", _installed(python))  # noqa: T201
    project = create_project(python, workdir)
    prepare(python, project)
    log = workdir / "uvicorn.log"
    try:
        with served(python, project, log) as port:
            check_live(python, project, port)
    except (QuickStartError, OSError):
        print(log.read_text(errors="replace") if log.exists() else "", file=sys.stderr)  # noqa: T201
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["wheel", "run"])
    parser.add_argument("wheel", type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "wheel":
            check_wheel(arguments.wheel)
        else:
            with tempfile.TemporaryDirectory(prefix="quickstart-") as workdir:
                run(arguments.wheel, Path(workdir))
    except QuickStartError as error:
        print(f"FAILED: {error}", file=sys.stderr)  # noqa: T201
        return 1
    print(f"{arguments.command}: OK, {arguments.wheel.name}")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Streams in a browser: the workers that serve them, the requests a test holds, and what
the page's streams asked for and received (`lf.streams`, `tests/browser/probes.py`).

`HELPERS`, added as an init script, renders a fragment through the refresh view
(`lfh.render`) and inserts it as an app's own JS would (`lfh.insert`).
"""

from __future__ import annotations

import contextlib
import time
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl
from urllib.parse import urlsplit

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import SCRIPT_MS
from tests.workers import Worker
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from typing import Any

    from playwright.sync_api import Page
    from playwright.sync_api import Route

STREAM_PATH = "/_live/stream/"
# A heartbeat every second: an id passes a render within one (wire-format.md#time).
HEARTBEAT_SECONDS = 1
# For a test that holds a connect, or runs Playwright's clock, past twice `HEARTBEAT_SECONDS`
# with no heartbeat let through: the client replaces a stream silent for twice its heartbeat
# (client.md#reconnecting), here only after 10 minutes.
LONG_HEARTBEAT_SECONDS = 300

# Renders a fragment through the refresh view (`render`), and inserts it as an app's own JS
# would (`insert`), its `data-lf-at` and those nested in it set to `at` if given.
HELPERS = """
window.lfh = {
  render: async (url) => (await fetch(url)).text(),
  insert: (html, target, at, first = false) => {
    const template = document.createElement('template');
    template.innerHTML = html.trim();
    const el = template.content.firstElementChild;
    if (at !== null) for (const w of [el, ...el.querySelectorAll('[data-lf-fragment]')]) w.dataset.lfAt = String(at);
    document.querySelector(target)[first ? 'prepend' : 'append'](el);
    htmx.process(el);
  },
};
"""


@contextlib.contextmanager
def served(directory: Path, name: str, options: list[str]) -> Iterator[str]:
    """A worker of the test project on an SQLite file, with `MemoryBackend` and `options`."""
    worker = Worker(name, database=directory / "db.sqlite3")
    worker.arguments += options
    try:
        worker.start()
    except RuntimeError as error:
        pytest.fail(str(error))
    try:
        # The backend's last gap is when it is made (backends.md): before any page renders.
        assert worker.get("/harness/process/")[0] == HTTPStatus.OK
        yield worker.url
    finally:
        worker.stop()


def heartbeat(**settings: object) -> list[str]:
    return serve_options(settings={"HEARTBEAT_SECONDS": HEARTBEAT_SECONDS, **settings})


class Streams:
    """Holds each stream request the page makes while `holding` is set, before it reaches the
    server, until released; the others go through."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.holding = False
        self.held: list[Route] = []
        page.route(lambda url: urlsplit(url).path == STREAM_PATH, self._route)

    def _route(self, route: Route) -> None:
        if self.holding:
            self.held.append(route)
        else:
            route.continue_()

    def wait(self, count: int = 1) -> None:
        deadline = time.monotonic() + HELD_MS / 1000
        while len(self.held) < count:
            assert time.monotonic() < deadline, f"{len(self.held)} streams held, not {count}"
            self.page.wait_for_timeout(20)

    def release(self) -> None:
        self.holding = False
        for route in self.held:
            route.continue_()
        self.held.clear()

    def refuse(self, status: int = HTTPStatus.BAD_GATEWAY) -> None:
        """Answers each held stream request with `status`, as a proxy would, and holds no more."""
        self.holding = False
        for route in self.held:
            route.fulfill(status=status, body=HTTPStatus(status).phrase)
        self.held.clear()


def ref(key: str) -> str:
    return f"testapp.probe:{key}"


def query(url: str) -> dict[str, list[str]]:
    parts = urlsplit(url)
    assert parts.path == STREAM_PATH
    found: dict[str, list[str]] = {}
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        found.setdefault(name, []).append(value)
    return found


def refs_of(stream: dict[str, Any]) -> list[str]:
    return query(stream["url"]).get("f", [])


def since_of(stream: dict[str, Any]) -> int:
    (since,) = query(stream["url"])["since"]
    return int(since)


def streams(page: Page) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = page.evaluate("lf.streams")
    return found


def opened(page: Page, count: int, timeout: float = SCRIPT_MS) -> list[dict[str, Any]]:
    """The page's streams, once `count` of them have opened."""
    page.wait_for_function(
        "(count) => lf.streams.filter((s) => s.opened !== null).length >= count", arg=count, timeout=timeout
    )
    return streams(page)


def last_id_before(page: Page, index: int) -> int:
    """The id of the last frame the page received before it created stream `index`."""
    found: str = page.evaluate(
        """(index) => {
          const created = lf.streams[index].created;
          const frames = lf.streams.slice(0, index).flatMap((s) => s.frames).filter((f) => f.at < created);
          frames.sort((a, b) => a.at - b.at);
          return frames[frames.length - 1].id;
        }""",
        index,
    )
    return int(found)


def next_heartbeat(page: Page) -> int:
    """Waits for the next heartbeat the page receives, and returns its id. A stream's first
    frame doesn't count: its id is the connect's `since`, and `open`, on the headers, can come
    before it."""
    after = page.evaluate("performance.now()")
    found = page.wait_for_function(
        """(after) => {
          for (const stream of lf.streams) {
            const beat = stream.frames.find((f, i) => i > 0 && f.type === 'heartbeat' && f.at > after);
            if (beat) return beat.id;
          }
          return null;
        }""",
        arg=after,
        timeout=SCRIPT_MS,
    )
    return int(found.json_value())


def render(page: Page, url: str) -> str:
    html: str = page.evaluate("(url) => lfh.render(url)", url)
    return html


def render_probe(page: Page, key: str) -> str:
    return render(page, f"/_live/f/testapp.probe/{key}/")


def insert(page: Page, html: str, *, at: int | None = None, target: str = "#root", first: bool = False) -> None:
    """Inserts `html` at the end of `target`, or at its start if `first`."""
    page.evaluate("([html, target, at, first]) => lfh.insert(html, target, at, first)", [html, target, at, first])


def at_of(page: Page, key: str) -> int:
    found: str = page.evaluate("(key) => lf.W(key).dataset.lfAt", key)
    return int(found)

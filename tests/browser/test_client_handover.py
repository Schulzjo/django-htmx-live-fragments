"""The fragment set and the handover: the client keeps its one stream subscribed to the refs
on the page, replaces it without a gap when they change or the server rotates it, and resumes
each new stream from the right `since` (docs/spec/client.md#subscribing,
docs/spec/client.md#reconnecting, docs/spec/stream.md#stream-lifecycle).

Most tests run on probe pages served by a worker of this module with a heartbeat every second,
so the stream's ids pass a render within a second. A test that needs a render older or newer
than every id renders the fragment first (`render`) and inserts it later (`insert`), as an
app's own JS would, or sets its `data-lf-at`. A held stream (`Streams`) is a request the
browser made and the server hasn't seen yet. Every page is audited when the test ends: one
stream open, never two refreshes of one ref in flight.
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urlsplit

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import QUIET_MS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.sse import now_ms
from tests.workers import Worker
from tests.workers import create_note
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import Page
    from playwright.sync_api import Route

SUBSCRIBING = "client.md#subscribing"
RECONNECTING = "client.md#reconnecting"
RESULTS = "client.md#results"
LIFECYCLE = "stream.md#stream-lifecycle"
STREAM_VIEW = "stream.md#the-stream-view"
STREAM_PATH = "/_live/stream/"
# A heartbeat every second: an id passes a render within one (wire-format.md#time).
HEARTBEAT_SECONDS = 1
# Rotations 4 to 6 s apart (±20%), longer than twice the heartbeat, as settings.md requires.
ROTATING_MAX_AGE = 5
# For `quiet page`: a page older than the TTL less CATCH_UP_MARGIN (5 s) can't be caught up
# from its own render, and the first rotation, 12 to 18 s in, comes after the TTL.
QUIET_TTL = 10
QUIET_MAX_AGE = 15
# The server closes a rotated stream 10 s after `rotate` if the client hasn't (stream.md).
ROTATE_CLOSE_MS = 10_000
# A rotation's handover opens its stream within a fraction of that; a loaded runner, seconds.
HANDOVER_MS = 5000
# The stream URL's limit, in encoded bytes (docs/spec/settings.md#module-constants).
URL_BUDGET = 6000
# Any time in milliseconds this century, as `since` writes it.
SINCE = "1" * 13
# Ten minutes on either side of now: no id the stream sends during a test reaches it.
TEN_MINUTES_MS = 600_000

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


@pytest.fixture(scope="module")
def beating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("beating"), "beating", heartbeat()) as url:
        yield url


@pytest.fixture(scope="module")
def rotating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("rotating"), "rotating", heartbeat(STREAM_MAX_AGE=ROTATING_MAX_AGE)) as url:
        yield url


@pytest.fixture(scope="module")
def quiet(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    options = serve_options(
        settings={"HEARTBEAT_SECONDS": HEARTBEAT_SECONDS, "STREAM_MAX_AGE": QUIET_MAX_AGE},
        last_published_ttl=QUIET_TTL,
    )
    with served(tmp_path_factory.mktemp("quiet"), "quiet", options) as url:
        yield url


def heartbeat(**settings: object) -> list[str]:
    return serve_options(settings={"HEARTBEAT_SECONDS": HEARTBEAT_SECONDS, **settings})


@pytest.fixture
def worker_options() -> list[str]:
    # For `origin`: a heartbeat every second, its id at most half a second old.
    return serve_options(settings={"HEARTBEAT_SECONDS": HEARTBEAT_SECONDS}, liveness_interval=0.5)


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    page.add_init_script(HELPERS)
    yield page
    audit(page)


@pytest.fixture
def probes(audited: Page, beating: str) -> Probes:
    return Probes(audited, beating)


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


def remove(page: Page, key: str) -> None:
    page.evaluate("(key) => lf.W(key).remove()", key)


def pause(page: Page) -> None:
    page.wait_for_timeout(QUIET_MS)


def assert_handed_over(old: dict[str, Any], new: dict[str, Any]) -> None:
    """The old stream closed only once the new one had opened."""
    assert new["opened"] is not None
    assert old["closed"] is not None
    assert old["closed"] >= new["opened"]


def frame_types(stream: dict[str, Any]) -> list[str]:
    return [frame["type"] for frame in stream["frames"]]


# The fragment set.


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(RECONNECTING)
def test_an_added_fragment_hands_over_from_the_last_id_while_an_old_one_remains(probes: Probes) -> None:
    a, x = probes.new(), probes.new()
    open_page(probes, f=[a])
    html = render_probe(probes.page, x)
    next_heartbeat(probes.page)

    # Rendered after every id the stream sends: the last id is older, and an old element remains.
    insert(probes.page, html, at=now_ms() + TEN_MINUTES_MS)
    found = opened(probes.page, 2)
    probes.page.wait_for_function("() => lf.streams[0].closed !== null", timeout=SCRIPT_MS)
    found = streams(probes.page)

    assert [refs_of(stream) for stream in found] == [[ref(a)], [ref(a), ref(x)]]
    assert since_of(found[1]) == last_id_before(probes.page, 1)
    assert_handed_over(found[0], found[1])


@pytest.mark.spec(RECONNECTING)
def test_a_change_that_replaced_every_fragment_resumes_from_the_new_elements(probes: Probes) -> None:
    a, x, y = probes.new(), probes.new(), probes.new()
    open_page(probes, f=[a])
    htmls = [render_probe(probes.page, x), render_probe(probes.page, y)]
    # The new elements are older than the last id: only they say where to resume.
    next_heartbeat(probes.page)

    probes.page.evaluate("() => document.querySelector('#root').replaceChildren()")
    for html in htmls:
        insert(probes.page, html)
    found = opened(probes.page, 2)

    assert refs_of(found[1]) == [ref(x), ref(y)]
    assert since_of(found[1]) == min(at_of(probes.page, x), at_of(probes.page, y))
    assert since_of(found[1]) < last_id_before(probes.page, 1)


@pytest.mark.spec(RECONNECTING)
def test_a_change_that_only_removed_fragments_resumes_from_the_last_id(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    open_page(probes, f=[a, b])
    next_heartbeat(probes.page)

    remove(probes.page, b)
    found = opened(probes.page, 2)

    assert refs_of(found[1]) == [ref(a)]
    assert since_of(found[1]) == last_id_before(probes.page, 1)
    assert since_of(found[1]) > at_of(probes.page, a)


@pytest.mark.spec(SUBSCRIBING)
def test_changes_less_than_50_ms_apart_make_one_handover(probes: Probes) -> None:
    a, x, y, z = probes.new(), probes.new(), probes.new(), probes.new()
    open_page(probes, f=[a])
    htmls = [render_probe(probes.page, key) for key in (x, y, z)]

    # Each change comes before the last one's 50 ms have passed, the last 80 ms after the first.
    probes.page.evaluate(
        """([x, y, z]) => {
          lfh.insert(x, '#root', null);
          setTimeout(() => lfh.insert(y, '#root', null), 40);
          setTimeout(() => lfh.insert(z, '#root', null), 80);
        }""",
        htmls,
    )
    opened(probes.page, 2)
    pause(probes.page)

    assert [refs_of(stream) for stream in streams(probes.page)] == [[ref(a)], [ref(a), ref(x), ref(y), ref(z)]]


@pytest.mark.spec(SUBSCRIBING)
def test_the_same_refs_in_another_order_are_no_change(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    open_page(probes, f=[a, b])

    probes.page.evaluate("(key) => document.querySelector('#root').prepend(lf.W(key))", b)
    pause(probes.page)

    assert len(streams(probes.page)) == 1


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(RECONNECTING)
def test_a_set_that_becomes_empty_closes_the_stream_and_one_that_stops_being_empty_opens_one(
    probes: Probes,
) -> None:
    a, x = probes.new(), probes.new()
    open_page(probes, f=[a])
    html = render_probe(probes.page, x)

    remove(probes.page, a)
    probes.page.wait_for_function("() => lf.openStreams() === 0", timeout=SCRIPT_MS)
    pause(probes.page)
    assert len(streams(probes.page)) == 1

    # No element from before remains: the new one alone says where to resume, however new it is.
    later = now_ms() + TEN_MINUTES_MS
    insert(probes.page, html, at=later)
    found = opened(probes.page, 2)

    assert refs_of(found[1]) == [ref(x)]
    assert since_of(found[1]) == later


@pytest.mark.spec(SUBSCRIBING)
def test_a_set_that_becomes_empty_during_a_handover_closes_its_new_stream_too(probes: Probes) -> None:
    a, x = probes.new(), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[a])
    html = render_probe(probes.page, x)

    held.holding = True
    insert(probes.page, html)
    held.wait()
    probes.page.evaluate("() => document.querySelector('#root').replaceChildren()")
    pause(probes.page)
    held.release()
    pause(probes.page)

    assert probes.page.evaluate("lf.openStreams()") == 0


@pytest.mark.spec(SUBSCRIBING)
def test_a_ref_left_out_of_the_url_is_not_in_the_set(probes: Probes) -> None:
    # 120 refs of about 51 encoded bytes each pass URL_BUDGET (6,000 bytes): the last few are left out.
    keys = [uuid.uuid4().hex for _ in range(120)]
    open_page(probes, f=keys)
    kept = refs_of(streams(probes.page)[0])
    assert ref(keys[-1]) not in kept
    html = render_probe(probes.page, uuid.uuid4().hex)

    # After the left-out refs, in DOM order, the new one is left out too: the URL stays the same.
    insert(probes.page, html)
    pause(probes.page)

    assert len(streams(probes.page)) == 1


@pytest.mark.spec(RESULTS)
@pytest.mark.required("gone")
@pytest.mark.spec(SUBSCRIBING)
def test_a_cancelled_gone_drops_the_ref_from_the_subscription(probes: Probes) -> None:
    a, b = probes.new(), probes.new(statuses=[HTTPStatus.FORBIDDEN])
    probes.page.add_init_script("document.addEventListener('lf:gone', (e) => e.preventDefault());")
    open_page(probes, f=[a, b])

    # The mark is the only change to the DOM: the element stays.
    probes.publish(b)
    found = opened(probes.page, 2, timeout=HELD_MS)

    assert probes.page.evaluate("(key) => lf.W(key).hasAttribute('data-lf-gone')", b)
    assert refs_of(found[1]) == [ref(a)]


# One handover at a time.


@pytest.mark.spec(SUBSCRIBING)
def test_one_handover_at_a_time(probes: Probes) -> None:
    a, x, y = probes.new(), probes.new(), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[a])
    htmls = [render_probe(probes.page, x), render_probe(probes.page, y)]

    held.holding = True
    insert(probes.page, htmls[0])
    held.wait()
    insert(probes.page, htmls[1])
    pause(probes.page)
    # The second change waits for the first handover's stream to open.
    assert [refs_of(stream) for stream in streams(probes.page)] == [[ref(a)], [ref(a), ref(x)]]

    held.release()
    found = opened(probes.page, 3)
    assert refs_of(found[1]) == [ref(a), ref(x)]
    assert refs_of(found[2]) == [ref(a), ref(x), ref(y)]
    assert_handed_over(found[0], found[1])
    probes.page.wait_for_function("() => lf.streams[1].closed !== null", timeout=SCRIPT_MS)
    assert_handed_over(streams(probes.page)[1], streams(probes.page)[2])


@pytest.mark.spec(SUBSCRIBING)
def test_a_handover_asked_while_one_connects_is_dropped_when_the_change_was_undone(
    probes: Probes,
) -> None:
    a, x, y = probes.new(), probes.new(), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[a])
    htmls = [render_probe(probes.page, x), render_probe(probes.page, y)]

    held.holding = True
    insert(probes.page, htmls[0])
    held.wait()
    # Asked for, then undone before the stream it waits for opens.
    insert(probes.page, htmls[1])
    pause(probes.page)
    remove(probes.page, y)
    pause(probes.page)
    held.release()
    opened(probes.page, 2)
    pause(probes.page)

    assert [refs_of(stream) for stream in streams(probes.page)] == [[ref(a)], [ref(a), ref(x)]]


@pytest.mark.spec(SUBSCRIBING)
def test_a_handover_asked_while_one_connects_runs_when_a_ref_left_meanwhile(probes: Probes) -> None:
    a, x = probes.new(), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[a])
    html = render_probe(probes.page, x)

    held.holding = True
    insert(probes.page, html)
    held.wait()
    remove(probes.page, x)
    pause(probes.page)
    held.release()
    found = opened(probes.page, 3)

    assert [refs_of(stream) for stream in found] == [[ref(a)], [ref(a), ref(x)], [ref(a)]]


@pytest.mark.spec(RECONNECTING)
@pytest.mark.spec(SUBSCRIBING)
def test_an_element_that_arrives_during_a_handover_is_new_to_its_stream(probes: Probes) -> None:
    a, x, y = probes.new(), probes.new(), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[a])
    htmls = [render_probe(probes.page, key) for key in (x, a, y)]
    page_at = at_of(probes.page, a)

    held.holding = True
    insert(probes.page, htmls[0])
    held.wait()
    # A second element of a ref the held stream's URL has, rendered before the page, and a
    # change that asks for a handover and is undone before the held stream opens.
    insert(probes.page, htmls[1], at=page_at - 1)
    insert(probes.page, htmls[2], at=now_ms() + TEN_MINUTES_MS)
    pause(probes.page)
    remove(probes.page, y)
    pause(probes.page)
    held.release()
    found = opened(probes.page, 3)

    # The ref set is the held stream's, but an element is new to it: the handover runs.
    assert refs_of(found[2]) == refs_of(found[1]) == [ref(a), ref(x)]
    assert since_of(found[2]) == page_at - 1


@pytest.mark.spec(RECONNECTING)
def test_a_refreshed_wrapper_and_the_fragment_nested_in_it_are_as_new_as_the_ones_they_replaced(
    probes: Probes,
) -> None:
    child = probes.new()
    container, b = probes.new(children=[child]), probes.new()
    open_page(probes, f=[container, b])

    probes.page.evaluate("(key) => htmx.trigger(lf.W(key), 'lf:refresh')", container)
    probes.page.wait_for_function("(key) => lf.W(key).querySelector(':scope > .n').textContent === '1'", arg=container)
    # Every id from now on is later than the refreshed elements' `data-lf-at`.
    next_heartbeat(probes.page)
    next_heartbeat(probes.page)
    assert max(at_of(probes.page, container), at_of(probes.page, child)) < last_id(probes.page)

    remove(probes.page, b)
    found = opened(probes.page, 2)

    assert refs_of(found[1]) == [ref(container), ref(child)]
    assert since_of(found[1]) == last_id_before(probes.page, 1)


def last_id(page: Page) -> int:
    found: str = page.evaluate("lf.streams.flatMap((s) => s.frames).sort((a, b) => a.at - b.at).at(-1).id")
    return int(found)


@pytest.mark.spec(RECONNECTING)
def test_a_stream_that_opens_sets_the_last_id_to_its_since(probes: Probes) -> None:
    a, x, y = probes.new(), probes.new(), probes.new()
    open_page(probes, f=[a])
    htmls = [render_probe(probes.page, x), render_probe(probes.page, y)]
    next_heartbeat(probes.page)
    fake: list[str] = []

    def opens_and_sends_nothing(route: Route) -> None:
        # It opens, then ends before its first frame, and retries in ten minutes.
        fake.append(route.request.url)
        route.fulfill(status=HTTPStatus.OK, content_type="text/event-stream", body="retry: 600000\n\n")

    probes.page.route(lambda url: urlsplit(url).path == STREAM_PATH, opens_and_sends_nothing, times=1)
    probes.page.evaluate("() => document.querySelector('#root').replaceChildren()")
    for html in htmls:
        insert(probes.page, html)
    found = opened(probes.page, 2)
    assert fake
    first_since = since_of(found[1])
    assert first_since == min(at_of(probes.page, x), at_of(probes.page, y))
    assert first_since < last_id_before(probes.page, 1)

    # Only removed: resumed from the last id, which the stream that opened set to its own since.
    remove(probes.page, y)
    found = opened(probes.page, 3)

    assert refs_of(found[2]) == [ref(x)]
    assert since_of(found[2]) == first_since


@pytest.mark.spec(RECONNECTING)
def test_refs_dropped_over_the_cap_are_new(probes: Probes) -> None:
    # 201 short refs fit the budget, and the stream subscribes the first MAX_REFS (200).
    token = uuid.uuid4().hex[:6]
    keys = [f"{token}{n}" for n in range(201)]
    open_page(probes, f=keys)
    probes.page.wait_for_function("() => lf.streams[0].frames.some((f) => f.type === 'warning')", timeout=SCRIPT_MS)
    next_heartbeat(probes.page)

    # The change only removed a fragment, but lets in one no stream has covered since it rendered.
    remove(probes.page, keys[0])
    found = opened(probes.page, 2)

    assert refs_of(found[1]) == [ref(key) for key in keys[1:]]
    assert since_of(found[1]) == at_of(probes.page, keys[200])
    assert since_of(found[1]) < last_id_before(probes.page, 1)


@pytest.mark.spec(RECONNECTING)
def test_a_native_reconnect_keeps_the_last_id(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    heartbeat_ids: list[int] = []
    answered: list[str] = []

    def answer(route: Route) -> None:
        answered.append(route.request.url)
        if not heartbeat_ids:
            # A heartbeat with an id after the render, then the end: EventSource retries
            # after 200 ms, and opens again.
            heartbeat_ids.append(now_ms())
            body = f"retry: 200\n\nid: {heartbeat_ids[0]}\nevent: heartbeat\ndata: \n\n"
        else:
            body = "retry: 600000\n\n"
        route.fulfill(status=HTTPStatus.OK, content_type="text/event-stream", body=body)

    probes.page.route(lambda url: urlsplit(url).path == STREAM_PATH, answer, times=2)
    open_page(probes, f=[a, b])
    probes.page.wait_for_function("() => lf.streams[0].frames.length", timeout=SCRIPT_MS)
    # The retry has opened, and sent nothing.
    pause(probes.page)
    (heartbeat_id,) = heartbeat_ids
    assert len(answered) == len(["the stream", "its retry"])
    assert heartbeat_id > at_of(probes.page, a)

    # Only removed: resumed from the heartbeat's id, not from what the retry was opened for.
    remove(probes.page, b)
    found = opened(probes.page, 2)

    assert refs_of(found[1]) == [ref(a)]
    assert since_of(found[1]) == heartbeat_id


@pytest.mark.spec(RECONNECTING)
def test_a_ref_left_out_of_the_url_and_let_in_by_a_removal_is_new(probes: Probes) -> None:
    keys = [uuid.uuid4().hex for _ in range(120)]
    open_page(probes, f=keys)
    first_left = len(refs_of(streams(probes.page)[0]))
    assert first_left < len(keys)
    next_heartbeat(probes.page)

    remove(probes.page, keys[0])
    found = opened(probes.page, 2)

    assert ref(keys[first_left]) in refs_of(found[1])
    assert since_of(found[1]) == at_of(probes.page, keys[first_left])
    assert since_of(found[1]) < last_id_before(probes.page, 1)


@pytest.mark.spec(RECONNECTING)
@pytest.mark.parametrize("limit", ["the cap", "the budget"])
def test_a_ref_pushed_out_of_the_url_and_let_back_in_is_new(probes: Probes, limit: str) -> None:
    if limit == "the cap":
        # 201 short refs: the stream subscribes the first MAX_REFS (200); one more pushes out the 200th.
        token = uuid.uuid4().hex[:6]
        keys = [f"{token}{n}" for n in range(201)]
    else:
        keys = [uuid.uuid4().hex for _ in range(120)]
    open_page(probes, f=keys)
    if limit == "the cap":
        probes.page.wait_for_function("() => lf.streams[0].frames.some((f) => f.type === 'warning')")
        pushed = keys[199]
    else:
        pushed = keys[len(refs_of(streams(probes.page)[0])) - 1]
    html = render_probe(probes.page, token if limit == "the cap" else uuid.uuid4().hex)

    # The stream that opens without it covers it no more, though one covered it before.
    insert(probes.page, html, first=True)
    opened(probes.page, 2)
    next_heartbeat(probes.page)
    probes.page.evaluate("() => document.querySelector('#root').firstElementChild.remove()")
    found = opened(probes.page, 3)

    assert since_of(found[2]) == at_of(probes.page, pushed)
    assert since_of(found[2]) < last_id_before(probes.page, 2)


def kept(keys: list[str], since: str | None) -> int:
    """How many of the probes `keys` the client's stream URL carries with `since`, as it fits
    them to URL_BUDGET (client.md#subscribing, "refs")."""
    fields = [urlencode([("f", ref(key))]) for key in keys]

    def url(count: int) -> str:
        query = [("since", since)] if since is not None else []
        if count < len(keys):
            query.append(("dropped", str(len(keys) - count)))
        return STREAM_PATH + "?" + "&".join(fields[:count] + ([urlencode(query)] if query else []))

    count = 0
    while count < len(keys) and len(url(count + 1).encode()) <= URL_BUDGET:
        count += 1
    return count


@pytest.mark.spec(RECONNECTING)
def test_a_ref_that_fits_only_without_since_is_left_out_and_new(probes: Probes) -> None:
    rest = [uuid.uuid4().hex for _ in range(120)]
    # A first key whose length puts the cut where `&since=` and its 13 digits decide it: the
    # last ref is left out only because of them, and no other is.
    keys = next(
        keys
        for count in range(110, len(rest) + 1)
        for length in range(1, 33)
        if kept(keys := [uuid.uuid4().hex[:length], *rest[:count]], SINCE) + 1 == kept(keys, None) == len(keys)
    )
    open_page(probes, f=keys)
    left = kept(keys, SINCE)
    assert len(refs_of(streams(probes.page)[0])) == left
    next_heartbeat(probes.page)

    # Removing a ref lets the first one left out in: no stream has covered it.
    remove(probes.page, keys[1])
    found = opened(probes.page, 2)

    assert ref(keys[left]) in refs_of(found[1])
    assert since_of(found[1]) == at_of(probes.page, keys[left])
    assert since_of(found[1]) < last_id_before(probes.page, 1)


@pytest.mark.spec(SUBSCRIBING)
def test_an_undone_change_hands_nothing_over_on_a_page_over_the_budget(probes: Probes) -> None:
    keys = [uuid.uuid4().hex for _ in range(120)]
    held = Streams(probes.page)
    open_page(probes, f=keys)
    htmls = [render_probe(probes.page, uuid.uuid4().hex) for _ in range(2)]

    held.holding = True
    insert(probes.page, htmls[0], first=True)
    held.wait()
    # Asked for, then undone; the refs left out of the URL are new, but not the held stream's.
    insert(probes.page, htmls[1], first=True)
    pause(probes.page)
    probes.page.evaluate("() => document.querySelector('#root').firstElementChild.remove()")
    pause(probes.page)
    held.release()
    opened(probes.page, 2)
    pause(probes.page)

    assert len(streams(probes.page)) == len(["the first", "the handover's"])


# A planned rotation.


@pytest.mark.spec(LIFECYCLE)
def test_rotate_starts_a_handover_from_the_last_id(audited: Page, rotating: str) -> None:
    probes = Probes(audited, rotating)
    a = probes.new()
    open_page(probes, f=[a])

    found = opened(audited, 2, timeout=ROTATE_CLOSE_MS)
    audited.wait_for_function("() => lf.streams[0].closed !== null", timeout=SCRIPT_MS)
    found = streams(audited)

    rotate = next(frame for frame in found[0]["frames"] if frame["type"] == "rotate")
    assert refs_of(found[1]) == [ref(a)]
    assert since_of(found[1]) == int(rotate["id"])
    assert found[1]["created"] - rotate["at"] < HANDOVER_MS
    assert_handed_over(found[0], found[1])


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.spec(RECONNECTING)
@pytest.mark.parametrize("keys", ["over the cap", "over the budget"])
def test_a_rotation_resumes_from_the_last_id_with_refs_left_out(audited: Page, rotating: str, keys: str) -> None:
    probes = Probes(audited, rotating)
    if keys == "over the cap":
        # 201 short refs fit the budget, and the stream subscribes the first MAX_REFS (200).
        token = uuid.uuid4().hex[:6]
        found_keys = [f"{token}{n}" for n in range(201)]
    else:
        # 120 refs of about 51 encoded bytes each pass URL_BUDGET: the last few are left out.
        found_keys = [uuid.uuid4().hex for _ in range(120)]
    open_page(probes, f=found_keys)

    # The refs left out are on the page, but no change lets them in: none of them is new.
    found = opened(audited, 2, timeout=ROTATE_CLOSE_MS)
    rotate = next(frame for frame in found[0]["frames"] if frame["type"] == "rotate")

    assert refs_of(found[1]) == refs_of(found[0])
    assert since_of(found[1]) == int(rotate["id"])


@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("quiet page")
# It waits out LAST_PUBLISHED_TTL and a rotation, 12 to 18 s in.
@pytest.mark.timeout(90)
def test_quiet_page(audited: Page, quiet: str) -> None:
    probes = Probes(audited, quiet)
    a = probes.new()
    open_page(probes, f=[a])
    page_at = at_of(audited, a)

    # No publish: the first rotation comes after LAST_PUBLISHED_TTL.
    found = opened(audited, 2, timeout=(QUIET_MAX_AGE * 1.2 + 5) * 1000)
    audited.wait_for_timeout(QUIET_MS)
    found = streams(audited)

    rotate = next(frame for frame in found[0]["frames"] if frame["type"] == "rotate")
    assert int(rotate["id"]) - page_at > QUIET_TTL * 1000
    assert since_of(found[1]) == int(rotate["id"])
    assert "refresh-all" not in frame_types(found[0]) + frame_types(found[1])
    assert_handed_over(found[0], found[1])


# Skipped refs.


@pytest.mark.spec(STREAM_VIEW)
@pytest.mark.required("skipped ref")
def test_a_skipped_ref_deleted_between_render_and_connect_is_removed(audited: Page, live_url: str) -> None:
    Probes(audited, live_url)
    pk, kept = new_note(audited, live_url), new_note(audited, live_url)
    held = Streams(audited)
    held.holding = True
    audited.add_init_script(NO_JITTER)
    audited.goto(f"{live_url}/live/?note={pk}&note={kept}")
    audited.wait_for_function("() => window.htmx !== undefined", timeout=SCRIPT_MS)
    held.wait()

    assert audited.request.post(f"{live_url}/notes/{pk}/delete/").status == HTTPStatus.OK
    held.release()
    audited.wait_for_function('(pk) => !document.querySelector(`[data-lf-key="${pk}"]`)', arg=pk, timeout=HELD_MS)

    warning = next(frame for frame in streams(audited)[0]["frames"] if frame["type"] == "warning")
    assert json.loads(warning["data"]) == {"skipped_refs": [f"testapp.note:{pk}"]}
    assert note_refreshes(audited, pk) == [HTTPStatus.FORBIDDEN]
    assert note_refreshes(audited, kept) == []


def new_note(page: Page, url: str) -> str:
    pk = str(uuid.uuid4().int % 2**62)
    response = page.request.post(f"{url}/notes/", form={"pk": pk, "title": "first"})
    assert (response.status, response.text()) == (HTTPStatus.CREATED, pk)
    return pk


def note_refreshes(page: Page, pk: str) -> list[int]:
    found: list[int] = page.evaluate(
        "(pk) => lf.requests.filter((r) => r.url === `/_live/f/testapp.note/${pk}/`).map((r) => r.status)", pk
    )
    return found


def log_in(page: Page, url: str) -> str:
    username = uuid.uuid4().hex
    assert page.request.post(f"{url}/users/{username}/login/").status == HTTPStatus.OK
    return username


def create_room(page: Page, url: str, members: str) -> int:
    response = page.request.post(f"{url}/rooms/", form={"name": uuid.uuid4().hex, "members": members})
    assert response.status == HTTPStatus.CREATED
    return int(response.text())


def room_wrappers(page: Page) -> list[str]:
    found: list[str] = page.evaluate(
        "() => [...document.querySelectorAll('[data-lf-fragment=\"testapp.room\"]')].map((el) => el.dataset.lfKey)"
    )
    return found


@pytest.mark.spec(STREAM_VIEW)
@pytest.mark.required("skipped ref")
# It waits for a rotation after the revocation: up to two, 4 to 6 s apart.
@pytest.mark.timeout(45)
def test_a_fragment_whose_user_loses_access_before_a_rotation_is_removed(audited: Page, rotating: str) -> None:
    Probes(audited, rotating)
    username = log_in(audited, rotating)
    room, kept = create_room(audited, rotating, username), create_room(audited, rotating, username)
    audited.add_init_script(NO_JITTER)
    audited.goto(f"{rotating}/live/?room={room}&room={kept}")
    opened(audited, 1)

    # No publish: only the rotation's new stream finds the access gone.
    assert audited.request.post(f"{rotating}/rooms/{room}/members/", form={"members": ""}).status == HTTPStatus.OK
    revoked = audited.evaluate("performance.now()")
    audited.wait_for_function(
        '(pk) => !document.querySelector(`[data-lf-key="${pk}"]`)', arg=str(room), timeout=ROTATE_CLOSE_MS
    )

    rotations = [frame["at"] for stream in streams(audited) for frame in stream["frames"] if frame["type"] == "rotate"]
    rotated = min(at for at in rotations if at > revoked)
    removed = audited.evaluate("performance.now()")
    # Before the server would close the rotated stream itself.
    assert removed - rotated < HANDOVER_MS
    assert room_refreshes(audited, room) == [HTTPStatus.FORBIDDEN]
    assert room_wrappers(audited) == [str(kept)]


def room_refreshes(page: Page, pk: int) -> list[int]:
    found: list[int] = page.evaluate(
        "(pk) => lf.requests.filter((r) => r.url === `/_live/f/testapp.room/${pk}/`).map((r) => r.status)", pk
    )
    return found


@pytest.mark.spec(STREAM_VIEW)
@pytest.mark.required("skipped ref")
def test_a_forged_ref_is_fetched_gets_403_and_is_removed(audited: Page, beating: str) -> None:
    Probes(audited, beating)
    username = log_in(audited, beating)
    own = create_room(audited, beating, username)
    other = create_room(audited, beating, uuid.uuid4().hex)
    audited.add_init_script(NO_JITTER)
    audited.goto(f"{beating}/live/?room={own}")
    opened(audited, 1)

    # A copy of the user's own wrapper, naming another user's room.
    audited.evaluate(
        """([own, other]) => {
          const html = document.querySelector(`[data-lf-key="${own}"]`).outerHTML
            .replaceAll(`/${own}/`, `/${other}/`)
            .replace(`data-lf-key="${own}"`, `data-lf-key="${other}"`);
          lfh.insert(html, '#rooms', null);
        }""",
        [own, other],
    )
    found = opened(audited, 2)
    assert refs_of(found[1]) == [f"testapp.room:{own}", f"testapp.room:{other}"]
    audited.wait_for_function(
        '(other) => !document.querySelector(`[data-lf-key="${other}"]`)', arg=str(other), timeout=HELD_MS
    )

    warning = next(frame for frame in streams(audited)[1]["frames"] if frame["type"] == "warning")
    assert json.loads(warning["data"]) == {"skipped_refs": [f"testapp.room:{other}"]}
    assert room_refreshes(audited, other) == [HTTPStatus.FORBIDDEN]
    assert room_wrappers(audited) == [str(own)]


# The handover, fault-injected.


def note_text(page: Page, pk: int) -> str | None:
    found: str | None = page.evaluate(
        """(pk) => document.querySelector(`[data-lf-fragment="testapp.note"][data-lf-key="${pk}"]`)
          ?.textContent.trim() ?? null""",
        str(pk),
    )
    return found


def rename(origin: Worker, pk: int) -> str:
    title = uuid.uuid4().hex
    assert origin.post(f"/notes/{pk}/rename/", {"title": title}) == (HTTPStatus.OK, "renamed")
    return title


def until(page: Page, test: Callable[[], bool], timeout: float = HELD_MS) -> None:
    deadline = time.monotonic() + timeout / 1000
    while not test():
        assert time.monotonic() < deadline
        page.wait_for_timeout(20)


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("handover")
def test_handover(audited: Page, origin: Worker) -> None:
    old, new = create_note(origin), create_note(origin)
    Probes(audited, origin.url)
    held = Streams(audited)
    audited.add_init_script(NO_JITTER)
    audited.goto(f"{origin.url}/live/?note={old}")
    opened(audited, 1)
    html = render(audited, f"/_live/f/testapp.note/{new}/")

    held.holding = True
    insert(audited, html, target="#notes")
    held.wait()
    # Both published while the new stream connects: the old one still delivers its own.
    old_title, new_title = rename(origin, old), rename(origin, new)
    until(audited, lambda: note_text(audited, old) == old_title)
    held.release()
    found = opened(audited, 2)
    until(audited, lambda: note_text(audited, new) == new_title)
    audited.wait_for_function("() => lf.streams[0].closed !== null", timeout=SCRIPT_MS)

    assert refs_of(found[1]) == [f"testapp.note:{old}", f"testapp.note:{new}"]
    assert (note_text(audited, old), note_text(audited, new)) == (old_title, new_title)
    assert_handed_over(streams(audited)[0], streams(audited)[1])

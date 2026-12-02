"""A swap in flight: a swap that puts a fragment's element on the page, whoever made the
request, is followed by one more refresh of each ref in it whose last event arrived after the
request was sent, and, for a response that isn't the refresh view's, of each whose render is
older than the stream's last `id` (docs/spec/client.md#refreshing).

Every test is fault-injected (docs/spec/acceptance.md#fault-injection): the page's stream and
its requests reach either of two processes, each with `PubSubBackend` through Toxiproxy. A
card is a `testapp.note`, edited through the server; a container is a `testapp.note_board`
holding it. A held request is answered by the server at once (`route.fetch()`), and that
answer reaches the page only when the test releases it, so an edit can commit in between.
Every page is audited when the test ends (`tests/browser/probes.py`): one stream open, never
two refreshes of one ref in flight.
"""

from __future__ import annotations

import re
import time
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import QUIET_MS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.sse import now_ms
from tests.workers import create_note
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import APIResponse
    from playwright.sync_api import Page
    from playwright.sync_api import Route

    from tests.workers import Worker

REFRESHING = "client.md#refreshing"
# Every jitter at its upper bound: a publish's refresh leaves 250 ms after its event.
LATE_JITTER = "Math.random = () => 0.999;"
AT = re.compile(r'data-lf-at="[0-9]+"')
# A render's `data-lf-at` moved before every id the stream sends, or past every one.
BEFORE_EVERY_ID = "1"
# The listener is back within the backoff's cap and PUBLISH_TIMEOUT once the bus is (backends.md).
BACK_MS = 20_000


@pytest.fixture
def worker_options() -> list[str]:
    # A heartbeat every second, its id at most half a second old: ids pass a render within seconds.
    return serve_options(settings={"HEARTBEAT_SECONDS": 1}, liveness_interval=0.5)


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    yield page
    audit(page)


class Held:
    """The first request of `url`, held once the server has answered it, until released; the
    later ones go through."""

    def __init__(self, page: Page, url: str) -> None:
        self.page = page
        self.held: list[tuple[Route, APIResponse]] = []
        self.seen = 0
        page.route(lambda found: found == url, self._hold)

    def _hold(self, route: Route) -> None:
        self.seen += 1
        if self.seen > 1:
            route.continue_()
            return
        self.held.append((route, route.fetch()))

    def wait(self) -> None:
        deadline = time.monotonic() + HELD_MS / 1000
        while not self.held:
            assert time.monotonic() < deadline, "no request was held"
            self.page.wait_for_timeout(20)

    def release(self, at: str | None = None) -> None:
        """Lets the first held answer through, with every `data-lf-at` in it set to `at` if given."""
        self.wait()
        route, response = self.held.pop(0)
        body = response.text()
        if at is not None:
            body = AT.sub(f'data-lf-at="{at}"', body)
        route.fulfill(response=response, body=body)


def past_every_id() -> str:
    # Ten minutes ahead: no id the stream sends during the test reaches it.
    return str(now_ms() + 600_000)


def live_path(*pairs: tuple[str, str | int]) -> str:
    return "/live/?" + urlencode([(name, str(value)) for name, value in pairs])


def open_live(page: Page, origin: Worker, path: str, init: str = NO_JITTER) -> None:
    Probes(page, origin.url)
    page.add_init_script(init)
    page.goto(origin.url + path)
    page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)


def card_url(key: str) -> str:
    return f"/_live/f/testapp.note/{key}/"


def board_url(key: str) -> str:
    return f"/_live/f/testapp.note_board/{key}/"


def form_url(key: str) -> str:
    return f"/_live/f/testapp.note_form/{key}/"


def card_text(page: Page, key: str) -> str | None:
    found: str | None = page.evaluate(
        """(key) => document.querySelector(`[data-lf-fragment="testapp.note"][data-lf-key="${key}"]`)
          ?.textContent.trim() ?? null""",
        key,
    )
    return found


def ended(page: Page, url: str) -> list[str | None]:
    """How each request of `url` ended, in the order they were sent: None while in flight."""
    found: list[str | None] = page.evaluate(
        "(url) => lf.requests.filter((r) => r.method === 'GET' && r.url === url).map((r) => r.ended)", url
    )
    return found


def until_ended(page: Page, url: str, count: int) -> None:
    page.wait_for_function(
        """([url, count]) => {
          const found = lf.requests.filter((r) => r.method === 'GET' && r.url === url);
          return found.length >= count && found.every((r) => r.ended !== null);
        }""",
        arg=[url, count],
        timeout=HELD_MS,
    )


def path_of(target: str) -> str:
    """The path a request of `target` is recorded under: the page's probe keeps no query."""
    return target.partition("?")[0]


def rename(origin: Worker, key: str, title: str) -> None:
    assert origin.post(f"/notes/{key}/rename/", {"title": title}) == (HTTPStatus.OK, "renamed")


# How each kind of request is made, and which of its paths a test holds.
KINDS = {
    # The client's own refresh of a container, by hand.
    "container": "() => htmx.trigger(document.querySelector('#boards > [data-lf-fragment]'), 'lf:refresh')",
    "boosted navigation": "() => document.getElementById('link').click()",
    "app hx-get": "() => document.getElementById('get').click()",
}


def pages(kind: str, key: str) -> tuple[str, str]:
    """The page a test opens for a kind of request, and the path that request asks for."""
    if kind == "container":
        return live_path(("board", key)), board_url(key)
    if kind == "boosted navigation":
        # A page with the same fragments.
        target = live_path(("note", key), ("boost", 1))
        return live_path(("note", key), ("boost", 1), ("link", target)), target
    target = live_path(("note", key))
    return live_path(("note", key), ("get", target)), target


@pytest.mark.spec(REFRESHING)
@pytest.mark.required("swap in flight")
@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", list(KINDS))
def test_swap_in_flight(audited: Page, origin: Worker, kind: str) -> None:
    page = audited
    # A string: the pk passes 2**53, past what a JavaScript number holds exactly.
    key = str(create_note(origin))
    start, target = pages(kind, key)
    held = Held(page, origin.url + target)
    open_live(page, origin, start)

    page.evaluate(KINDS[kind])
    # The server has read the card, as "first".
    held.wait()
    rename(origin, key, "second")
    # The card's own refresh lands while the request is held.
    until_ended(page, card_url(key), 1)
    assert card_text(page, key) == "second"
    # A response not the refresh view's has its render moved past every id, so that only an
    # event after the send can bring the card current, not a render older than the last id.
    held.release(None if kind == "container" else past_every_id())
    until_ended(page, path_of(target), 1)
    page.wait_for_timeout(QUIET_MS)
    until_ended(page, card_url(key), 1)

    assert card_text(page, key) == "second"
    assert ended(page, card_url(key)) == ["load", "load"]


@pytest.mark.spec(REFRESHING)
@pytest.mark.required("swap in flight")
@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", ["container", "boosted navigation"])
def test_a_publish_before_the_request_was_sent_causes_no_extra_refresh(
    audited: Page, origin: Worker, kind: str
) -> None:
    page = audited
    # A string: the pk passes 2**53, past what a JavaScript number holds exactly.
    key = str(create_note(origin))
    start, target = pages(kind, key)
    held = Held(page, origin.url + target)
    open_live(page, origin, start, init=LATE_JITTER)

    # The request leaves inside the event's 250 ms jitter: the card's own refresh is sent
    # after it, but the event arrived before it.
    page.evaluate(
        """async ([key, request]) => {
          const stream = lf.streams.at(-1);
          const seen = stream.frames.length;
          const body = new URLSearchParams({title: 'second'});
          const renamed = await fetch(`/notes/${key}/rename/`, {method: 'POST', body});
          if (renamed.status !== 200) throw new Error(`rename: ${renamed.status}`);
          await lf.until(() => stream.frames.slice(seen).some((frame) => frame.type === 'refresh'));
          eval(request)(key);
        }""",
        [key, KINDS[kind]],
    )
    held.wait()
    until_ended(page, card_url(key), 1)
    sent: list[float] = page.evaluate(
        "([card, target]) => [card, target].map((url) => lf.requests.find((r) => r.url === url).sent)",
        [card_url(key), path_of(target)],
    )
    assert sent[0] > sent[1], "the card's refresh left before the request"
    # The refresh view's response is never taken for a cached render, however old it looks;
    # any other has its render moved past every id.
    held.release(BEFORE_EVERY_ID if kind == "container" else past_every_id())
    until_ended(page, path_of(target), 1)
    page.wait_for_timeout(QUIET_MS)

    assert card_text(page, key) == "second"
    assert ended(page, card_url(key)) == ["load"]


@pytest.mark.spec(REFRESHING)
@pytest.mark.required("swap in flight")
@pytest.mark.timeout(60)
def test_a_cached_render_older_than_the_last_id_is_refreshed(audited: Page, origin: Worker) -> None:
    page = audited
    # A string: the pk passes 2**53, past what a JavaScript number holds exactly.
    key = str(create_note(origin))
    start, target = pages("boosted navigation", key)
    open_live(page, origin, start)
    # What a cache in front of the app holds: a render from before the edit.
    status, cached = origin.get(target)
    assert status == HTTPStatus.OK
    match = AT.search(cached)
    assert match is not None
    rendered = int(match[0].split('"')[1])

    rename(origin, key, "second")
    until_ended(page, card_url(key), 1)
    assert card_text(page, key) == "second"
    page.wait_for_function(
        "(rendered) => lf.streams.at(-1).frames.some((frame) => Number(frame.id) > rendered)",
        arg=rendered,
        timeout=HELD_MS,
    )
    page.route(
        lambda found: found == origin.url + target,
        lambda route: route.fulfill(status=HTTPStatus.OK, content_type="text/html; charset=utf-8", body=cached),
    )
    # The event arrived before this request was sent: only the render's age can bring the card current.
    page.click("#link")
    until_ended(page, path_of(target), 1)
    page.wait_for_timeout(QUIET_MS)
    until_ended(page, card_url(key), 1)

    assert card_text(page, key) == "second"
    assert ended(page, card_url(key)) == ["load", "load"]


@pytest.mark.spec(REFRESHING)
@pytest.mark.timeout(60)
def test_refresh_all_counts_for_every_ref(audited: Page, origin: Worker) -> None:
    page = audited
    assert origin.proxy is not None
    # A string: the pk passes 2**53, past what a JavaScript number holds exactly.
    key = str(create_note(origin))
    start, target = pages("app hx-get", key)
    held = Held(page, origin.url + target)
    open_live(page, origin, start)

    page.click("#get")
    held.wait()
    # The publish is lost with the bus; the listener's reconnect sends `refresh-all`.
    origin.proxy.down()
    rename(origin, key, "second")
    origin.proxy.up()
    page.wait_for_function(
        "() => lf.streams.at(-1).frames.some((frame) => frame.type === 'refresh-all')", timeout=BACK_MS
    )
    until_ended(page, card_url(key), 1)
    assert card_text(page, key) == "second"
    held.release(past_every_id())
    until_ended(page, path_of(target), 1)
    page.wait_for_timeout(QUIET_MS)
    until_ended(page, card_url(key), 1)

    assert card_text(page, key) == "second"
    assert ended(page, card_url(key)) == ["load", "load"]


@pytest.mark.spec(REFRESHING)
@pytest.mark.timeout(60)
def test_a_swap_of_several_elements_refreshes_each_ref_once_more(audited: Page, origin: Worker) -> None:
    page = audited
    key = str(create_note(origin))
    other = str(create_note(origin))
    target = live_path(("note", key), ("note", other))
    held = Held(page, origin.url + target)
    open_live(page, origin, live_path(("note", key), ("note", other), ("get", target)))
    # Each note's `<div class="note">` replaces `#notes`: htmx fires `htmx:afterSwap` on each.
    page.evaluate("() => document.getElementById('get').setAttribute('hx-select', '.note')")

    page.click("#get")
    held.wait()
    # Both notes change, so the elements after the first are looked into as well.
    for note in (key, other):
        rename(origin, note, "second")
        until_ended(page, card_url(note), 1)
    held.release(past_every_id())
    until_ended(page, path_of(target), 1)
    page.wait_for_timeout(QUIET_MS)

    assert page.evaluate("() => document.querySelectorAll('div.note').length") == 2  # noqa: PLR2004
    for note in (key, other):
        until_ended(page, card_url(note), 1)
        assert (card_text(page, note), ended(page, card_url(note))) == ("second", ["load", "load"])


@pytest.mark.spec(REFRESHING)
@pytest.mark.timeout(60)
def test_a_ref_outside_the_swapped_in_content_is_not_refreshed_again(audited: Page, origin: Worker) -> None:
    page = audited
    key = str(create_note(origin))
    start, target = pages("app hx-get", key)
    held = Held(page, origin.url + target)
    # The note's form refreshes on the note's topic too, and sits outside `#notes`.
    open_live(page, origin, start + "&" + urlencode([("form", key)]))

    page.click("#get")
    held.wait()
    rename(origin, key, "second")
    until_ended(page, card_url(key), 1)
    until_ended(page, form_url(key), 1)
    held.release(past_every_id())
    until_ended(page, path_of(target), 1)
    page.wait_for_timeout(QUIET_MS)
    until_ended(page, card_url(key), 1)

    assert ended(page, card_url(key)) == ["load", "load"]
    assert ended(page, form_url(key)) == ["load"]


@pytest.mark.spec(REFRESHING)
@pytest.mark.timeout(60)
def test_the_extra_refresh_waits_for_the_refresh_in_flight(audited: Page, origin: Worker) -> None:
    page = audited
    key = str(create_note(origin))
    start, target = pages("container", key)
    container = Held(page, origin.url + target)
    card = Held(page, origin.url + card_url(key))
    open_live(page, origin, start)

    page.evaluate(KINDS["container"])
    container.wait()
    rename(origin, key, "second")
    # The card's own refresh is in flight when the container's swap lands.
    card.wait()
    container.release()
    until_ended(page, path_of(target), 1)
    page.wait_for_timeout(QUIET_MS)
    assert ended(page, card_url(key)) == [None]
    card.release()
    until_ended(page, card_url(key), 2)
    page.wait_for_timeout(QUIET_MS)

    assert card_text(page, key) == "second"
    assert ended(page, card_url(key)) == ["load", "load"]
    assert page.evaluate("(url) => lf.mostInFlight()[url].inFlight", card_url(key)) == 1


class TestTheLastId:
    """Ids that stand still between frames: no heartbeat comes after the first frame while a
    test runs, so the last `id` is the one of the frame the test waited for."""

    @pytest.fixture
    def worker_options(self) -> list[str]:
        return serve_options(settings={"HEARTBEAT_SECONDS": 20}, liveness_interval=0.5)

    @pytest.mark.spec(REFRESHING)
    @pytest.mark.timeout(60)
    @pytest.mark.parametrize("event", ["refresh", "refresh-all"])
    def test_the_last_id_is_that_of_any_event(self, audited: Page, origin: Worker, event: str) -> None:
        page = audited
        assert origin.proxy is not None
        key = str(create_note(origin))
        start, target = pages("boosted navigation", key)
        open_live(page, origin, start)
        status, cached = origin.get(target)
        assert status == HTTPStatus.OK
        match = AT.search(cached)
        assert match is not None
        rendered = int(match[0].split('"')[1])
        # The confirmed time passes the render within the liveness interval.
        page.wait_for_timeout(1000)

        if event == "refresh":
            rename(origin, key, "second")
        else:
            # The publish is lost with the bus; the listener's reconnect sends `refresh-all`.
            origin.proxy.down()
            rename(origin, key, "second")
            origin.proxy.up()
        page.wait_for_function(
            "(event) => lf.streams.at(-1).frames.some((frame) => frame.type === event)", arg=event, timeout=BACK_MS
        )
        until_ended(page, card_url(key), 1)
        frames = page.evaluate("() => lf.streams.at(-1).frames.map((frame) => [frame.type, Number(frame.id)])")
        # Only the event's id is past the render: the heartbeats' are before it.
        assert [kind for kind, at in frames if at > rendered] == [event]
        page.route(
            lambda found: found == origin.url + target,
            lambda route: route.fulfill(status=HTTPStatus.OK, content_type="text/html; charset=utf-8", body=cached),
        )
        page.click("#link")
        until_ended(page, path_of(target), 1)
        page.wait_for_timeout(QUIET_MS)
        until_ended(page, card_url(key), 1)

        assert card_text(page, key) == "second"
        assert ended(page, card_url(key)) == ["load", "load"]

    @pytest.mark.spec(REFRESHING)
    @pytest.mark.timeout(60)
    def test_a_render_as_old_as_the_last_id_is_not_refreshed(self, audited: Page, origin: Worker) -> None:
        page = audited
        key = str(create_note(origin))
        start, target = pages("boosted navigation", key)
        held = Held(page, origin.url + target)
        open_live(page, origin, start)
        rename(origin, key, "second")
        until_ended(page, card_url(key), 1)
        last = "() => lf.streams.at(-1).frames.at(-1).id"
        last_id = page.evaluate(last)

        page.click("#link")
        held.release(last_id)
        until_ended(page, path_of(target), 1)
        page.wait_for_timeout(QUIET_MS)

        assert page.evaluate(last) == last_id
        assert card_text(page, key) == "second"
        assert ended(page, card_url(key)) == ["load"]

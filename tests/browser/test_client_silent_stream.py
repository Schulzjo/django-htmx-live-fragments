"""A silent stream: the client replaces an open stream on which nothing has arrived for twice
`HEARTBEAT_SECONDS`, and a connect that has neither opened nor been refused for that long,
its own or EventSource's retry, at once and with the `since` its elements call for then
(docs/spec/client.md#reconnecting, "silent stream").

Pages are served with a heartbeat every second, so the limit is 2 s. The fault-injected
tests put Toxiproxy between the browser and the worker: a stall keeps every connection
open and lets nothing through until it is healed, and a cut closes each a second after its
traffic stopped. The others hold a stream request in `page.route`, accepted and never answered.
Every page is audited when the test ends: one stream open, never two refreshes of one ref
in flight.
"""

from __future__ import annotations

import itertools
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.browser.probes import NO_JITTER
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import shown
from tests.browser.streams import HEARTBEAT_SECONDS
from tests.browser.streams import HELPERS
from tests.browser.streams import STREAM_PATH
from tests.browser.streams import Streams
from tests.browser.streams import at_of
from tests.browser.streams import heartbeat
from tests.browser.streams import insert
from tests.browser.streams import last_id_before
from tests.browser.streams import next_heartbeat
from tests.browser.streams import opened
from tests.browser.streams import ref
from tests.browser.streams import refs_of
from tests.browser.streams import render_probe
from tests.browser.streams import served
from tests.browser.streams import since_of
from tests.browser.streams import streams
from tests.sse import now_ms
from tests.workers import Worker
from tests.workers import create_note
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

    from tests.toxiproxy import Proxy

RECONNECTING = "client.md#reconnecting"
LIFECYCLE = "stream.md#stream-lifecycle"
# Twice the heartbeat: how long a stream or a connect may stay silent.
LIMIT_MS = 2 * HEARTBEAT_SECONDS * 1000
# A timer never fires early; the page takes a few milliseconds between the probe's record and the client's.
EARLY_MS = 50
# A loaded runner runs a timer late.
LATE_MS = 1000
# Under Playwright's clock, what a timer fired in one task measures: rounding, no lateness.
EXACT_MS = 5
# Any jitter the client might add to a replacement, halfway through its range.
MIDDLE_RANDOM = "Math.random = () => 0.5;"
# Publishes well inside a heartbeat of each other.
PUBLISH_EVERY_MS = 400
# How long after its traffic stops a cut connection is closed: well past the last frame, so
# a limit counted from that frame ends long before one counted from the `error`.
CUT_MS = 1000


@pytest.fixture(scope="module")
def beating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("beating"), "beating", heartbeat()) as url:
        yield url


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


class Retries:
    """Holds every native retry of a stream, accepted and never answered; answers the first
    stream request with `first`'s body if given; and lets the others through. A retry is
    told by its URL, its stream's own: routing sees no `Last-Event-ID` in Chromium."""

    def __init__(self, page: Page, first: Callable[[], str] | None = None) -> None:
        self.first = first
        self.held: list[Route] = []
        self.urls: list[str] = []
        page.route(lambda url: urlsplit(url).path == STREAM_PATH, self._route)

    def _route(self, route: Route) -> None:
        url = route.request.url
        if url in self.urls:
            self.held.append(route)
        elif not self.urls and self.first is not None:
            route.fulfill(status=HTTPStatus.OK, content_type="text/event-stream", body=self.first())
        else:
            route.continue_()
        self.urls.append(url)


def created(page: Page, count: int, timeout: float = SCRIPT_MS) -> list[dict[str, Any]]:
    page.wait_for_function("(count) => lf.streams.length >= count", arg=count, timeout=timeout)
    return streams(page)


def last_frame(stream: dict[str, Any]) -> dict[str, Any]:
    frame: dict[str, Any] = stream["frames"][-1]
    return frame


def within_limit(after: float) -> bool:
    """Whether a stream was replaced `after` ms past the moment its limit counts from."""
    return LIMIT_MS - EARLY_MS <= after < LIMIT_MS + LATE_MS


def cut(proxy: Proxy, milliseconds: int) -> None:
    """Nothing passes either way, and each connection is closed `milliseconds` after the
    toxic was added (Toxiproxy's `timeout` toxic)."""
    for stream in ("upstream", "downstream"):
        body = {
            "name": f"cut-{stream}",
            "type": "timeout",
            "stream": stream,
            "toxicity": 1.0,
            "attributes": {"timeout": milliseconds},
        }
        proxy.api.request("POST", f"/proxies/{proxy.name}/toxics", body)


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


def shows(page: Page, pk: int, title: str) -> None:
    page.wait_for_function(
        """([pk, title]) => document.querySelector(`[data-lf-fragment="testapp.note"][data-lf-key="${pk}"]`)
          ?.textContent.trim() === title""",
        arg=[str(pk), title],
        timeout=SCRIPT_MS,
    )


def open_through(page: Page, origin: Worker, proxy: Proxy, pk: int) -> None:
    """Opens the live page of note `pk` through `proxy`, once its stream has had a heartbeat."""
    Probes(page, origin.url)
    page.add_init_script(NO_JITTER)
    page.goto(f"{proxy.url_for(origin.url)}/live/?note={pk}")
    opened(page, 1)
    next_heartbeat(page)


# Fault-injected: Toxiproxy between the browser and the worker.


@pytest.mark.spec(RECONNECTING)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("silent stream")
@pytest.mark.timeout(60)
def test_silent_stream(audited: Page, origin: Worker, browser_proxy: Callable[[str], Proxy]) -> None:
    pk = create_note(origin)
    proxy = browser_proxy(origin.url)
    open_through(audited, origin, proxy, pk)

    proxy.stall()
    # Published while the stream is silent: only a new stream's catch-up brings it.
    title = rename(origin, pk)
    # Its replacement's request goes into the stall too: the connect is never answered, and
    # is requested again. Healed, the proxy passes on what it held or drops it, so the
    # connect made last opens, or is requested again once more and that one opens.
    created(audited, 3)
    proxy.heal()
    opened(audited, 2)
    shows(audited, pk, title)
    found = streams(audited)

    silent, *connects = found
    assert len(connects) >= len(["never answered", "opened"])
    assert within_limit(connects[0]["created"] - last_frame(silent)["at"])
    assert silent["closed"] is not None
    assert silent["closed"] <= connects[0]["created"]
    for unanswered, again in itertools.pairwise(connects):
        assert unanswered["opened"] is None
        assert within_limit(again["created"] - unanswered["created"])
        assert unanswered["closed"] is not None
        assert unanswered["closed"] <= again["created"]
    assert connects[-1]["opened"] is not None
    # No element is new: each resumes from the last id the silent stream delivered.
    assert {since_of(connect) for connect in connects} == {int(last_frame(silent)["id"])}
    assert refs_of(connects[-1]) == [f"testapp.note:{pk}"]


@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("silent stream")
@pytest.mark.timeout(60)
def test_a_dropped_stream_whose_retry_never_opens_is_replaced_after_its_error(
    audited: Page, origin: Worker, browser_proxy: Callable[[str], Proxy]
) -> None:
    pk = create_note(origin)
    proxy = browser_proxy(origin.url)
    retries = Retries(audited)
    open_through(audited, origin, proxy, pk)

    # The connection closes a second after its traffic stops: EventSource retries it after
    # the stream's `retry:`, and that retry, if it comes in time, is held.
    cut(proxy, CUT_MS)
    audited.wait_for_function("() => lf.streams[0].errors.length > 0", timeout=SCRIPT_MS)
    proxy.heal()
    title = rename(origin, pk)
    found = created(audited, 2)
    opened(audited, 2)
    shows(audited, pk, title)
    found = streams(audited)

    assert len(found) == len(["dropped", "replacement"])
    dropped, replacement = found
    (error,) = dropped["errors"]
    assert error["state"] == 0  # EventSource.CONNECTING
    assert error["at"] - last_frame(dropped)["at"] >= CUT_MS - EARLY_MS
    assert within_limit(replacement["created"] - error["at"])
    assert dropped["closed"] is not None
    assert dropped["closed"] <= replacement["created"]
    assert since_of(replacement) == int(last_frame(dropped)["id"])
    assert len(retries.held) <= 1


# A connect held by the test.


@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("silent stream")
def test_a_native_retry_accepted_and_never_answered_is_replaced(probes: Probes) -> None:
    a = probes.new()
    heartbeat_ids: list[int] = []

    def ends_after_a_heartbeat() -> str:
        # Opens, sends a heartbeat with an id after the render, and ends: EventSource retries
        # after 200 ms, and that retry is held.
        heartbeat_ids.append(now_ms())
        return f"retry: 200\n\nid: {heartbeat_ids[0]}\nevent: heartbeat\ndata: \n\n"

    retries = Retries(probes.page, ends_after_a_heartbeat)
    open_page(probes, f=[a])
    page_at = at_of(probes.page, a)
    found = opened(probes.page, 2)
    # Published before the replacement asked for its catch-up.
    probes.publish(a)
    probes.page.wait_for_function(f"() => lf.W('{a}').querySelector(':scope > .n')?.textContent === '1'")
    found = streams(probes.page)

    assert len(found) == len(["dropped", "replacement"])
    dropped, replacement = found
    assert len(retries.held) == 1
    (error,) = dropped["errors"]
    assert error["state"] == 0  # EventSource.CONNECTING
    assert within_limit(replacement["created"] - error["at"])
    assert dropped["closed"] is not None
    assert dropped["closed"] <= replacement["created"]
    (heartbeat_id,) = heartbeat_ids
    assert since_of(replacement) == heartbeat_id > page_at
    assert refs_of(replacement) == [ref(a)]
    assert shown(probes.page, a) == "1"


@pytest.mark.spec(RECONNECTING)
def test_a_connect_never_answered_is_requested_again_after_the_limit_without_backoff(probes: Probes) -> None:
    a = probes.new()
    held = Streams(probes.page)
    held.holding = True
    # Each limit's timer fires within a jump of Playwright's clock, at its exact time.
    probes.page.clock.install()
    probes.page.add_init_script(MIDDLE_RANDOM)
    probes.open(probes.path(client="head", f=[a]))
    held.wait()

    for count in range(2, 5):
        # The fourth goes through.
        held.holding = count < 4  # noqa: PLR2004
        probes.page.clock.run_for(LIMIT_MS + LIMIT_MS // 4)
        created(probes.page, count)
        if held.holding:
            held.wait(count)
    found = opened(probes.page, 1)

    assert len(found) == len(["never answered"] * 3 + ["opened"])
    assert [stream["opened"] for stream in found[:3]] == [None, None, None]
    for before, after in itertools.pairwise(found):
        # Requested again at the limit and at once, with no delay, random or growing, anywhere.
        assert after["created"] - before["created"] == pytest.approx(LIMIT_MS, abs=EXACT_MS)
        assert before["closed"] is not None
        assert 0 <= after["created"] - before["closed"] < EXACT_MS
    # No stream on the page has opened: each resumes from the page's render.
    assert {since_of(stream) for stream in found} == {at_of(probes.page, a)}


@pytest.mark.spec(RECONNECTING)
def test_the_old_half_of_a_handover_stays_open_while_its_new_half_is_requested_again(probes: Probes) -> None:
    a, x = probes.new(), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[a])
    html = render_probe(probes.page, x)
    beat = next_heartbeat(probes.page)

    held.holding = True
    # Newer than the last id when the handover starts, older than it 2 s later.
    insert(probes.page, html, at=beat + 500)
    held.wait()
    held.holding = False
    found = opened(probes.page, 2)
    probes.page.wait_for_function("() => lf.streams[0].closed !== null", timeout=SCRIPT_MS)
    found = streams(probes.page)

    assert len(found) == len(["old", "never answered", "new"])
    old, unanswered, new = found
    assert unanswered["opened"] is None
    assert within_limit(new["created"] - unanswered["created"])
    assert unanswered["closed"] is not None
    assert unanswered["closed"] <= new["created"]
    # Open until the new stream opened.
    assert old["closed"] >= new["opened"]
    assert refs_of(unanswered) == refs_of(new) == [ref(a), ref(x)]
    # Each with the `since` its elements called for when it was made.
    assert since_of(unanswered) == last_id_before(probes.page, 1) < at_of(probes.page, x)
    assert since_of(new) == at_of(probes.page, x) < last_id_before(probes.page, 2)


@pytest.mark.spec(RECONNECTING)
def test_a_connect_that_fails_before_any_answer_is_replaced_after_its_error(probes: Probes) -> None:
    a = probes.new()
    first: list[Route] = []

    def fail_the_first(route: Route) -> None:
        if first:
            route.continue_()
        else:
            first.append(route)

    probes.page.route(lambda url: urlsplit(url).path == STREAM_PATH, fail_the_first)
    probes.page.add_init_script(MIDDLE_RANDOM)
    probes.open(probes.path(client="head", f=[a]))
    probes.page.wait_for_function("() => lf.streams.length > 0", timeout=SCRIPT_MS)
    # A second without an answer, then the connection fails: EventSource retries it itself
    # after its default reconnection time, 3 s or more, so the client's limit comes first.
    probes.page.wait_for_timeout(LIMIT_MS / 2)
    (held,) = first
    held.abort("connectionreset")
    found = opened(probes.page, 1)

    assert len(found) == len(["failed", "replacement"])
    failed, replacement = found
    assert failed["opened"] is None
    (error,) = failed["errors"]
    assert error["state"] == 0  # EventSource.CONNECTING
    assert within_limit(replacement["created"] - error["at"])
    assert failed["closed"] is not None
    assert since_of(replacement) == since_of(failed) == at_of(probes.page, a)


@pytest.mark.spec(RECONNECTING)
def test_a_stream_that_hears_only_refreshes_is_not_replaced(probes: Probes) -> None:
    a = probes.new()
    open_page(probes, f=[a])

    # The stream sends no heartbeat while publishes keep coming within one.
    publishes = 0
    while publishes * PUBLISH_EVERY_MS < LIMIT_MS * 5 / 2:
        probes.publish(a)
        publishes += 1
        probes.page.wait_for_timeout(PUBLISH_EVERY_MS)
    found = streams(probes.page)
    now = probes.page.evaluate("performance.now()")

    assert len(found) == 1
    assert found[0]["closed"] is None
    # Longer than the limit without a heartbeat, refreshes arriving all along.
    beats = [frame["at"] for frame in found[0]["frames"] if frame["type"] == "heartbeat"]
    assert max(after - before for before, after in itertools.pairwise([*beats, now])) > LIMIT_MS + LATE_MS
    assert [frame["type"] for frame in found[0]["frames"]].count("refresh") >= publishes / 2


@pytest.mark.spec(RECONNECTING)
def test_a_stream_that_hears_heartbeats_is_not_replaced(probes: Probes) -> None:
    a = probes.new()
    open_page(probes, f=[a])

    # Two and a half times the limit, a heartbeat every second.
    probes.page.wait_for_timeout(LIMIT_MS * 5 / 2)
    found = streams(probes.page)

    assert len(found) == 1
    assert found[0]["closed"] is None
    assert len(found[0]["frames"]) >= LIMIT_MS * 2 / 1000

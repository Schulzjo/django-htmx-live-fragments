"""A refused stream, navigation and the back/forward cache: the client reopens a stream that
answered anything but a 200 after a random, growing delay, closes the stream on `pagehide`
without counting it as an error, and opens one at once when the page comes back from the
back/forward cache (docs/spec/client.md#reconnecting).

A refusal is a proxy's 502, answered in front of the worker by `page.route`; where routing
would keep Chromium from caching the page, the first stream is sent to a path that answers
404 instead (`window.lfStreamUrl`). Pages are served by a worker of this module with a
heartbeat every second, so the last id passes a render within a second. Every page is
audited when the test ends: one stream open, never two refreshes of one ref in flight.
"""

from __future__ import annotations

import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.browser.probes import NO_JITTER
from tests.browser.probes import QUIET_MS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import requests
from tests.browser.probes import shown
from tests.browser.streams import HELPERS
from tests.browser.streams import LONG_HEARTBEAT_SECONDS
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

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import BrowserType
    from playwright.sync_api import Page
    from playwright.sync_api import Route

RECONNECTING = "client.md#reconnecting"
LIFECYCLE = "stream.md#stream-lifecycle"
# A reopen's delay: a random 1 to 10 s, doubled after each consecutive refusal, up to 60 s.
FIRST_REOPEN_MS = (1000, 10_000)
REOPEN_CAP_MS = 60_000
# `Math.random` at each end of its range, and in between for a delay long enough to act in.
RANDOM = {"low": 0.0, "high": 0.999, "middle": 0.3}
# How far a reopen may be from its delay: the network and a loaded runner take some of it.
REOPEN_SLACK_MS = 500
# Under Playwright's clock, only the steps the test takes in between.
CLOCK_SLACK_MS = 300
# "At once": well inside the shortest reopen delay.
AT_ONCE_MS = 900
# Rotations 4 to 6 s apart (±20%), longer than twice the heartbeat, as settings.md requires.
ROTATING_MAX_AGE = 5
# The server closes a rotated stream 10 s after `rotate` if the client hasn't (stream.md).
ROTATE_CLOSE_MS = 10_000
# Records each `pageshow` and `pagehide`, with `persisted` and when.
PAGE_EVENTS = """
window.lfPage = [];
for (const type of ['pageshow', 'pagehide']) {
  addEventListener(type, (e) => lfPage.push({type, persisted: e.persisted, at: performance.now()}));
}
"""


# What each page did from the first refusal of a stream or from `pagehide`, whichever came
# first, until `pagehide`, kept in `sessionStorage` for the page after it: Playwright reports neither a console message
# nor a request of a page that is leaving.
LEAVING = """
(() => {
  const events = [];
  let leaving = false;
  const keep = () => {
    const kept = JSON.parse(sessionStorage.getItem('lfLeaving') ?? '[]');
    sessionStorage.setItem('lfLeaving', JSON.stringify([...kept, events]));
  };
  const error = console.error;
  console.error = (...args) => {
    if (leaving) events.push('console.error');
    return error.apply(console, args);
  };
  const Probed = window.EventSource;
  window.EventSource = class extends Probed {
    constructor(...args) {
      if (leaving) events.push('a stream');
      super(...args);
      this.addEventListener('error', () => {
        if (this.readyState !== Probed.CLOSED || leaving) return;
        leaving = true;
        events.push('refused');
      });
    }
  };
  // Before the client's own listener, added once the page has loaded.
  addEventListener('pagehide', () => {
    leaving = true;
    keep();
  });
})();
"""


def reopen_ms(end: str, refusals: int) -> list[float]:
    """Each reopen's delay after `refusals` consecutive refusals, with `Math.random` at `end`."""
    low, high = FIRST_REOPEN_MS
    first = low + RANDOM[end] * (high - low)
    return [min(first * 2**n, REOPEN_CAP_MS) for n in range(refusals)]


@pytest.fixture(scope="module")
def beating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("beating"), "beating", heartbeat()) as url:
        yield url


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A worker whose heartbeat outlasts what a test holds, or runs on Playwright's clock."""
    with served(
        tmp_path_factory.mktemp("steady"), "steady", heartbeat(HEARTBEAT_SECONDS=LONG_HEARTBEAT_SECONDS)
    ) as url:
        yield url


@pytest.fixture(scope="module")
def rotating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("rotating"), "rotating", heartbeat(STREAM_MAX_AGE=ROTATING_MAX_AGE)) as url:
        yield url


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    page.add_init_script(HELPERS)
    yield page
    audit(page)


@pytest.fixture
def probes(audited: Page, beating: str) -> Probes:
    return Probes(audited, beating)


@pytest.fixture
def steady_probes(audited: Page, steady: str) -> Probes:
    return Probes(audited, steady)


class Answers:
    """Answers the page's stream requests in order: a status refuses one as a proxy would, a
    function gives an event stream's whole body when the request comes, and `None`, or a
    request past the list, reaches the worker."""

    def __init__(self, page: Page, *answers: int | Callable[[], str] | None) -> None:
        self.answers = list(answers)
        self.urls: list[str] = []
        page.route(lambda url: urlsplit(url).path == STREAM_PATH, self._route)

    def _route(self, route: Route) -> None:
        count = len(self.urls)
        self.urls.append(route.request.url)
        answer = self.answers[count] if count < len(self.answers) else None
        if answer is None:
            route.continue_()
        elif isinstance(answer, int):
            route.fulfill(status=answer, body=HTTPStatus(answer).phrase)
        else:
            route.fulfill(status=HTTPStatus.OK, content_type="text/event-stream", body=answer())


def refused(page: Page, index: int) -> None:
    page.wait_for_function("(index) => lf.streams[index]?.refused != null", arg=index, timeout=SCRIPT_MS)


def created(page: Page, count: int) -> None:
    page.wait_for_function("(count) => lf.streams.length >= count", arg=count, timeout=SCRIPT_MS)


def open_refused(probes: Probes, keys: list[str], end: str, link: str = "") -> None:
    """Opens a probe page with the client and `Math.random` at `end`, once its first stream was refused."""
    probes.page.add_init_script(f"Math.random = () => {RANDOM[end]};")
    probes.open(probes.path(client="head", f=keys, link=link))
    refused(probes.page, 0)


def refreshed_after(page: Page, key: str, after: float) -> None:
    """Waits for a refresh of `key` sent after `after`, and for its swap."""
    page.wait_for_function(
        """([key, after]) => lf.refreshesOf(key).some((r) => r.sent > after && r.ended === 'load')""",
        arg=[key, after],
        timeout=SCRIPT_MS,
    )


def reopened_after(found: list[dict[str, Any]], index: int) -> float:
    """How long after stream `index` was refused the next one was created."""
    after: float = found[index + 1]["created"] - found[index]["refused"]
    return after


# A refused stream.


@pytest.mark.spec(RECONNECTING)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("refused stream")
def test_refused_stream(probes: Probes) -> None:
    a = probes.new()
    Answers(probes.page, HTTPStatus.BAD_GATEWAY)
    open_refused(probes, [a], "middle")
    page_at = at_of(probes.page, a)

    # Published while no stream is open: only the reopen's catch-up brings it.
    probes.publish(a)
    found = opened(probes.page, 1)
    refreshed_after(probes.page, a, found[1]["opened"])
    found = streams(probes.page)

    assert len(found) == len(["refused", "reopened"])
    assert found[1]["opened"] is not None
    assert reopened_after(found, 0) == pytest.approx(reopen_ms("middle", 1)[0], abs=REOPEN_SLACK_MS)
    assert refs_of(found[1]) == [ref(a)]
    assert since_of(found[1]) == since_of(found[0]) == page_at
    assert shown(probes.page, a) == "1"


@pytest.mark.spec(RECONNECTING)
@pytest.mark.parametrize("end", ["low", "high"])
@pytest.mark.timeout(60)
def test_a_refused_stream_is_reopened_after_a_growing_delay(probes: Probes, end: str) -> None:
    refusals = 5
    delays = reopen_ms(end, refusals)
    a = probes.new()
    Answers(probes.page, *[HTTPStatus.BAD_GATEWAY] * refusals)
    probes.page.clock.install()
    open_refused(probes, [a], end)

    for index, delay in enumerate(delays):
        refused(probes.page, index)
        probes.page.clock.run_for(round(delay) + 1000)
        created(probes.page, index + 2)
    found = opened(probes.page, 1)

    assert [found[index]["refused"] is not None for index in range(refusals)] == [True] * refusals
    assert found[refusals]["opened"] is not None
    intervals = [reopened_after(found, index) for index in range(refusals)]
    assert intervals == pytest.approx(delays, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(RECONNECTING)
@pytest.mark.spec(LIFECYCLE)
def test_a_stream_that_opened_resets_the_count_and_its_refused_retry_resumes_from_the_last_id(
    probes: Probes,
) -> None:
    a = probes.new()
    heartbeat_ids: list[int] = []

    def ends_after_a_heartbeat() -> str:
        # Opens, sends a heartbeat with an id after the render, and ends: EventSource retries
        # after 200 ms, and that retry is refused.
        heartbeat_ids.append(now_ms())
        return f"retry: 200\n\nid: {heartbeat_ids[0]}\nevent: heartbeat\ndata: \n\n"

    refuse = HTTPStatus.BAD_GATEWAY
    Answers(probes.page, refuse, refuse, ends_after_a_heartbeat, refuse)
    open_refused(probes, [a], "low")
    refused(probes.page, 2)
    found = opened(probes.page, 2)

    (heartbeat_id,) = heartbeat_ids
    first = reopen_ms("low", 1)[0]
    # The third refusal follows a stream that opened: the delay starts from the first again.
    assert [reopened_after(found, index) for index in range(3)] == pytest.approx(
        [first, first * 2, first], abs=REOPEN_SLACK_MS
    )
    assert found[2]["frames"][0]["id"] == str(heartbeat_id)
    assert since_of(found[3]) == heartbeat_id > at_of(probes.page, a)


@pytest.mark.spec(RECONNECTING)
def test_a_set_change_while_a_reopen_is_pending_opens_at_once_and_the_timer_opens_nothing_more(
    steady_probes: Probes,
) -> None:
    probes = steady_probes
    a, x = probes.new(), probes.new()
    Answers(probes.page, HTTPStatus.BAD_GATEWAY)
    probes.page.clock.install()
    open_refused(probes, [a], "high")
    html = render_probe(probes.page, x)

    insert(probes.page, html)
    # Past the fragment set's 50 ms debounce, far short of the reopen's 10 s.
    probes.page.clock.run_for(100)
    found = opened(probes.page, 1)
    at_change = found[1]["created"] - found[0]["refused"]
    probes.page.clock.run_for(round(reopen_ms("high", 1)[0]) + 1000)
    probes.page.wait_for_timeout(QUIET_MS)
    found = streams(probes.page)

    assert at_change < AT_ONCE_MS
    assert refs_of(found[1]) == [ref(a), ref(x)]
    assert len(found) == len(["refused", "opened by the change"])
    assert probes.page.evaluate("lf.openStreams()") == 1


@pytest.mark.spec(RECONNECTING)
def test_a_refusal_while_a_reopen_is_pending_reschedules_it_after_the_doubled_delay(probes: Probes) -> None:
    a, x = probes.new(), probes.new()
    refuse = HTTPStatus.BAD_GATEWAY
    Answers(probes.page, refuse, refuse)
    probes.page.clock.install()
    open_refused(probes, [a], "middle")
    html = render_probe(probes.page, x)

    # The change opens a stream at once, before the first reopen falls due, and it is refused too.
    insert(probes.page, html)
    probes.page.clock.run_for(100)
    refused(probes.page, 1)
    first, second = reopen_ms("middle", 2)
    probes.page.clock.run_for(round(second) + 1000)
    found = opened(probes.page, 1)

    assert found[1]["refused"] - found[0]["refused"] < first
    assert reopened_after(found, 1) == pytest.approx(second, abs=CLOCK_SLACK_MS)
    assert len(found) == len(["refused", "opened by the change, refused", "reopened"])


@pytest.mark.spec(RECONNECTING)
def test_pagehide_cancels_a_pending_reopen(probes: Probes) -> None:
    a = probes.new()
    Answers(probes.page, HTTPStatus.BAD_GATEWAY)
    probes.page.clock.install()
    open_refused(probes, [a], "low")

    # Dispatched by the test: a page that really leaves takes its timers with it.
    probes.page.evaluate("() => dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
    probes.page.clock.run_for(round(reopen_ms("low", 1)[0]) + 1000)
    probes.page.wait_for_timeout(QUIET_MS)

    assert len(streams(probes.page)) == 1
    # The page is back: a stream for its fragments, which the audit expects.
    probes.page.evaluate("() => dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    opened(probes.page, 1)


@pytest.mark.spec(RECONNECTING)
def test_a_refused_handover_closes_the_old_stream_and_reopens_from_its_new_elements(probes: Probes) -> None:
    a, x = probes.new(), probes.new()
    held = Streams(probes.page)
    open_page(probes, f=[a], init=f"Math.random = () => {RANDOM['middle']};")
    html = render_probe(probes.page, x)

    held.holding = True
    insert(probes.page, html)
    held.wait()
    # The old stream, still open, moves the last id past the new element's `data-lf-at`.
    next_heartbeat(probes.page)
    held.refuse()
    refused(probes.page, 1)
    # A DOM change that leaves the fragment set as the refused stream had it opens nothing.
    probes.page.evaluate("() => document.body.append(document.createElement('p'))")
    found = opened(probes.page, 2)

    assert found[1]["refused"] is not None
    assert found[0]["closed"] is not None
    assert 0 <= found[0]["closed"] - found[1]["refused"] < AT_ONCE_MS
    assert reopened_after(found, 1) == pytest.approx(reopen_ms("middle", 1)[0], abs=REOPEN_SLACK_MS)
    assert refs_of(found[2]) == [ref(a), ref(x)]
    assert since_of(found[2]) == at_of(probes.page, x) < last_id_before(probes.page, 2)


@pytest.mark.spec(RECONNECTING)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("refused rotation")
@pytest.mark.timeout(45)
def test_refused_rotation(audited: Page, rotating: str) -> None:
    probes = Probes(audited, rotating)
    a = probes.new()
    Answers(audited, None, HTTPStatus.BAD_GATEWAY)
    open_page(probes, f=[a], init=f"Math.random = () => {RANDOM['middle']};")

    refused(audited, 1)
    # Published while no stream is open: only the reopen's catch-up brings it.
    probes.publish(a)
    found = opened(audited, 2, timeout=ROTATE_CLOSE_MS)
    refreshed_after(audited, a, found[2]["opened"])
    found = streams(audited)

    assert "rotate" in frame_types(found[0])
    # Closed by the client at the refusal, not by the server 10 s after `rotate`, so its
    # native retry can't open a second stream next to the reopen.
    assert found[0]["closed"] is not None
    assert 0 <= found[0]["closed"] - found[1]["refused"] < AT_ONCE_MS
    assert reopened_after(found, 1) == pytest.approx(reopen_ms("middle", 1)[0], abs=REOPEN_SLACK_MS)
    assert refs_of(found[2]) == [ref(a)]
    assert since_of(found[2]) == last_id_before(audited, 2)
    assert all(request["sent"] > found[2]["opened"] for request in requests(audited, a))


def frame_types(stream: dict[str, Any]) -> list[str]:
    return [frame["type"] for frame in stream["frames"]]


# Navigation and the back/forward cache.


@pytest.mark.spec(RECONNECTING)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("navigation")
def test_navigation(probes: Probes, browser_name: str) -> None:
    keys = [probes.new() for _ in range(6)]
    paths = [probes.path(client="head", f=[keys[-1]])]
    for key in reversed(keys[:-1]):
        paths.insert(0, probes.path(client="head", f=[key], link=paths[0]))
    stream_requests: list[str] = []
    navigations: list[str] = []
    errors: list[str] = []
    page = probes.page
    page.on("request", lambda request: stream_requests.append(request.url) if STREAM_PATH in request.url else None)
    page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script(LEAVING)
    # A reopen would come 1 s after a refusal: well inside the pause after the last page.
    open_page(probes, init=NO_JITTER, f=[keys[0]], link=paths[1])

    for key in keys[1:]:
        page.click("#link")
        page.wait_for_function(
            "(key) => lf.W(key) !== null && lf.streams.some((s) => s.opened !== null)", arg=key, timeout=SCRIPT_MS
        )
    page.wait_for_timeout(2 * QUIET_MS)

    assert [refs_of({"url": url}) for url in stream_requests] == [[ref(key)] for key in keys]
    left = page.evaluate("JSON.parse(sessionStorage.getItem('lfLeaving') ?? '[]')")

    assert len(navigations) == len(keys)
    assert [refs_of({"url": url}) for url in stream_requests] == [[ref(key)] for key in keys]
    assert errors == []
    # Chromium reports each page leaving as a refused stream, before `pagehide`; the client
    # opens no stream and logs nothing for it.
    if browser_name == "chromium":
        assert ["refused"] in left
    assert [events for events in left if events not in ([], ["refused"])] == []
    assert len(streams(page)) == 1


@pytest.fixture
def cached_page(
    browser_type: BrowserType, browser_type_launch_args: dict[str, Any], browser_context_args: dict[str, Any]
) -> Iterator[Page]:
    """A page of Chromium launched as `channel="chromium"` without `--disable-back-forward-cache`:
    Playwright's default Chromium, Firefox and WebKit never restore a page from the
    back/forward cache (A-076)."""
    browser = browser_type.launch(
        **{
            **browser_type_launch_args,
            "channel": "chromium",
            "ignore_default_args": ["--disable-back-forward-cache"],
        }
    )
    try:
        page = browser.new_context(**browser_context_args).new_page()
        page.add_init_script(HELPERS)
        page.add_init_script(PAGE_EVENTS)
        yield page
        audit(page)
    finally:
        browser.close()


def page_events(page: Page) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = page.evaluate("lfPage")
    return found


@pytest.mark.spec(RECONNECTING)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("back/forward cache")
@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("left", ["with its stream open", "with a reopen pending"])
@pytest.mark.timeout(45)
def test_back_forward_cache(cached_page: Page, beating: str, left: str) -> None:
    page = cached_page
    probes = Probes(page, beating)
    a = probes.new()
    away = probes.path(f=[], away=uuid.uuid4().hex)
    if left == "with its stream open":
        open_page(probes, f=[a], link=away)
        next_heartbeat(page)
    else:
        # The first stream goes to a path that answers 404: refused, its reopen due in 3.7 s.
        page.add_init_script(
            """window.lfStreamUrl = (url) => {
              if (lf.streams.length === 0) url.pathname = '/nothing/';
              return url;
            };"""
        )
        open_refused(probes, [a], "middle", link=away)
    page_at = at_of(page, a)

    page.click("#link")
    page.wait_for_url(lambda url: "away=" in url)
    probes.publish(a)
    page.wait_for_timeout(QUIET_MS)
    page.go_back(wait_until="commit")
    page.wait_for_function("() => lfPage.some((e) => e.type === 'pageshow' && e.persisted)", timeout=SCRIPT_MS)
    # Came back from the back/forward cache: the same document, its scripts not run again.
    events = page_events(page)
    assert [(event["type"], event["persisted"]) for event in events] == [
        ("pageshow", False),
        ("pagehide", True),
        ("pageshow", True),
    ]
    found = opened(page, 2 if left == "with its stream open" else 1)
    reopen = found[-1]
    refreshed_after(page, a, reopen["opened"])
    # Past the reopen the refusal had scheduled, frozen while the page was away.
    page.wait_for_timeout(reopen_ms("middle", 1)[0] + QUIET_MS)
    found = streams(page)

    hidden, shown_again = events[1]["at"], events[2]["at"]
    assert len(found) == len(["left", "opened on return"])
    if left == "with its stream open":
        # `pagehide` closed it.
        assert found[0]["closed"] is not None
        assert found[0]["closed"] >= hidden
        assert since_of(found[1]) == last_id_before(page, 1)
    else:
        assert found[0]["refused"] is not None
        assert since_of(found[1]) == page_at
    assert 0 <= found[1]["created"] - shown_again < AT_ONCE_MS
    assert refs_of(found[1]) == [ref(a)]
    assert shown(page, a) == "1"

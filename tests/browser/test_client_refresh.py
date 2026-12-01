"""The client's refreshes: one in flight and one pending per ref, the result seen on the
element by its request, the 30 s timer, refreshes by hand, and the loop end to end.

Each test reads what the page's XHR probe recorded (`tests/browser/probes.py`), and every
page is audited when the test ends: one stream open, never two refreshes of one ref in
flight. A probe's `.n` is the number of its refresh-view requests the server has seen.
"""

from __future__ import annotations

import json
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.workers import create_note

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Browser
    from playwright.sync_api import Page
    from playwright.sync_api import Request
    from playwright.sync_api import Route

    from tests.workers import Worker

REFRESHING = "client.md#refreshing"
TWO_BEHAVIOURS = "client.md#two-htmx-behaviours-that-shape-it"
# Every jitter at its lower bound, so a publish's refresh leaves at once.
NO_JITTER = "Math.random = () => 0;"
# Long enough for a request the client wrongly sends, or wrongly holds back, to show.
QUIET_MS = 1000
# A pending refresh leaves within milliseconds of the swap before it; a loaded runner, a second.
PROMPT_MS = 3000
# A refresh held in flight for good shows as one that never leaves within this.
HELD_MS = 5000
# The client's timer, after which it ends a refresh's wait itself (client.md#refreshing).
TIMER_MS = 30_000
# The latency `burst` holds each refresh at, above the required 200 ms.
HOLD_SECONDS = 0.25


@pytest.fixture
def audited() -> Iterator[list[Page]]:
    """The pages the test registers, each audited when the test ends (`probes.audit`)."""
    pages: list[Page] = []
    yield pages
    for page in pages:
        audit(page)


@pytest.fixture
def probes(page: Page, live_url: str, audited: list[Page]) -> Probes:
    audited.append(page)
    return Probes(page, live_url)


def open_page(probes: Probes, *, init: str = NO_JITTER, **path: Any) -> None:
    """Opens a probe page with the client, once its stream is open."""
    probes.page.add_init_script(init)
    probes.open(probes.path(client="head", **path))
    probes.page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)


def on_dom_content_loaded(page: Page, script: str) -> None:
    """Runs `script` on `DOMContentLoaded`, after htmx has loaded and before the client starts."""
    page.add_init_script(f"document.addEventListener('DOMContentLoaded', () => {{ {script} }});")


def requests(page: Page, key: str) -> list[dict[str, Any]]:
    """The refresh-view requests of the probe `key`, in the order they were sent."""
    found: list[dict[str, Any]] = page.evaluate("(key) => lf.refreshesOf(key)", key)
    return found


def until_ended(page: Page, key: str, count: int, timeout: float = HELD_MS) -> list[dict[str, Any]]:
    """The requests of `key`, once `count` of them have ended."""
    page.wait_for_function(
        "([key, count]) => lf.refreshesOf(key).filter((r) => r.ended !== null).length >= count",
        arg=[key, count],
        timeout=timeout,
    )
    return requests(page, key)


def until_sent(page: Page, key: str, count: int, timeout: float = HELD_MS) -> list[dict[str, Any]]:
    page.wait_for_function("([key, count]) => lf.refreshesOf(key).length >= count", arg=[key, count], timeout=timeout)
    return requests(page, key)


def shown(page: Page, key: str) -> str | None:
    found: str | None = page.evaluate("(key) => lf.W(key)?.querySelector(':scope > .n')?.textContent ?? null", key)
    return found


def watch(page: Page, key: str) -> None:
    page.evaluate("(key) => { window.lfShown = window.lfShown || {}; window.lfShown[key] = lf.watch(key); }", key)


def watched(page: Page, key: str) -> list[str]:
    found: list[str] = page.evaluate("(key) => window.lfShown[key]", key)
    return found


def ends(found: list[dict[str, Any]]) -> list[str | None]:
    return [request["ended"] for request in found]


# One in flight and one pending.


@pytest.mark.spec("fragments.md#one-render-path")
@pytest.mark.required("two consecutive updates")
def test_two_consecutive_updates_both_land(probes: Probes) -> None:
    key = probes.new(delays=[0, 800, 0])
    open_page(probes, f=[key])
    watch(probes.page, key)

    # Apart: the swapped-in wrapper takes a second update, as the first did.
    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)
    # Close together: the third publish comes while the second's refresh is in flight.
    probes.publish(key)
    until_sent(probes.page, key, 2)
    probes.page.wait_for_timeout(200)
    probes.publish(key)
    until_ended(probes.page, key, 3)
    probes.page.wait_for_timeout(QUIET_MS)

    assert ends(requests(probes.page, key)) == ["load", "load", "load"]
    assert watched(probes.page, key) == ["1", "2", "3"]


@pytest.mark.spec(REFRESHING)
@pytest.mark.spec(TWO_BEHAVIOURS)
def test_events_during_a_refresh_coalesce_into_one_pending(probes: Probes) -> None:
    key = probes.new(delays=[800, 0])
    open_page(probes, f=[key])
    watch(probes.page, key)

    probes.publish(key)
    until_sent(probes.page, key, 1)
    for _ in range(4):
        probes.publish(key)
        probes.page.wait_for_timeout(50)
    assert ends(requests(probes.page, key)) == [None]
    until_ended(probes.page, key, 2)
    probes.page.wait_for_timeout(QUIET_MS)

    # Never triggered while in flight: no request replaced (aborted) another, and the four
    # events left one refresh, sent once the first had ended.
    found = requests(probes.page, key)
    assert ends(found) == ["load", "load"]
    assert found[1]["sent"] >= found[0]["done"]
    assert watched(probes.page, key) == ["1", "2"]


@pytest.mark.spec(REFRESHING)
def test_the_pending_refresh_is_sent_before_the_swap_settles(probes: Probes) -> None:
    # A settle far longer than the gap a pending refresh leaves after the swap: without
    # `htmx.process(el)`, the new wrapper has no trigger listener until it settles.
    settle_ms = 2000
    key = probes.new(delays=[500, 0])
    on_dom_content_loaded(probes.page, f"htmx.config.defaultSettleDelay = {settle_ms};")
    open_page(probes, f=[key])

    probes.publish(key)
    until_sent(probes.page, key, 1)
    probes.publish(key)
    found = until_ended(probes.page, key, 2)

    assert ends(found) == ["load", "load"]
    assert found[1]["sent"] - found[0]["done"] < settle_ms / 2


@pytest.mark.spec(REFRESHING)
def test_a_refresh_inside_the_settle_window_is_sent(probes: Probes) -> None:
    # The ref is idle when the second event arrives, but the wrapper the first swapped in
    # hasn't settled: only `htmx.process(el)` gives it a trigger listener.
    settle_ms = 3000
    key = probes.new()
    on_dom_content_loaded(probes.page, f"htmx.config.defaultSettleDelay = {settle_ms};")
    open_page(probes, f=[key])

    probes.publish(key)
    first = until_ended(probes.page, key, 1)[0]
    probes.publish(key)
    found = until_ended(probes.page, key, 2)

    assert ends(found) == ["load", "load"]
    assert found[1]["sent"] - first["done"] < settle_ms


@pytest.mark.spec(REFRESHING)
def test_a_ref_is_in_flight_until_every_wrapper_of_it_has_its_result(probes: Probes) -> None:
    key = probes.new(delays=[0, 800, 0])
    open_page(probes, f=[key, key])

    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.publish(key)
    found = until_ended(probes.page, key, 4)
    probes.page.wait_for_timeout(QUIET_MS)

    # Each publish refreshes both wrappers; the second publish's pair waits for both of the
    # first's, the slow one (800 ms) included.
    assert ends(requests(probes.page, key)) == ["load"] * 4
    assert min(request["sent"] for request in found[2:]) >= max(request["done"] for request in found[:2])


# The result, on the element, by its request.


@pytest.mark.spec(REFRESHING)
@pytest.mark.spec(TWO_BEHAVIOURS)
def test_a_nested_result_is_seen_after_its_container_swapped(probes: Probes) -> None:
    nested = probes.new(delays=[1000, 0])
    container = probes.new(children=[nested])
    open_page(probes, f=[container])

    probes.publish(nested)
    until_sent(probes.page, nested, 1)
    # The container's refresh swaps while the nested one is in flight, detaching its element:
    # the nested result now reaches only that element.
    probes.publish(container)
    until_ended(probes.page, container, 1)
    probes.publish(nested)
    first = until_ended(probes.page, nested, 1)[0]
    found = until_sent(probes.page, nested, 2, timeout=PROMPT_MS)

    assert first["ended"] == "load"
    assert found[1]["sent"] - first["done"] < PROMPT_MS
    assert ends(until_ended(probes.page, nested, 2)) == ["load", "load"]


@pytest.mark.spec(REFRESHING)
def test_a_container_wait_ignores_a_nested_result(probes: Probes) -> None:
    nested = probes.new()
    # The nested wrapper directly inside the container's, which is so its nearest ancestor.
    container = probes.new(children=[nested], delays=[1000, 0], bare=True)
    open_page(probes, f=[container])

    probes.publish(container)
    until_sent(probes.page, container, 1)
    # The nested refresh swaps inside the container, whose wrapper then gets a second
    # `htmx:afterRequest` as `detail.elt`, carrying the nested request.
    probes.publish(nested)
    until_ended(probes.page, nested, 1)
    probes.page.wait_for_timeout(100)
    probes.publish(container)
    found = until_ended(probes.page, container, 2)

    assert ends(found) == ["load", "load"]
    assert found[1]["sent"] >= found[0]["done"]


# The 30 s timer, under Playwright's clock.


@pytest.mark.spec(REFRESHING)
def test_a_hung_refresh_ends_after_30_s_and_is_aborted(probes: Probes) -> None:
    key = probes.new(delays=[10_000, 0])
    probes.page.clock.install()
    open_page(probes, f=[key])

    probes.publish(key)
    until_sent(probes.page, key, 1)
    probes.page.clock.fast_forward(TIMER_MS - 1000)
    probes.page.wait_for_timeout(200)
    before = ends(requests(probes.page, key))
    probes.page.clock.fast_forward(1000)
    after = ends(until_ended(probes.page, key, 1, timeout=PROMPT_MS))
    # The ref is no longer in flight: the next publish refreshes it.
    probes.publish(key)

    assert (before, after) == ([None], ["abort"])
    assert ends(until_ended(probes.page, key, 2)) == ["abort", "load"]


@pytest.mark.spec(REFRESHING)
def test_a_refresh_cancelled_in_before_request_ends_after_30_s(probes: Probes) -> None:
    key = probes.new()
    probes.page.clock.install()
    # The app cancels the refresh's first request: htmx sends nothing and fires no
    # `htmx:afterRequest`.
    probes.page.add_init_script(
        f"""{{ let cancelled = false;
        document.addEventListener('htmx:beforeRequest', (e) => {{
          if (!cancelled && e.detail.elt.dataset.lfKey === '{key}') {{ cancelled = true; e.preventDefault(); }}
        }}); }}"""
    )
    open_page(probes, f=[key])

    probes.publish(key)
    probes.page.wait_for_timeout(QUIET_MS)
    # While the cancelled refresh holds the ref, this one is pending.
    probes.publish(key)
    probes.page.wait_for_timeout(QUIET_MS)
    assert requests(probes.page, key) == []

    probes.page.clock.fast_forward(TIMER_MS)

    assert ends(until_ended(probes.page, key, 1, timeout=PROMPT_MS)) == ["load"]


@pytest.mark.spec(REFRESHING)
def test_the_timer_aborts_a_request_htmx_forgot(probes: Probes) -> None:
    # The pending refresh is sent on a wrapper processed before it settled; the settle step
    # then makes htmx forget the request, so `htmx:abort` would abort nothing.
    key = probes.new(delays=[300, 10_000, 0])
    probes.page.clock.install()
    open_page(probes, f=[key])

    probes.publish(key)
    until_sent(probes.page, key, 1)
    probes.publish(key)
    until_sent(probes.page, key, 2)
    probes.page.wait_for_timeout(500)
    probes.page.clock.fast_forward(TIMER_MS)

    assert ends(until_ended(probes.page, key, 2, timeout=PROMPT_MS)) == ["load", "abort"]


# By hand.


@pytest.mark.spec(REFRESHING)
@pytest.mark.parametrize("on", ["wrapper", "inside"])
def test_by_hand_joins_the_refresh_in_flight(probes: Probes, on: str) -> None:
    key = probes.new(delays=[800, 0])
    open_page(probes, f=[key])
    watch(probes.page, key)
    target = "lf.W(key)" if on == "wrapper" else "lf.W(key).querySelector('.n')"
    by_hand = f"(key) => {target}.dispatchEvent(new CustomEvent('lf:refresh', {{bubbles: true}}))"

    probes.publish(key)
    until_sent(probes.page, key, 1)
    probes.page.evaluate(by_hand, key)
    probes.page.evaluate(by_hand, key)
    found = until_ended(probes.page, key, 2)
    probes.page.wait_for_timeout(QUIET_MS)
    # Idle, a refresh by hand is sent at once.
    probes.page.evaluate("(key) => htmx.trigger(lf.W(key), 'lf:refresh')", key)
    until_ended(probes.page, key, 3)
    probes.page.wait_for_timeout(QUIET_MS)

    assert found[1]["sent"] >= found[0]["done"]
    assert ends(requests(probes.page, key)) == ["load", "load", "load"]
    assert watched(probes.page, key) == ["1", "2", "3"]


@pytest.mark.spec(REFRESHING)
def test_by_hand_inside_refreshes_the_nearest_wrapper(probes: Probes) -> None:
    nested = probes.new(delays=[800, 0])
    container = probes.new(children=[nested])
    open_page(probes, f=[container])

    probes.publish(nested)
    until_sent(probes.page, nested, 1)
    # On the nested fragment's content: the nested ref, in flight, takes it as its pending refresh.
    probes.page.evaluate(
        "(key) => lf.W(key).querySelector('.n').dispatchEvent(new CustomEvent('lf:refresh', {bubbles: true}))",
        nested,
    )
    found = until_ended(probes.page, nested, 2)
    probes.page.wait_for_timeout(QUIET_MS)

    assert ends(found) == ["load", "load"]
    assert found[1]["sent"] >= found[0]["done"]
    assert requests(probes.page, container) == []


@pytest.mark.spec(REFRESHING)
def test_an_hx_trigger_header_inside_is_a_refresh_by_hand(probes: Probes) -> None:
    key = probes.new(button="trigger=lf:refresh", delays=[0, 800, 0])
    open_page(probes, f=[key])
    click = "(key) => lf.W(key).querySelector('.probe-button').click()"

    # Idle: the button's response triggers `lf:refresh` on the button, inside the wrapper.
    probes.page.evaluate(click, key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)
    # In flight: it becomes the pending refresh.
    probes.publish(key)
    until_sent(probes.page, key, 2)
    probes.page.evaluate(click, key)
    found = until_ended(probes.page, key, 3)
    probes.page.wait_for_timeout(QUIET_MS)

    assert [post["ended"] for post in probes.page.evaluate("lf.posts()")] == ["load", "load"]
    assert ends(requests(probes.page, key)) == ["load", "load", "load"]
    assert found[2]["sent"] >= found[1]["done"]
    assert shown(probes.page, key) == "3"


# App-wide htmx hooks.


@pytest.mark.spec("client.md#the-client")
def test_app_wide_htmx_hooks_apply_to_a_refresh(probes: Probes) -> None:
    key = probes.new()
    headers: list[dict[str, str]] = []

    def record(request: Request) -> None:
        if "/_live/f/" in request.url:
            headers.append(request.headers)

    probes.page.on("request", record)
    probes.page.add_init_script(
        "document.addEventListener('htmx:configRequest', (e) => { e.detail.headers['X-Hook'] = 'hook'; });"
    )
    open_page(probes, f=[key], attrs={"hx-headers": '{"X-Page": "page"}'})

    probes.publish(key)
    until_ended(probes.page, key, 1)

    assert [(sent.get("x-hook"), sent.get("x-page"), sent.get("hx-request")) for sent in headers] == [
        ("hook", "page", "true")
    ]


# The required tests on a bus and end to end.


def note_text(page: Page, key: str) -> str | None:
    found: str | None = page.evaluate("(key) => lf.W(key)?.textContent.trim() ?? null", key)
    return found


@pytest.mark.spec(REFRESHING)
@pytest.mark.required("burst")
@pytest.mark.timeout(60)
def test_burst(page: Page, origin: Worker, audited: list[Page]) -> None:
    audited.append(page)
    probes = Probes(page, origin.url)
    pk = create_note(origin)
    # A string: the pk passes 2**53, past what a JavaScript number holds exactly.
    key = str(pk)

    # Every refresh's response is held 250 ms on its way back, after the server read the
    # note, so the burst's events reach refreshes in flight that rendered a title before "20".
    def held(route: Route) -> None:
        response = route.fetch()
        time.sleep(HOLD_SECONDS)
        route.fulfill(response=response)

    page.route("**/_live/f/**", held)
    page.add_init_script(NO_JITTER)
    probes.open(f"/live/?note={pk}")
    page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)

    # 20 publishes in 100 ms, each its own commit: the note's title goes from "1" to "20". The
    # page posts them, so the test thread stays inside Playwright and the route runs meanwhile.
    status = page.evaluate(
        """(key) => fetch(`/notes/${key}/burst/`, {
          method: 'POST', body: new URLSearchParams({count: '20', over: '100'}),
        }).then((response) => response.status)""",
        key,
    )
    assert status == HTTPStatus.OK
    page.wait_for_function("(key) => lf.W(key)?.textContent.trim() === '20'", arg=key, timeout=10_000)
    page.wait_for_timeout(QUIET_MS)

    found: list[dict[str, Any]] = page.evaluate("(key) => lf.refreshesOf(key)", key)
    assert note_text(page, key) == "20"
    assert {request["ended"] for request in found} == {"load"}


def logged_in(browser: Browser, live_url: str, username: str, audited: list[Page]) -> Probes:
    """A page of its own browser context, logged in as `username`."""
    page = browser.new_context().new_page()
    audited.append(page)
    probes = Probes(page, live_url)
    response = page.request.post(f"{live_url}/users/{username}/login/")
    assert (response.status, response.text()) == (HTTPStatus.OK, "logged in")
    return probes


def create_room(probes: Probes, name: str, members: list[str]) -> int:
    response = probes.page.request.post(f"{probes.live_url}/rooms/", form={"name": name, "members": ",".join(members)})
    assert response.status == HTTPStatus.CREATED
    return int(response.text())


def rename_room(probes: Probes, pk: int, name: str) -> None:
    response = probes.page.request.post(f"{probes.live_url}/rooms/{pk}/rename/", form={"name": name})
    assert (response.status, response.text()) == (HTTPStatus.OK, "renamed")


def room_text(page: Page, pk: int) -> str | None:
    found: str | None = page.evaluate(
        "(pk) => document.querySelector(`[data-lf-fragment='testapp.room'][data-lf-key='${pk}']`)"
        "?.textContent.trim().split('\\n')[0] ?? null",
        pk,
    )
    return found


@pytest.mark.spec("index.md#the-loop")
@pytest.mark.required("two users")
def test_two_users(browser: Browser, live_url: str, audited: list[Page]) -> None:
    alice_name, bob_name = f"alice-{uuid.uuid4().hex[:8]}", f"bob-{uuid.uuid4().hex[:8]}"
    alice = logged_in(browser, live_url, alice_name, audited)
    bob = logged_in(browser, live_url, bob_name, audited)
    shared = create_room(alice, "shared", [alice_name, bob_name])
    private = create_room(alice, "private", [alice_name])
    for user in (alice, bob):
        user.page.add_init_script(NO_JITTER)
        user.open(f"/live/?room={shared}&room={private}")
        user.page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)
    assert (room_text(bob.page, shared), room_text(bob.page, private)) == ("shared", None)

    # Alice posts to both rooms; Bob does nothing.
    rename_room(alice, shared, "shared, after")
    rename_room(alice, private, "private, after")
    bob.page.wait_for_function(
        "(pk) => document.querySelector(`[data-lf-key='${pk}']`)?.textContent.includes('shared, after')",
        arg=shared,
        timeout=HELD_MS,
    )
    alice.page.wait_for_function(
        "(pk) => document.querySelector(`[data-lf-key='${pk}']`)?.textContent.includes('private, after')",
        arg=private,
        timeout=HELD_MS,
    )
    bob.page.wait_for_timeout(QUIET_MS)

    assert (room_text(alice.page, shared), room_text(alice.page, private)) == ("shared, after", "private, after")
    assert room_text(bob.page, shared) == "shared, after"
    # Nothing of Alice's private room reached Bob's page: not its content, not a refresh of
    # it, not a frame naming it.
    private_ref = f"testapp.room:{private}"
    assert "private" not in bob.page.evaluate("document.body.textContent")
    assert bob.page.evaluate("(key) => lf.refreshesOf(key)", str(private)) == []
    frames = bob.page.evaluate("lf.streams.flatMap((s) => s.frames)")
    assert [frame for frame in frames if private_ref in (frame["data"] or "")] == []
    assert [json.loads(frame["data"]) for frame in frames if frame["type"] == "refresh"] == [[f"testapp.room:{shared}"]]

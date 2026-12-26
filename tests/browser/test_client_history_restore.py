"""A history restore: going back under `hx-boost` brings back a snapshot as old as its render,
which no request the client saw rendered, so the client hands its stream over even when the
fragment set is the same, resuming from the restored elements' `data-lf-at`, and refreshes a
restored element marked `data-lf-stale` (docs/spec/client.md#subscribing,
docs/spec/client.md#reconnecting).

Page A shows a fragment, with `hx-boost` and a link to page B, which shows the same one: the
navigation to B changes no ref, so it hands nothing over. The pages are served by a worker of
this module with a heartbeat every second. Every page is audited when the test ends: one
stream open, never two refreshes of one ref in flight.
"""

from __future__ import annotations

import re
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest

from tests.browser.probes import NO_JITTER
from tests.browser.probes import QUIET_MS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import ends
from tests.browser.probes import open_page
from tests.browser.probes import requests
from tests.browser.probes import until_ended
from tests.browser.streams import Streams
from tests.browser.streams import heartbeat
from tests.browser.streams import opened
from tests.browser.streams import refs_of
from tests.browser.streams import served
from tests.browser.streams import since_of
from tests.browser.streams import streams

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

SUBSCRIBING = "client.md#subscribing"
RECONNECTING = "client.md#reconnecting"
VIEW_TRANSITIONS = "htmx.config.globalViewTransitions = true;"
NO_CACHE = "htmx.config.historyCacheSize = 0;"
AT = re.compile(r'data-lf-at="([0-9]+)"')
# Keeps the `data-lf-at` of A's card as rendered, which htmx's cache holds, in `lfRendered`.
RENDERED = "window.lfRendered = document.querySelector('[data-lf-fragment]').dataset.lfAt;"
# The client's first retry of a failed ref, with `Math.random` at 0 (client.md#results).
RETRY_FIRST_MS = 3000
# What an app's listener of `htmx:historyRestore` does to the page: with view transitions,
# htmx 2.0.5 and later fire the event before the restore's swap, so this comes between them.
APP_CHANGES = {
    "a fragment swapped in": (
        "const w = document.querySelector('[data-lf-fragment]'); w.replaceWith(w.cloneNode(true));"
    ),
    "no fragment": "document.body.append(document.createElement('p'));",
}
# A view transition whose swap starts `ms` late, as on a slow device; without view transitions
# in the browser, htmx swaps at once.
SLOW_TRANSITION = """((ms) => {
  const start = document.startViewTransition;
  if (!start) return;
  document.startViewTransition = (swap) => start.call(document, async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
    return swap();
  });
})(%d);"""


@pytest.fixture(scope="module")
def beating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("history"), "history", heartbeat()) as url:
        yield url


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    yield page
    audit(page)


def live_path(*pks: str, link: str | None = None) -> str:
    query = [("note", pk) for pk in pks] + [("boost", "1")] + ([("link", link)] if link is not None else [])
    return "/live/?" + urlencode(query)


def new_note(page: Page, url: str) -> str:
    # A string: the pk passes 2**53, past what a JavaScript number holds exactly.
    pk = str(uuid.uuid4().int % 2**62)
    response = page.request.post(f"{url}/notes/", form={"pk": pk, "title": "first"})
    assert (response.status, response.text()) == (HTTPStatus.CREATED, pk)
    return pk


def rename(page: Page, url: str, pk: str) -> str:
    title = uuid.uuid4().hex
    response = page.request.post(f"{url}/notes/{pk}/rename/", form={"title": title})
    assert (response.status, response.text()) == (HTTPStatus.OK, "renamed")
    return title


def until_shown(page: Page, pk: str, text: str) -> None:
    page.wait_for_function(
        """([pk, text]) => document.querySelector(`[data-lf-fragment="testapp.note"][data-lf-key="${pk}"]`)
          ?.textContent.trim() === text""",
        arg=[pk, text],
        timeout=SCRIPT_MS,
    )


def on_page(page: Page, *, a: bool) -> None:
    """Waits until the page shows A, the one with the link, or B."""
    page.wait_for_function("(a) => (document.getElementById('link') !== null) === a", arg=a, timeout=SCRIPT_MS)


def leave_publish_and_come_back(
    page: Page,
    url: str,
    pk: str,
    config: str,
    go_back: Callable[[], object] | None = None,
) -> str:
    """Opens A, runs `config` there, goes to B, renames the note and sees B's card refreshed,
    then goes back to A, by `go_back` if given. Returns the new title."""
    Probes(page, url)
    page.add_init_script(NO_JITTER)
    page.goto(url + live_path(pk, link=live_path(pk)))
    opened(page, 1)
    page.evaluate(config)

    page.click("#link")
    on_page(page, a=False)
    title = rename(page, url, pk)
    until_shown(page, pk, title)
    # The same fragment on B: nothing was handed over.
    assert len(streams(page)) == 1
    (go_back or page.go_back)()
    on_page(page, a=True)
    return title


class RestoreFromCache:
    """Answers htmx's history-restore request for `path` with `html`, a render from before the
    publish, as a cache in front of the app would; every other request goes through."""

    def __init__(self, page: Page, url: str, path: str) -> None:
        response = page.request.get(url + path)
        assert response.status == HTTPStatus.OK
        self.html = response.text()
        page.route(lambda found: found == url + path, self._route)

    def _route(self, route: Route) -> None:
        if route.request.headers.get("hx-history-restore-request") == "true":
            route.fulfill(status=HTTPStatus.OK, content_type="text/html; charset=utf-8", body=self.html)
        else:
            route.continue_()

    def at(self) -> int:
        (found,) = AT.findall(self.html)
        return int(found)


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("history restore")
@pytest.mark.parametrize("transitions", ["", VIEW_TRANSITIONS], ids=["", "view transitions"])
@pytest.mark.parametrize("source", ["cache", "server"])
def test_history_restore(audited: Page, beating: str, source: str, transitions: str) -> None:
    page = audited
    pk = new_note(page, beating)
    a = live_path(pk, link=live_path(pk))
    if source == "server":
        # A render from before the publish: the server's own would be current anyway.
        cache = RestoreFromCache(page, beating, a)
        config = transitions + NO_CACHE
    else:
        config = transitions
    title = leave_publish_and_come_back(page, beating, pk, config + RENDERED)
    until_shown(page, pk, title)
    found = streams(page)

    restored = cache.at() if source == "server" else int(page.evaluate("lfRendered"))
    assert len(found) == len(["A and B", "the handover after the restore"])
    assert refs_of(found[1]) == refs_of(found[0]) == [f"testapp.note:{pk}"]
    assert since_of(found[1]) == restored


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.parametrize("change", list(APP_CHANGES))
def test_a_change_between_the_restore_event_and_its_swap_still_hands_over(
    audited: Page, beating: str, change: str
) -> None:
    page = audited
    pk = new_note(page, beating)
    listen = f"document.addEventListener('htmx:historyRestore', () => {{ {APP_CHANGES[change]} }});"

    title = leave_publish_and_come_back(page, beating, pk, VIEW_TRANSITIONS + RENDERED + listen)
    until_shown(page, pk, title)
    found = opened(page, 2)

    assert len(found) == len(["A and B", "the handover after the restore"])
    assert since_of(found[1]) == int(page.evaluate("lfRendered"))


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("history restore")
@pytest.mark.parametrize(
    "swap_after",
    [pytest.param(40, id="a run due before the swap"), pytest.param(120, id="a swap later than a run")],
)
def test_a_fragment_that_arrives_before_a_slow_restore_does_not_pass_for_the_restored_one(
    audited: Page, beating: str, swap_after: int
) -> None:
    """The client reads the fragment set between the event and the swap: at 40 ms because a
    change just before going back started its 50 ms, at 120 ms because the swap takes longer."""
    page = audited
    pk = new_note(page, beating)
    listen = f"document.addEventListener('htmx:historyRestore', () => {{ {APP_CHANGES['a fragment swapped in']} }});"

    def change_just_before() -> None:
        page.evaluate(
            """() => new Promise((resolve) => {
              document.body.append(document.createElement('p'));
              setTimeout(() => { history.back(); resolve(); }, 30);
            })"""
        )

    title = leave_publish_and_come_back(
        page,
        beating,
        pk,
        VIEW_TRANSITIONS + SLOW_TRANSITION % swap_after + RENDERED + listen,
        go_back=change_just_before,
    )
    until_shown(page, pk, title)
    found = opened(page, 2)

    assert len(found) == len(["A and B", "the handover after the restore"])
    assert since_of(found[1]) == int(page.evaluate("lfRendered"))


@pytest.mark.spec(SUBSCRIBING)
def test_two_restores_at_once_end_current(audited: Page, beating: str) -> None:
    # From B back to A2 and at once to A1, whose swap comes long after A2's: a run between the
    # two swaps doesn't take A1's fragment for one the client saw rendered.
    page = audited
    pk = new_note(page, beating)
    a2 = live_path(pk, link=live_path(pk))
    a1 = live_path(pk, link=a2)
    slow = """
      window.waits = [];
      const start = document.startViewTransition;
      if (start) document.startViewTransition = (swap) => start.call(document, async () => {
        await new Promise((resolve) => setTimeout(resolve, waits.shift() ?? 0));
        return swap();
      });
    """
    Probes(page, beating)
    page.add_init_script(NO_JITTER)
    page.goto(beating + a1)
    opened(page, 1)
    page.evaluate(VIEW_TRANSITIONS + slow)
    links = "(href) => (document.getElementById('link')?.getAttribute('href') ?? null) === href"
    page.click("#link")
    page.wait_for_function(links, arg=live_path(pk), timeout=SCRIPT_MS)
    page.click("#link")
    on_page(page, a=False)
    title = rename(page, beating, pk)
    until_shown(page, pk, title)

    page.evaluate(
        """async () => {
          waits.push(40, 400);
          const popped = new Promise((resolve) => addEventListener('popstate', resolve, { once: true }));
          history.back();
          await popped;
          history.back();
        }"""
    )
    page.wait_for_function(links, arg=a2, timeout=SCRIPT_MS)
    until_shown(page, pk, title)


@pytest.mark.spec(SUBSCRIBING)
def test_a_restored_wrapper_that_is_a_child_of_the_history_element_hands_over(audited: Page, beating: str) -> None:
    page = audited
    pk = new_note(page, beating)
    # On A, the card moves to the start of `<body>`, which htmx's restore swaps.
    move = "document.body.prepend(document.querySelector('[data-lf-fragment]'));"

    title = leave_publish_and_come_back(page, beating, pk, RENDERED + move)
    until_shown(page, pk, title)
    found = opened(page, 2)

    assert page.evaluate("() => document.body.firstElementChild.hasAttribute('data-lf-fragment')")
    assert len(found) == len(["A and B", "the handover after the restore"])
    assert since_of(found[1]) == int(page.evaluate("lfRendered"))


@pytest.mark.spec(SUBSCRIBING)
def test_a_restore_hands_over_once(audited: Page, beating: str) -> None:
    page = audited
    p, q = new_note(page, beating), new_note(page, beating)
    Probes(page, beating)
    page.add_init_script(NO_JITTER)
    page.goto(beating + live_path(p, q, link=live_path(p, q)))
    opened(page, 1)
    page.click("#link")
    on_page(page, a=False)
    title = rename(page, beating, p)
    until_shown(page, p, title)
    page.go_back()
    on_page(page, a=True)
    until_shown(page, p, title)
    opened(page, 2)

    # q's restored element stays on the page; p's refresh is a DOM change that brings one in.
    title = rename(page, beating, p)
    until_shown(page, p, title)
    page.wait_for_timeout(QUIET_MS)

    assert len(streams(page)) == len(["A and B", "the handover after the restore"])


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("history restore")
def test_a_restore_whose_handover_is_refused_reopens_from_the_restored_elements(audited: Page, beating: str) -> None:
    page = audited
    pk = new_note(page, beating)
    held = Streams(page)

    def hold_and_go_back() -> None:
        held.holding = True
        page.go_back()

    title = leave_publish_and_come_back(page, beating, pk, RENDERED, go_back=hold_and_go_back)
    held.wait()
    # The old stream, still open, has moved the last id past the restored card's render.
    held.refuse()
    until_shown(page, pk, title)
    found = opened(page, 2)

    assert len(found) == len(["A and B", "refused", "reopened"])
    assert found[1]["refused"] is not None
    assert found[0]["closed"] is not None
    assert since_of(found[1]) == since_of(found[2]) == int(page.evaluate("lfRendered"))


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("history restore")
@pytest.mark.parametrize("b", ["the same fragment", "no fragment", "the same fragment, and an app's swap"])
def test_a_restored_stale_fragment_is_refreshed(audited: Page, beating: str, b: str) -> None:
    probes = Probes(audited, beating)
    # Its refresh by hand fails; the retry and every refresh after succeed.
    x = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    shown_on_b = [] if b == "no fragment" else [x]
    open_page(probes, f=[x], body="boost", link=probes.path(f=shown_on_b, body="boost", client="head"))
    page = probes.page
    if b.endswith("an app's swap"):
        # A fragment swapped in between the event and a view transition's swap, which removes it.
        swap = APP_CHANGES["a fragment swapped in"]
        page.evaluate(f"{VIEW_TRANSITIONS} document.addEventListener('htmx:historyRestore', () => {{ {swap} }});")

    page.evaluate("(key) => htmx.trigger(lf.W(key), 'lf:refresh')", x)
    until_ended(page, x, 1)
    assert page.evaluate("(key) => lf.W(key).hasAttribute('data-lf-stale')", x)
    page.click("#link")
    on_page(page, a=False)
    if shown_on_b:
        # The retry swaps B's fragment in, and leaves none pending.
        until_ended(page, x, 2, timeout=SCRIPT_MS)
        assert not page.evaluate("(key) => lf.W(key).hasAttribute('data-lf-stale')", x)
    else:
        # No stream is open on B, and the retry finds no element of the ref to refresh.
        page.wait_for_function("() => lf.openStreams() === 0", timeout=SCRIPT_MS)
        page.wait_for_timeout(RETRY_FIRST_MS + QUIET_MS)
        assert len(requests(page, x)) == 1
    page.go_back()
    on_page(page, a=True)
    # The snapshot kept the mark, and no publish since its render leaves catch-up anything to refresh.
    sent = 1 + len(shown_on_b)
    found = until_ended(page, x, sent + 1, timeout=SCRIPT_MS)

    assert [request["status"] for request in found] == [HTTPStatus.INTERNAL_SERVER_ERROR] + [HTTPStatus.OK] * sent
    assert ends(requests(page, x)) == ["load"] * (sent + 1)
    page.wait_for_function("(key) => !lf.W(key).hasAttribute('data-lf-stale')", arg=x, timeout=SCRIPT_MS)

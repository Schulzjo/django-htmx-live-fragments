"""A boosted link or form inside a fragment lands where the page's others do.

Each test puts the same markup outside every fragment, inside one and inside a nested one,
on a page whose layout sets htmx attributes, and expects the same result: outside, htmx
alone decides. The app's own page is `NEXT`, answered by the test itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.probes import Probes
from tests.browser.probes import open_page

if TYPE_CHECKING:
    from collections.abc import Mapping

    from playwright.sync_api import Page
    from playwright.sync_api import Route

BOOSTED = "client.md#boosted-links-and-forms"
NEXT = '<p id="next">next</p><p id="rest">rest</p>'
SELECTED = '<p id="next">next</p>'
LINK = '<a class="go" href="/next/">next</a>'
FORMS = {
    "link": LINK,
    "get form": '<form action="/next/"><button class="go">next</button></form>',
    "post form": '<form action="/next/" method="post"><button class="go">next</button></form>',
}
PLACES = ["outside", "inside", "nested"]
everywhere = pytest.mark.parametrize("place", PLACES)


class Layout:
    """A page with a layout's attributes, and markup put in one of `PLACES` on it."""

    def __init__(self, page: Page, live_url: str) -> None:
        self.probes = Probes(page, live_url)
        self.page = page
        self.sent: list[str | None] = []
        self.headers: dict[str, str] = {}

    def answer(self, route: Route) -> None:
        self.sent.append(route.request.headers.get("hx-target"))
        route.fulfill(body=NEXT, headers={"Content-Type": "text/html", **self.headers})

    def open(
        self, markup: str, place: str, body: Mapping[str, str], root: Mapping[str, str] | None = None, **plan: Any
    ) -> str:
        """Opens the page and returns the outer fragment's key. `body` is set on `<body>`,
        `root` on `#root`, an element between it and the fragments."""
        inner = self.probes.new()
        outer = self.probes.new(children=[inner], **plan)
        self.page.route("**/next/**", self.answer)
        open_page(self.probes, f=[outer], attrs={"hx-boost": "true", **body})
        self.page.evaluate(
            """([markup, selector, root]) => {
              const parent = document.querySelector(selector);
              for (const [name, value] of Object.entries(root)) {
                document.getElementById('root').setAttribute(name, value);
              }
              parent.insertAdjacentHTML('beforeend', markup);
              htmx.process(parent);
              window.kept = lf.W(document.querySelector('#root > [data-lf-key]').dataset.lfKey);
              window.errors = 0;
              document.addEventListener('htmx:targetError', () => { errors += 1; });
            }""",
            [
                markup,
                {"outside": "#root", "inside": f'[data-lf-key="{outer}"]', "nested": f'[data-lf-key="{inner}"]'}[place],
                dict(root or {}),
            ],
        )
        return outer

    def go(self) -> None:
        """Clicks the link or the form's button, and waits for the swap."""
        self.page.evaluate(
            """async () => {
              const go = document.querySelector('.go');
              const swapped = new Promise((done) => document.addEventListener('htmx:afterSettle', done, {once: true}));
              go.click();
              await lf.within(swapped);
            }"""
        )

    def shown(self) -> dict[str, Any]:
        """What `#main` holds, whether the fragment is still there, untouched, and the path."""
        seen: dict[str, Any] = self.page.evaluate(
            """() => ({
              main: document.getElementById('main')?.innerHTML ?? null,
              kept: window.kept.isConnected,
              path: location.pathname,
            })"""
        )
        return seen


@pytest.fixture
def layout(page: Page, live_url: str) -> Layout:
    return Layout(page, live_url)


@pytest.mark.spec(BOOSTED)
@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
@pytest.mark.required("inheritance, page to boosted link")
@everywhere
@pytest.mark.parametrize("kind", FORMS)
def test_it_swaps_the_page_target(layout: Layout, kind: str, place: str) -> None:
    layout.open(FORMS[kind], place, {"hx-target": "#main"})

    layout.go()

    assert (layout.shown(), layout.sent) == ({"main": NEXT, "kept": True, "path": "/next/"}, ["main"])


@pytest.mark.spec(BOOSTED)
@everywhere
def test_it_takes_the_page_swap_and_select(layout: Layout, place: str) -> None:
    layout.open(LINK, place, {"hx-target": "#main", "hx-swap": "beforeend", "hx-select": "#next"})

    layout.go()

    assert layout.shown() == {"main": f"main{SELECTED}", "kept": True, "path": "/next/"}


@pytest.mark.spec(BOOSTED)
@everywhere
def test_each_attribute_comes_from_the_nearest_element_that_sets_it(layout: Layout, place: str) -> None:
    # The target is the link's own, the swap its parent's, and the select the page's.
    link = '<div hx-swap="beforeend"><a class="go" href="/next/" hx-target="#main">next</a></div>'
    layout.open(link, place, {"hx-target": "#root", "hx-swap": "outerHTML", "hx-select": "#next"})

    layout.go()

    assert layout.shown() == {"main": f"main{SELECTED}", "kept": True, "path": "/next/"}


@pytest.mark.spec(BOOSTED)
@everywhere
@pytest.mark.parametrize("name", ["hx-target", "data-hx-target"])
@pytest.mark.parametrize("value", ["this", "closest #root"])
def test_a_relative_target_of_an_ancestor(layout: Layout, value: str, name: str, place: str) -> None:
    layout.open(LINK, place, {"hx-target": "#main"}, root={name: value})

    layout.go()

    assert layout.page.evaluate("document.getElementById('root').innerHTML") == NEXT
    assert (layout.shown()["main"], layout.sent) == ("main", ["root"])


@pytest.mark.spec(BOOSTED)
@everywhere
def test_a_relative_target_starts_at_the_link(layout: Layout, place: str) -> None:
    layout.open('<a class="go" href="/next/">to <i>here</i></a>', place, {"hx-target": "find i"})

    layout.go()

    assert layout.page.evaluate("document.querySelector('.go > i').innerHTML") == NEXT


@pytest.mark.spec(BOOSTED)
@everywhere
def test_an_ancestor_that_disinherits_the_target_stops_it(layout: Layout, place: str) -> None:
    layout.open(LINK, place, {"hx-target": "#main"}, root={"hx-disinherit": "hx-select hx-target"})

    layout.go()

    # htmx's default for a boosted element: the whole `<body>`.
    assert layout.shown() == {"main": None, "kept": False, "path": "/next/"}


@pytest.mark.spec(BOOSTED)
@everywhere
def test_disabled_inheritance_is_left_to_htmx(layout: Layout, place: str) -> None:
    layout.page.add_init_script(
        "document.addEventListener('DOMContentLoaded', () => { htmx.config.disableInheritance = true; });"
    )
    layout.open(LINK, place, {"hx-target": "#main", "hx-inherit": "hx-boost"})

    layout.go()

    assert layout.shown() == {"main": None, "kept": False, "path": "/next/"}


@pytest.mark.spec(BOOSTED)
@everywhere
def test_the_response_headers_win(layout: Layout, place: str) -> None:
    layout.headers = {"HX-Retarget": "#main", "HX-Reswap": "beforeend", "HX-Reselect": "#next"}
    layout.open(LINK, place, {"hx-target": "#root", "hx-swap": "outerHTML", "hx-select": "#rest"})

    layout.go()

    assert layout.shown() == {"main": f"main{SELECTED}", "kept": True, "path": "/next/"}


@pytest.mark.spec(BOOSTED)
@everywhere
def test_response_handling_wins(layout: Layout, place: str) -> None:
    layout.open(LINK, place, {"hx-target": "#root", "hx-swap": "outerHTML", "hx-select": "#rest"})
    layout.page.evaluate(
        """() => { htmx.config.responseHandling = [
          {code: '...', swap: true, target: '#main', swapOverride: 'beforeend', select: '#next'},
        ]; }"""
    )

    layout.go()

    assert layout.shown() == {"main": f"main{SELECTED}", "kept": True, "path": "/next/"}


@pytest.mark.spec(BOOSTED)
@everywhere
def test_an_explicit_ajax_call_wins(layout: Layout, place: str) -> None:
    layout.open(LINK, place, {"hx-target": "#root", "hx-swap": "outerHTML", "hx-select": "#rest"})

    layout.page.evaluate(
        """async () => {
          const source = document.querySelector('.go');
          await htmx.ajax('GET', '/next/', {source, target: '#main', swap: 'beforeend', select: '#next'});
          await lf.settled();
        }"""
    )

    assert (layout.shown()["main"], layout.shown()["kept"]) == (f"main{SELECTED}", True)


@pytest.mark.spec(BOOSTED)
@everywhere
@pytest.mark.parametrize("target", ["#missing", "document"])
def test_a_target_that_matches_no_element_sends_nothing(layout: Layout, target: str, place: str) -> None:
    layout.open(LINK, place, {"hx-target": target})

    layout.page.evaluate("async () => { document.querySelector('.go').click(); await lf.settled(); }")

    assert (layout.page.evaluate("errors"), layout.sent) == (1, [])
    assert layout.shown() == {"main": "main", "kept": True, "path": "/probes/"}


@pytest.mark.spec(BOOSTED)
def test_a_refresh_that_replaces_the_link_meanwhile_changes_nothing(layout: Layout) -> None:
    key = layout.open(LINK, "inside", {"hx-target": "#main", "hx-swap": "beforeend", "hx-select": "#next"})
    held: list[Route] = []

    def hold(route: Route) -> None:
        held.append(route)

    layout.page.route("**/next/", hold)

    with layout.page.expect_request("**/next/"):
        layout.page.evaluate("document.querySelector('.go').click()")
    layout.page.evaluate(
        """async (key) => { htmx.trigger(lf.W(key), 'lf:refresh'); await lf.until(() => !kept.isConnected); }""", key
    )
    assert layout.page.evaluate("document.querySelector('.go')") is None
    layout.answer(held[0])
    layout.page.wait_for_function("() => document.getElementById('next') !== null")
    layout.page.evaluate("lf.settled()")

    assert layout.shown()["main"] == f"main{SELECTED}"


@pytest.mark.spec(BOOSTED)
@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
def test_a_button_inside_keeps_htmx_defaults(layout: Layout) -> None:
    button = '<button class="go" hx-get="/next/">next</button>'
    layout.open(button, "inside", {"hx-target": "#main", "hx-swap": "beforeend", "hx-select": "#next"})

    layout.go()

    assert layout.page.evaluate("document.querySelector('.go').innerHTML") == NEXT
    assert layout.shown() == {"main": "main", "kept": True, "path": "/probes/"}


@pytest.mark.spec(BOOSTED)
@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
@pytest.mark.parametrize(("place", "path"), [("outside", "/probes/"), ("inside", "/next/")])
def test_the_page_push_url_still_stops_at_the_edge(layout: Layout, place: str, path: str) -> None:
    layout.open(LINK, place, {"hx-target": "#main", "hx-push-url": "false"})

    layout.go()

    assert layout.shown() == {"main": NEXT, "kept": True, "path": path}

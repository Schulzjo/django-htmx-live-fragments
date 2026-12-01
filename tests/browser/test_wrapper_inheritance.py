"""The wrapper is closed to htmx inheritance, both ways, and open to everything else.

No client runs here: each refresh is `htmx.trigger(el, "lf:refresh")`, as the client
triggers it. The attributes on `<body>` stand in for an app's layout; CI runs these in three
engines, on the oldest and the newest htmx.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes

if TYPE_CHECKING:
    from playwright.sync_api import Dialog
    from playwright.sync_api import Page
    from playwright.sync_api import Request

# The nine attributes that stop at the wrapper, each with a page-level value that, inherited
# by a refresh, would show (recipes.md#htmx-inside-a-fragment). `{key}` is each probe's key.
NINE = {
    "hx-target": "#main",  # the refresh would replace #main
    "hx-swap": "none",  # it would swap nothing
    "hx-sync": "this:drop",  # one refresh in flight would drop the other
    "hx-select": "#nothing",  # it would swap in nothing, removing the fragment
    "hx-select-oob": "#n-{key}",  # it would take the fragment's `.n` out of the response
    "hx-confirm": "Sure?",  # it would ask
    "hx-prompt": "Why?",  # it would ask
    "hx-push-url": "true",  # it would add a history entry at the refresh URL
    "hx-replace-url": "true",  # it would put the refresh URL in the address bar
}
# The required test's page (acceptance.md#required-tests, "inheritance, page to wrapper").
FOUR = ("hx-target", "hx-select", "hx-confirm", "hx-push-url")
MAIN = '<div id="main">main</div>'


@pytest.fixture
def probes(page: Page, live_url: str) -> Probes:
    return Probes(page, live_url)


@pytest.fixture
def dialogs(page: Page) -> list[str]:
    """Every dialog the page opens, dismissed: a refused `hx-confirm` or `hx-prompt` sends nothing."""
    opened: list[str] = []

    def dismiss(dialog: Dialog) -> None:
        opened.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", dismiss)
    return opened


def _body(names: tuple[str, ...], keys: list[str]) -> dict[str, str]:
    """`<body>`'s attributes: each of `names` with its value from `NINE`, for every key."""
    return {name: ",".join(dict.fromkeys(NINE[name].format(key=key) for key in keys)) for name in names}


# Page to wrapper.


@pytest.mark.spec("fragments.md#one-render-path")
@pytest.mark.required("inheritance, page to wrapper")
@pytest.mark.parametrize("names", [(name,) for name in NINE] + [FOUR], ids=[*NINE, "the four together"])
def test_a_refresh_ignores_what_body_sets(probes: Probes, dialogs: list[str], names: tuple[str, ...]) -> None:
    # The first refresh is still in flight when the second is sent.
    first, second = probes.new(delays=[1000]), probes.new()
    probes.open(probes.path(f=[first, second], attrs=_body(names, [first, second])))

    seen = probes.page.evaluate(
        """async (keys) => {
          const history0 = history.length; const url0 = location.href;
          const before = keys.map(lf.W);
          const ended = before.map((el) => lf.next(el, 'htmx:afterRequest'));
          htmx.trigger(before[0], 'lf:refresh'); await lf.wait(100);
          htmx.trigger(before[1], 'lf:refresh');
          await Promise.allSettled(ended.map((done) => lf.within(done)));
          await lf.settled();
          return {
            fragments: keys.map((key, i) => {
              const now = lf.W(key);
              return {
                replacedInPlace: now !== null && now !== before[i] && now.parentElement.id === 'root',
                shown: now?.querySelector('.n')?.textContent ?? null,
              };
            }),
            refreshes: lf.refreshes(),
            main: document.getElementById('main')?.outerHTML ?? null,
            moreHistory: history.length - history0,
            sameUrl: location.href === url0,
          };
        }""",
        [first, second],
    )

    assert (seen, dialogs) == (
        {
            "fragments": [{"replacedInPlace": True, "shown": "1"}] * 2,
            "refreshes": [first, second],
            "main": MAIN,
            "moreHistory": 0,
            "sameUrl": True,
        },
        [],
    )


# Wrapper to content.

# What a button inside the fragment does on this page: in flight, after it, or both.
DIRECTIONS = ["a refresh during the post", "a post during the refresh"]


@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
@pytest.mark.required("inheritance, wrapper to content")
@pytest.mark.parametrize("direction", DIRECTIONS)
def test_a_button_inside_takes_htmx_defaults(probes: Probes, dialogs: list[str], direction: str) -> None:
    # Whichever request goes first is still in flight when the other is sent, and ends after it.
    post_first = direction == DIRECTIONS[0]
    key = probes.new(button="delay=600" if post_first else "", delays=[] if post_first else [600])
    probes.open(probes.path(f=[key], attrs=_body(tuple(NINE), [key])))

    seen = probes.page.evaluate(
        """async ([key, postFirst]) => {
          const history0 = history.length; const url0 = location.href;
          const el = lf.W(key); const button = el.querySelector('.probe-button');
          const posted = lf.next(button, 'htmx:afterRequest');
          const refreshed = lf.next(el, 'htmx:afterRequest');
          if (postFirst) { button.click(); await lf.wait(100); htmx.trigger(el, 'lf:refresh'); }
          else { htmx.trigger(el, 'lf:refresh'); await lf.wait(100); button.click(); }
          await Promise.allSettled([lf.within(posted), lf.within(refreshed)]);
          // htmx's own `onload` runs before the probe's `load` listener, and settles the button later.
          await lf.until(() => lf.requests.every((request) => request.ended !== null)).catch(() => {});
          await lf.settled();
          const now = lf.W(key);
          return {
            button: button.innerHTML,
            post: lf.posts().map((request) => request.ended),
            refresh: lf.refreshesOf(key).map((request) => request.ended),
            replacedInPlace: now !== null && now !== el && now.parentElement.id === 'root',
            shown: now?.querySelector('.n')?.textContent ?? null,
            main: document.getElementById('main')?.outerHTML ?? null,
            moreHistory: history.length - history0,
            sameUrl: location.href === url0,
          };
        }""",
        [key, post_first],
    )

    # The button swaps its own innerHTML, not #main and not the wrapper, and neither request
    # aborts the other.
    assert (seen, dialogs) == (
        {
            "button": "<b>posted</b>",
            "post": ["load"],
            "refresh": ["load"],
            "replacedInPlace": True,
            "shown": "1",
            "main": MAIN,
            "moreHistory": 0,
            "sameUrl": True,
        },
        [],
    )


@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
@pytest.mark.required("inheritance, wrapper to content")
@pytest.mark.parametrize("target", ["own", "around"], ids=["its own hx-target", "a parent's hx-target"])
def test_a_button_inside_takes_a_target_it_or_its_parent_sets(probes: Probes, dialogs: list[str], target: str) -> None:
    key = probes.new(button="", target=target)
    probes.open(probes.path(f=[key], attrs=_body(tuple(NINE), [key])))

    seen = probes.page.evaluate(
        """async (key) => {
          const el = lf.W(key); const button = el.querySelector('.probe-button');
          const posted = lf.next(button, 'htmx:afterRequest');
          button.click(); await lf.within(posted); await lf.settled();
          // htmx 2.0.4 leaves an empty `class` on a settled target: its content is compared.
          const main = document.getElementById('main')?.innerHTML ?? null;
          return {main, button: button.innerHTML, sameWrapper: lf.W(key) === el};
        }""",
        key,
    )

    # #main takes the response as its innerHTML: the target is the button's, the swap htmx's default.
    assert (seen, dialogs) == (
        {"main": "<b>posted</b>", "button": "post", "sameWrapper": True},
        [],
    )


@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
@pytest.mark.spec("fragments.md#one-render-path")
def test_other_attributes_pass_through_the_wrapper(probes: Probes) -> None:
    key = probes.new(button="delay=500", delays=[500])
    headers: dict[str, str | None] = {}

    def record(request: Request) -> None:
        if request.method == "POST" or "/_live/f/" in request.url:
            headers[request.method] = request.headers.get("x-page")

    probes.page.on("request", record)
    attrs = {"hx-headers": '{"X-Page": "page"}', "hx-indicator": "#main"}
    probes.open(probes.path(f=[key], attrs=attrs))

    indicated = probes.page.evaluate(
        """async (key) => {
          const lit = () => document.getElementById('main').classList.contains('htmx-request');
          const indicated = {};
          const refreshed = lf.next(lf.W(key), 'htmx:afterRequest');
          htmx.trigger(lf.W(key), 'lf:refresh'); await lf.wait(100);
          indicated.refresh = lit();
          await lf.within(refreshed); await lf.settled();
          indicated.between = lit();
          const button = lf.W(key).querySelector('.probe-button');
          const posted = lf.next(button, 'htmx:afterRequest');
          button.click(); await lf.wait(100);
          indicated.post = lit();
          await lf.within(posted);
          return indicated;
        }""",
        key,
    )

    assert (indicated, headers) == ({"refresh": True, "between": False, "post": True}, {"GET": "page", "POST": "page"})


@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
@pytest.mark.spec("fragments.md#one-render-path")
def test_a_boosted_link_inside_navigates_as_usual(probes: Probes) -> None:
    # A boosted link pushes its URL by default, so it also shows the wrapper's own
    # `hx-push-url="false"` and `hx-replace-url="false"` kept from the content.
    shown = probes.new()
    link = probes.path(f=[shown], body="boost")
    key = probes.new(link=link)
    probes.open(probes.path(f=[key], body="boost"))
    history0 = probes.page.evaluate("history.length")

    probes.page.click(f'[data-lf-key="{key}"] .probe-link')
    probes.page.wait_for_function("(key) => lf.W(key) !== null", arg=shown, timeout=SCRIPT_MS)

    seen = probes.page.evaluate(
        """() => ({
          // Empty after a full page load, which runs the init script again.
          boosted: lf.requests.some((request) => request.method === 'GET' && request.url === '/probes/'),
          url: location.pathname + location.search,
        })"""
    )
    more_history = probes.page.evaluate("history.length") - history0
    assert (seen, more_history) == ({"boosted": True, "url": link}, 1)


# The `response-targets` limit.


@pytest.mark.spec("recipes.md#htmx-inside-a-fragment")
@pytest.mark.parametrize("status", [403, 404, 500])
def test_response_targets_on_an_ancestor_receives_a_failed_refresh(probes: Probes, status: int) -> None:
    key = probes.new(statuses=[status])
    attrs = {"hx-ext": "response-targets", "hx-target-error": "#main"}
    probes.open(probes.path(f=[key], attrs=attrs, ext="response-targets"))
    # Deferred scripts run in order, the extension after htmx, all before DOMContentLoaded.
    probes.page.wait_for_function("() => document.readyState !== 'loading'", timeout=SCRIPT_MS)

    seen = probes.page.evaluate(
        """async (key) => {
          const el = lf.W(key);
          // The client's guard (client.md#results): only a marked 200 is swapped.
          el.addEventListener('htmx:beforeSwap', (e) => {
            if (e.target !== el) return;
            e.detail.shouldSwap = false;
            if ([403, 404].includes(e.detail.xhr.status)) e.detail.isError = false;
          });
          const ended = lf.next(el, 'htmx:afterRequest');
          htmx.trigger(el, 'lf:refresh'); await lf.within(ended); await lf.settled();
          return {
            main: document.getElementById('main')?.outerHTML ?? null,
            // Everything `<body>` holds before #root: #main, or what replaced it.
            inItsPlace: [...document.body.childNodes]
              .slice(0, [...document.body.childNodes].indexOf(document.getElementById('root')))
              .map((node) => node.textContent).join('').trim(),
            sameWrapper: lf.W(key) === el,
          };
        }""",
        key,
    )

    # The extension overrules the guard: the response replaces #main by the wrapper's
    # `outerHTML` swap, so an empty 403 or 404 removes it, while the fragment stays.
    # Django's own page for the 500, as the test project sets no `500.html`.
    in_its_place = "Server Error (500)" if status == 500 else ""  # noqa: PLR2004
    assert seen == {"main": None, "inItsPlace": in_its_place, "sameWrapper": True}

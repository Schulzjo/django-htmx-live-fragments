"""A page that never stops changing: a text in `<body>` rewritten every 20 ms, as a counter or
streamed text does. The client still reads its fragment set 50 ms after the first change
since it last ran (docs/spec/client.md#subscribing, "fragment set"). And the script run twice
in one document, as `hx-boost` does with a tag in `<body>`, works as once
(docs/spec/client.md#subscribing, "start-up").

Every page is audited when the test ends, with the ticker stopped first: one stream open,
never two refreshes of one ref in flight.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.browser.probes import NO_JITTER
from tests.browser.probes import QUIET_MS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import requests
from tests.browser.probes import shown
from tests.browser.probes import until_ended
from tests.browser.streams import HELPERS
from tests.browser.streams import insert
from tests.browser.streams import opened
from tests.browser.streams import ref
from tests.browser.streams import refs_of
from tests.browser.streams import render_probe
from tests.browser.streams import streams

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page

SUBSCRIBING = "client.md#subscribing"
RECONNECTING = "client.md#reconnecting"
TAGS = "fragments.md#the-template-tags"
PREFIX = "django-live-fragments:"
# Rewrites a `<p>` in `<body>` every 20 ms, from before the client starts; the `<p>` comes back
# after a boosted swap of `<body>`. `lfTicks` counts the rewrites, `lfStopTicking()` ends them.
TICKER = """
window.lfTicks = 0;
document.addEventListener('DOMContentLoaded', () => {
  const id = setInterval(() => {
    let p = document.getElementById('lf-ticker');
    if (!p) {
      p = document.createElement('p');
      p.id = 'lf-ticker';
      document.body.append(p);
    }
    p.textContent = String(++window.lfTicks);
  }, 20);
  window.lfStopTicking = () => clearInterval(id);
});
"""


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    page.add_init_script(HELPERS)
    yield page
    page.evaluate("() => window.lfStopTicking?.()")
    audit(page)


@pytest.fixture
def probes(audited: Page, live_url: str) -> Probes:
    return Probes(audited, live_url)


@pytest.fixture
def errors(audited: Page) -> list[str]:
    """The client's own console errors, in order."""
    seen: list[str] = []
    audited.on(
        "console",
        lambda message: (
            seen.append(message.text) if message.type == "error" and message.text.startswith(PREFIX) else None
        ),
    )
    audited.on("pageerror", lambda error: seen.append(f"uncaught: {error}"))
    return seen


def ticking(page: Page) -> None:
    """Waits until the ticker has rewritten its text a few times, and goes on doing so."""
    page.wait_for_function("() => window.lfTicks > 5", timeout=SCRIPT_MS)


def on_page(page: Page, *, a: bool) -> None:
    """Waits until the page shows A, the one with the link, or B."""
    page.wait_for_function("(a) => (document.getElementById('link') !== null) === a", arg=a, timeout=SCRIPT_MS)


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.required("restless page")
def test_an_inserted_fragment_is_subscribed_and_a_publish_to_it_lands(probes: Probes) -> None:
    a, x = probes.new(), probes.new()
    open_page(probes, init=NO_JITTER + TICKER, f=[a])
    html = render_probe(probes.page, x)
    ticking(probes.page)
    ticks = probes.page.evaluate("window.lfTicks")

    insert(probes.page, html)
    found = opened(probes.page, 2)
    assert refs_of(found[1]) == [ref(a), ref(x)]
    before = shown(probes.page, x)
    probes.publish(x)
    until_ended(probes.page, x, 1)

    probes.page.wait_for_function(
        "([key, n]) => lf.W(key).querySelector(':scope > .n').textContent !== n", arg=[x, before], timeout=SCRIPT_MS
    )
    # The page went on changing all along.
    assert probes.page.evaluate("window.lfTicks") > ticks


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.required("restless page")
def test_a_removed_fragment_is_unsubscribed(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    open_page(probes, init=NO_JITTER + TICKER, f=[a, b])
    ticking(probes.page)

    probes.page.evaluate("(key) => lf.W(key).remove()", b)
    found = opened(probes.page, 2)

    assert refs_of(found[1]) == [ref(a)]
    probes.page.wait_for_function("() => lf.openStreams() === 1", timeout=SCRIPT_MS)


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(RECONNECTING)
def test_back_under_boost_ends_current(probes: Probes) -> None:
    x = probes.new()
    page = probes.page
    open_page(
        probes, init=NO_JITTER + TICKER, f=[x], body="boost", link=probes.path(f=[x], body="boost", client="head")
    )
    ticking(page)
    page.click("#link")
    on_page(page, a=False)
    # The same fragment on B: nothing is handed over, and the publish refreshes B's element.
    before = shown(page, x)
    probes.publish(x)
    page.wait_for_function(
        "([key, n]) => lf.W(key).querySelector(':scope > .n').textContent !== n", arg=[x, before], timeout=SCRIPT_MS
    )

    page.go_back()
    on_page(page, a=True)

    # The restored snapshot is A's render from before the publish: only a handover's catch-up
    # refreshes it, with a render newer than the snapshot's.
    until_ended(page, x, len(["the publish, on B", "the catch-up, on A"]), timeout=SCRIPT_MS)
    page.wait_for_function(
        "([key, n]) => lf.W(key)?.querySelector(':scope > .n')?.textContent !== n", arg=[x, before], timeout=SCRIPT_MS
    )
    assert len(streams(page)) == len(["A and B", "the handover after the restore"])


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(TAGS)
def test_the_script_run_twice_opens_one_stream_and_logs_once(probes: Probes, errors: list[str]) -> None:
    x = probes.new()
    open_page(probes, f=[x])

    # The page's client script run again, as htmx does with a script in a boosted `<body>`.
    probes.page.evaluate(
        """() => {
          const first = document.querySelector('script[data-lf-stream-url]');
          const second = document.createElement('script');
          for (const {name, value} of first.attributes) second.setAttribute(name, value);
          document.body.append(second);
        }"""
    )
    probes.page.wait_for_function(
        "() => performance.getEntriesByName(document.querySelector('script[data-lf-stream-url]').src).length > 0"
        " && document.querySelectorAll('script[data-lf-stream-url]').length === 2",
        timeout=SCRIPT_MS,
    )
    probes.page.wait_for_timeout(QUIET_MS)
    probes.publish(x)
    until_ended(probes.page, x, 1)
    probes.page.wait_for_timeout(QUIET_MS)

    assert len(streams(probes.page)) == 1
    assert len(requests(probes.page, x)) == 1
    assert len(errors) == 1
    assert errors[0].startswith(f"{PREFIX} ")
    assert "second" in errors[0]

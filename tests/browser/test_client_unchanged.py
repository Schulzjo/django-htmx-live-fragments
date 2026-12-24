"""A refresh that brings nothing new: a marked 200 whose `data-lf-version` the element already
carries keeps the element, typed text and focus included, and a refresh by hand swaps whatever
the version; an app may cancel a swap itself (docs/spec/client.md#results).

A probe shows how many refresh-view requests it has had, so a kept element still shows the
count from before the refresh, and a swapped one the new count. Its version is what
`probes.version` set, and None until then. Every page is audited when the test ends: one
stream open, never two refreshes of one ref in flight.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import QUIET_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import requests
from tests.browser.probes import shown
from tests.browser.probes import until_ended

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page

RESULTS = "client.md#results"
REFRESHING = "client.md#refreshing"
FORMS = "recipes.md#forms-and-in-progress-input"

# A failed refresh's first retry comes within 6 s, and a second one within 12 s after that;
# under Playwright's clock a wait past twice the heartbeat would reconnect a silent stream.
RETRY_MS = 6500
NEXT_RETRY_MS = 13_000

# Records, per probe key, the `data-lf-at` of each marked 200 as `htmx:beforeSwap` reaches `document`.
RECORD = """
window.lfResponseAt = {};
document.addEventListener('htmx:beforeSwap', (e) => {
  const key = e.detail.elt.dataset?.lfKey;
  const at = /data-lf-at="(\\d+)"/.exec(e.detail.xhr.responseText ?? '');
  if (key && at) (lfResponseAt[key] ??= []).push(Number(at[1]));
});
"""

# The recipe's script, as recipes.md#forms-and-in-progress-input prints it.
RECIPE = """
document.addEventListener("htmx:beforeSwap", (e) => {
  const el = e.detail.elt;  // the fragment that asked, not one around it
  const input = document.activeElement;
  if (!el.matches("[data-lf-fragment]") || !input.matches("input, textarea") || !el.contains(input)) return;
  if (!e.detail.shouldSwap) return;
  e.detail.shouldSwap = false;
  input.addEventListener("blur", () => htmx.trigger(el, "lf:refresh"), { once: true });
});
"""


@pytest.fixture
def probes(page: Page, live_url: str) -> Iterator[Probes]:
    probes = Probes(page, live_url)
    page.add_init_script(RECORD)
    yield probes
    audit(page)


def type_into(page: Page, key: str, text: str = "hello", caret: int = 2) -> None:
    """Puts an input into the wrapper of `key`, types `text` into it, leaves the caret at
    `caret` and the focus in it, and remembers the wrapper as `window.lfBefore`."""
    page.evaluate(
        """(key) => {
          window.lfBefore = lf.W(key);
          const input = document.createElement('input');
          input.id = `typed-${key}`;
          lf.W(key).append(input);
        }""",
        key,
    )
    page.locator(f"#typed-{key}").fill(text)
    page.evaluate(f"(key) => document.getElementById(`typed-${{key}}`).setSelectionRange({caret}, {caret})", key)


def typed(page: Page, key: str) -> dict[str, Any] | None:
    """The input `type_into` put into the wrapper of `key`, if it is still there."""
    found: dict[str, Any] | None = page.evaluate(
        """(key) => {
          const input = lf.W(key)?.querySelector(`#typed-${key}`);
          if (!input) return null;
          return {
            value: input.value, focused: document.activeElement === input, caret: input.selectionStart,
            same: lf.W(key) === window.lfBefore,
          };
        }""",
        key,
    )
    return found


def at_of(page: Page, key: str) -> int:
    found: int = page.evaluate("(key) => Number(lf.W(key).dataset.lfAt)", key)
    return found


def response_ats(page: Page, key: str) -> list[int]:
    found: list[int] = page.evaluate("(key) => lfResponseAt[key] ?? []", key)
    return found


def stale(page: Page, key: str) -> bool:
    found: bool = page.evaluate("(key) => lf.W(key).hasAttribute('data-lf-stale')", key)
    return found


def by_hand(page: Page, key: str) -> None:
    page.evaluate("(key) => htmx.trigger(lf.W(key), 'lf:refresh')", key)


KEPT = {"value": "hello", "focused": True, "caret": 2, "same": True}


@pytest.mark.spec(RESULTS)
def test_an_unchanged_version_keeps_the_element_and_what_the_user_typed(probes: Probes) -> None:
    key = probes.new()
    probes.version(key, "v1")
    open_page(probes, f=[key])
    type_into(probes.page, key)

    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)

    assert (shown(probes.page, key), typed(probes.page, key)) == ("0", KEPT)


@pytest.mark.spec(RESULTS)
def test_a_changed_version_swaps(probes: Probes) -> None:
    key = probes.new()
    probes.version(key, "v1")
    open_page(probes, f=[key])
    type_into(probes.page, key)

    probes.version(key, "v2")
    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)

    assert (shown(probes.page, key), typed(probes.page, key)) == ("1", None)


@pytest.mark.spec(RESULTS)
def test_a_fragment_without_a_version_always_swaps(probes: Probes) -> None:
    key = probes.new()
    open_page(probes, f=[key])
    type_into(probes.page, key)

    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)

    assert (shown(probes.page, key), typed(probes.page, key)) == ("1", None)


@pytest.mark.spec(RESULTS)
def test_the_kept_element_takes_the_responses_data_lf_at(probes: Probes) -> None:
    key = probes.new()
    probes.version(key, "v1")
    open_page(probes, f=[key])
    rendered = at_of(probes.page, key)
    probes.page.wait_for_timeout(1000)

    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)
    answered = response_ats(probes.page, key)

    assert shown(probes.page, key) == "0"
    assert len(answered) == 1
    assert answered[0] > rendered
    assert at_of(probes.page, key) == answered[0]


@pytest.mark.spec(RESULTS)
def test_a_success_with_the_same_version_after_a_failure_clears_stale_and_stops_retrying(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    probes.version(key, "v1")
    probes.page.clock.install()
    open_page(probes, f=[key])
    type_into(probes.page, key)

    probes.publish(key)
    until_ended(probes.page, key, 1)
    failed = stale(probes.page, key)
    probes.page.clock.run_for(RETRY_MS)
    until_ended(probes.page, key, 2)
    recovered = (stale(probes.page, key), shown(probes.page, key), typed(probes.page, key))
    probes.page.clock.run_for(NEXT_RETRY_MS)
    probes.page.wait_for_timeout(QUIET_MS)

    assert failed
    assert recovered == (False, "0", KEPT)
    assert len(requests(probes.page, key)) == 2  # noqa: PLR2004 (the failure and the kept success)


@pytest.mark.spec(RESULTS)
@pytest.mark.spec(REFRESHING)
def test_a_refresh_by_hand_swaps_with_the_same_version_and_the_next_publish_keeps(probes: Probes) -> None:
    key = probes.new()
    probes.version(key, "v1")
    open_page(probes, f=[key])
    type_into(probes.page, key)

    by_hand(probes.page, key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)
    swapped = (shown(probes.page, key), typed(probes.page, key))
    type_into(probes.page, key)
    probes.publish(key)
    until_ended(probes.page, key, 2)
    probes.page.wait_for_timeout(QUIET_MS)

    assert swapped == ("1", None)
    assert (shown(probes.page, key), typed(probes.page, key)) == ("1", KEPT)


@pytest.mark.spec(REFRESHING)
def test_a_refresh_by_hand_that_had_to_wait_swaps_with_the_same_version(probes: Probes) -> None:
    # The published refresh is held 2 s; the refresh by hand waits for it as the pending one.
    key = probes.new(delays=[2000, 0])
    probes.version(key, "v1")
    open_page(probes, f=[key])

    probes.publish(key)
    probes.page.wait_for_function("(key) => lf.refreshesOf(key).length === 1", arg=key, timeout=HELD_MS)
    by_hand(probes.page, key)
    until_ended(probes.page, key, 2)
    probes.page.wait_for_timeout(QUIET_MS)

    assert shown(probes.page, key) == "2"


@pytest.mark.spec(REFRESHING)
def test_a_refresh_by_hand_that_failed_swaps_on_its_retry(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    probes.version(key, "v1")
    probes.page.clock.install()
    open_page(probes, f=[key])

    by_hand(probes.page, key)
    until_ended(probes.page, key, 1)
    probes.page.clock.run_for(RETRY_MS)
    until_ended(probes.page, key, 2)
    probes.page.wait_for_timeout(QUIET_MS)

    assert (shown(probes.page, key), stale(probes.page, key)) == ("2", False)


@pytest.mark.spec(RESULTS)
def test_a_nested_fragment_is_untouched_while_its_container_is_kept(probes: Probes) -> None:
    child = probes.new()
    container = probes.new(children=[child])
    probes.version(container, "v1")
    open_page(probes, f=[container])
    type_into(probes.page, child)

    probes.publish(container)
    until_ended(probes.page, container, 1)
    probes.page.wait_for_timeout(QUIET_MS)

    assert (shown(probes.page, container), typed(probes.page, child)) == ("0", KEPT)
    assert requests(probes.page, child) == []


@pytest.mark.spec(RESULTS)
def test_a_swap_an_app_cancels_clears_stale_and_leaves_data_lf_at(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    probes.page.add_init_script(
        "document.addEventListener('htmx:beforeSwap', (e) => { if (window.lfCancel) e.detail.shouldSwap = false; });"
    )
    probes.page.clock.install()
    open_page(probes, f=[key])
    rendered = at_of(probes.page, key)

    probes.publish(key)
    until_ended(probes.page, key, 1)
    failed = stale(probes.page, key)
    probes.page.evaluate("window.lfCancel = true")
    probes.page.clock.run_for(RETRY_MS)
    until_ended(probes.page, key, 2)
    probes.page.clock.run_for(NEXT_RETRY_MS)
    probes.page.wait_for_timeout(QUIET_MS)

    assert failed
    assert (stale(probes.page, key), shown(probes.page, key), at_of(probes.page, key)) == (False, "0", rendered)
    assert len(requests(probes.page, key)) == 2  # noqa: PLR2004 (the failure and the cancelled success)


@pytest.mark.spec(FORMS)
def test_the_recipe_puts_off_a_swap_while_the_user_types(probes: Probes) -> None:
    key = probes.new()
    probes.page.add_init_script(RECIPE)
    open_page(probes, f=[key])
    type_into(probes.page, key)

    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(QUIET_MS)
    typing = (shown(probes.page, key), typed(probes.page, key))
    probes.page.evaluate("() => document.activeElement.blur()")
    until_ended(probes.page, key, 2)
    probes.page.wait_for_timeout(QUIET_MS)

    assert typing == ("0", KEPT)
    assert (shown(probes.page, key), typed(probes.page, key)) == ("2", None)

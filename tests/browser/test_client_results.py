"""What the client does with a refresh's result: only a marked 200 is swapped, a marked 403
or 404 makes the fragment gone, and anything else keeps it, marks it stale and retries.

A probe's plan sets what the real refresh view answers (`tests/project/testapp/probes.py`);
a status the view can't answer comes from the probe middleware in front of it, and a
proxy's answer from `page.route`. Every page is audited when the test ends
(`tests/browser/probes.py`): one stream open, never two refreshes of one ref in flight.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import QUIET_MS
from tests.browser.probes import TIMER_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import ends
from tests.browser.probes import on_dom_content_loaded
from tests.browser.probes import open_page
from tests.browser.probes import requests
from tests.browser.probes import shown
from tests.browser.probes import until_ended
from tests.browser.probes import until_sent
from tests.browser.probes import watch
from tests.browser.probes import watched
from tests.browser.streams import LONG_HEARTBEAT_SECONDS
from tests.browser.streams import heartbeat
from tests.browser.streams import served

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

RESULTS = "client.md#results"
REFRESHING = "client.md#refreshing"
REFRESH_VIEW = "fragments.md#the-refresh-view"

# The first retry's delay at each end of its range, 3 to 6 s, and the cap of its doubling.
FIRST_RETRY_MS = {"low": 3000, "high": 5997}
RETRY_CAP_MS = 60_000
# How far a retry's send may be from its delay: the clock runs on while the test steps it.
RETRY_SLACK_MS = 300

# WebKit answers two identical GETs in flight with one network request, so a ref's two
# wrappers refreshed together never get different answers there.
ONE_ANSWER_PER_URL = pytest.mark.skip_browser("webkit")

# Records each `lf:gone` (`lfGone`) and each htmx error event (`lfErrors`) on the page;
# `window.lfKeep = true` cancels every `lf:gone`.
RECORD = """
window.lfGone = []; window.lfErrors = []; window.lfCleaned = []; window.lfAfter = [];
document.addEventListener('lf:gone', (e) => {
  lfGone.push({
    ...e.detail, cancelable: e.cancelable, bubbles: e.bubbles, connected: e.target.isConnected,
    shown: e.target.querySelector(':scope > .n')?.textContent ?? null,
  });
  if (window.lfKeep) e.preventDefault();
});
for (const type of ['htmx:responseError', 'htmx:error']) {
  document.addEventListener(type, () => lfErrors.push(type));
}
document.addEventListener('htmx:beforeCleanupElement', (e) => {
  lfCleaned.push(e.target.dataset?.lfKey ?? e.target.id ?? '');
});
// Each refresh's `htmx:afterRequest` once it reaches `document`, after the element's own listeners.
document.addEventListener('htmx:afterRequest', (e) => {
  const key = e.detail.elt.dataset?.lfKey;
  if (key) lfAfter.push({key, successful: e.detail.successful, connected: e.detail.elt.isConnected});
});
"""
# htmx swapping 4xx and 5xx responses too, as apps set it up to show form errors.
SWAP_ALL = """htmx.config.responseHandling = [
  {code: '204', swap: false}, {code: '[23]..', swap: true}, {code: '[45]..', swap: true, error: true},
];"""
# A login page reached through a proxy's redirect: a 200 without the refresh view's mark.
LOGIN_PAGE = '<form id="login"><input name="username"></form>'
# The line Chromium and WebKit print for a 4xx themselves, whatever htmx does.
BROWSER_RESOURCE_LINE = "Failed to load resource"


@pytest.fixture
def audited() -> Iterator[list[Page]]:
    pages: list[Page] = []
    yield pages
    for page in pages:
        audit(page)


@pytest.fixture
def probes(page: Page, live_url: str, audited: list[Page]) -> Probes:
    audited.append(page)
    probes = Probes(page, live_url)
    page.add_init_script(RECORD)
    return probes


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A worker whose heartbeat outlasts what a test holds, or runs on Playwright's clock."""
    with served(
        tmp_path_factory.mktemp("steady"), "steady", heartbeat(HEARTBEAT_SECONDS=LONG_HEARTBEAT_SECONDS)
    ) as url:
        yield url


@pytest.fixture
def steady_probes(page: Page, steady: str, audited: list[Page]) -> Probes:
    audited.append(page)
    probes = Probes(page, steady)
    page.add_init_script(RECORD)
    return probes


def ref(key: str) -> str:
    return f"testapp.probe:{key}"


def on_page(page: Page, key: str) -> bool:
    found: bool = page.evaluate("(key) => lf.W(key) !== null", key)
    return found


def marks(page: Page, key: str) -> list[str]:
    """The `data-lf-*` marks the client sets on the wrapper of `key`: stale and gone."""
    found: list[str] = page.evaluate(
        "(key) => ['data-lf-stale', 'data-lf-gone'].filter((name) => lf.W(key)?.hasAttribute(name))", key
    )
    return found


def recorded(page: Page, name: str) -> list[Any]:
    found: list[Any] = page.evaluate(f"window.{name}")
    return found


def console_errors(page: Page) -> list[str]:
    seen: list[str] = []
    page.on("console", lambda message: seen.append(message.text) if message.type == "error" else None)
    return seen


def refresh_url(key: str) -> str:
    return f"**/_live/f/testapp.probe/{key}/"


# A marked 403 or 404: the fragment is gone.


@pytest.mark.spec(RESULTS)
@pytest.mark.required("gone")
@pytest.mark.parametrize("status", [HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND])
def test_a_marked_403_or_404_deletes_the_fragment(probes: Probes, status: int) -> None:
    key = probes.new(statuses=[status])
    errors = console_errors(probes.page)
    open_page(probes, f=[key])

    probes.publish(key)
    probes.page.wait_for_function("(key) => lf.W(key) === null", arg=key, timeout=HELD_MS)
    probes.page.wait_for_timeout(QUIET_MS)

    assert recorded(probes.page, "lfGone") == [
        {"ref": ref(key), "status": status, "cancelable": True, "bubbles": True, "connected": True, "shown": "0"}
    ]
    # A `delete` swap: htmx cleans up the wrapper and what is inside it, as `htmx.remove()` doesn't.
    assert {key, f"n-{key}"} <= set(recorded(probes.page, "lfCleaned"))
    # Gone is no error: htmx reports the request as successful, and says nothing.
    assert recorded(probes.page, "lfErrors") == []
    assert [after["successful"] for after in recorded(probes.page, "lfAfter") if after["key"] == key] == [True]
    assert [error for error in errors if BROWSER_RESOURCE_LINE not in error] == []
    assert ends(requests(probes.page, key)) == ["load"]


@pytest.mark.spec(RESULTS)
def test_gone_is_removed_at_once_under_view_transitions(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.FORBIDDEN])
    on_dom_content_loaded(probes.page, "htmx.config.globalViewTransitions = true;")
    open_page(probes, f=[key])

    probes.publish(key)
    probes.page.wait_for_function("(key) => lf.W(key) === null", arg=key, timeout=HELD_MS)

    # Removed before the request's `htmx:afterRequest` reached `document`: no view transition
    # held the removal back.
    assert [after["connected"] for after in recorded(probes.page, "lfAfter") if after["key"] == key] == [False]


@pytest.mark.spec(RESULTS)
@pytest.mark.required("gone")
def test_a_cancelled_gone_keeps_the_fragment_and_nothing_refreshes_it(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.FORBIDDEN, HTTPStatus.OK])
    probes.page.add_init_script("window.lfKeep = true;")
    open_page(probes, f=[key])

    probes.publish(key)
    probes.page.wait_for_function("(key) => lf.W(key)?.hasAttribute('data-lf-gone')", arg=key, timeout=HELD_MS)
    # Neither an event nor a refresh by hand, on the wrapper or inside it, reaches it now.
    probes.publish(key)
    probes.page.evaluate("(key) => htmx.trigger(lf.W(key), 'lf:refresh')", key)
    probes.page.evaluate(
        "(key) => lf.W(key).querySelector('.n').dispatchEvent(new CustomEvent('lf:refresh', {bubbles: true}))", key
    )
    probes.page.wait_for_timeout(QUIET_MS)

    assert [gone["ref"] for gone in recorded(probes.page, "lfGone")] == [ref(key)]
    assert (shown(probes.page, key), marks(probes.page, key)) == ("0", ["data-lf-gone"])
    assert ends(requests(probes.page, key)) == ["load"]


@pytest.mark.spec(RESULTS)
def test_a_gone_mark_restored_by_back_stays_and_is_not_reported_again(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.FORBIDDEN, HTTPStatus.OK])
    probes.page.add_init_script("window.lfKeep = true;")
    open_page(probes, f=[key], body="boost", link=probes.path(body="boost", client="head"))
    page = probes.page
    probes.publish(key)
    page.wait_for_function("(key) => lf.W(key)?.hasAttribute('data-lf-gone')", arg=key, timeout=HELD_MS)

    page.click("#link")
    page.wait_for_function("(key) => lf.W(key) === null", arg=key, timeout=HELD_MS)
    page.go_back()
    page.wait_for_function("(key) => lf.W(key) !== null", arg=key, timeout=HELD_MS)
    probes.publish(key)
    page.wait_for_timeout(QUIET_MS)

    assert marks(page, key) == ["data-lf-gone"]
    assert [gone["ref"] for gone in recorded(page, "lfGone")] == [ref(key)]
    assert ends(requests(page, key)) == ["load"]


# Anything else is a failure: kept, marked stale, retried.


def retry_interval(page: Page, key: str, count: int, delay: int) -> float:
    """Runs the page's clock past `delay` once `count` refreshes of `key` have ended, and
    answers how long after the last one ended the next one was sent."""
    until_ended(page, key, count)
    page.clock.run_for(delay + 1000)
    found = until_sent(page, key, count + 1)
    interval: float = found[count]["sent"] - found[count - 1]["done"]
    return interval


@pytest.mark.spec(RESULTS)
@pytest.mark.required("gone")
@pytest.mark.parametrize("end", ["low", "high"])
@pytest.mark.timeout(90)
def test_a_500_marks_stale_and_retries_at_growing_intervals(steady_probes: Probes, end: str) -> None:
    # Several minutes on Playwright's clock, through which no heartbeat arrives.
    probes = steady_probes
    failures = 7
    first = FIRST_RETRY_MS[end]
    delays = [min(first * 2**n, RETRY_CAP_MS) for n in range(failures)]
    fail, ok = HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK
    key = probes.new(statuses=[fail] * failures + [ok, fail, fail, ok, fail, ok])
    probes.page.clock.install()
    open_page(probes, f=[key], init="Math.random = () => 0;" if end == "low" else "Math.random = () => 0.999;")

    probes.publish(key)
    until_ended(probes.page, key, 1)
    after_first = (shown(probes.page, key), marks(probes.page, key))
    # Each retry is sent its delay after the failure before it ended: doubled, up to 60 s.
    intervals = [retry_interval(probes.page, key, n + 1, delay) for n, delay in enumerate(delays)]
    until_ended(probes.page, key, failures + 1)
    after_success = (shown(probes.page, key), marks(probes.page, key))
    # A retried success cleared the count: the next failure is retried at the first delay again.
    probes.publish(key)
    again = retry_interval(probes.page, key, failures + 2, first)
    # A published success clears the count too, and the retry still pending.
    until_ended(probes.page, key, failures + 3)
    probes.publish(key)
    until_ended(probes.page, key, failures + 4)
    probes.page.clock.run_for(RETRY_CAP_MS + 10_000)
    probes.page.wait_for_timeout(QUIET_MS)
    held = len(requests(probes.page, key))
    probes.publish(key)
    last = retry_interval(probes.page, key, failures + 5, first)
    until_ended(probes.page, key, failures + 6)

    assert after_first == ("0", ["data-lf-stale"])
    assert [round(interval) for interval in intervals] == pytest.approx(delays, abs=RETRY_SLACK_MS)
    assert after_success == (str(failures + 1), [])
    assert [again, last] == pytest.approx([first, first], abs=RETRY_SLACK_MS)
    assert held == failures + 4
    assert (shown(probes.page, key), marks(probes.page, key)) == (str(failures + 6), [])


def stale_marks(page: Page, key: str) -> list[bool]:
    """Whether each wrapper of `key` on the page is marked stale, in DOM order."""
    found: list[bool] = page.evaluate(
        "(key) => [...document.querySelectorAll(`[data-lf-key='${key}']`)]"
        ".map((el) => el.hasAttribute('data-lf-stale'))",
        key,
    )
    return found


@pytest.mark.spec(RESULTS)
def test_a_retry_due_while_a_refresh_is_in_flight_waits_for_it(probes: Probes) -> None:
    # The published refresh after the failure is held 2 s, and the retry falls due inside it.
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK], delays=[0, 2000, 0])
    probes.page.clock.install()
    open_page(probes, f=[key])

    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.publish(key)
    until_sent(probes.page, key, 2)
    probes.page.clock.run_for(FIRST_RETRY_MS["low"] + 1000)
    in_flight = ends(requests(probes.page, key))
    found = until_ended(probes.page, key, 3)

    # One in flight and one pending: the retry became the pending refresh, sent after the second ended.
    assert in_flight == ["load", None]
    assert ends(found) == ["load", "load", "load"]
    assert found[2]["sent"] >= found[1]["done"]


@pytest.mark.spec(RESULTS)
@ONE_ANSWER_PER_URL
def test_a_ref_twice_is_retried_until_every_wrapper_succeeded(probes: Probes) -> None:
    # The request that reaches the server first is answered 500 at once, the other 200 a second
    # later. The two wrappers send theirs together, so either can be first.
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK], delays=[0, 1000, 0])
    probes.page.clock.install()
    open_page(probes, f=[key, key])

    probes.publish(key)
    until_ended(probes.page, key, 2)
    after = stale_marks(probes.page, key)
    probes.page.clock.run_for(FIRST_RETRY_MS["high"] + 1000)
    found = until_ended(probes.page, key, 4)

    assert sorted(after) == [False, True]
    assert (ends(found), stale_marks(probes.page, key)) == (["load"] * 4, [False, False])


@pytest.mark.spec(RESULTS)
@ONE_ANSWER_PER_URL
def test_a_ref_twice_is_retried_when_one_wrapper_failed_and_the_other_is_gone(probes: Probes) -> None:
    # The request that reaches the server first is answered 500 at once, the other 404 a second
    # later, whichever wrapper sent it.
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.NOT_FOUND], delays=[0, 1000, 0])
    probes.page.clock.install()
    open_page(probes, f=[key, key])

    probes.publish(key)
    until_ended(probes.page, key, 2)
    after = stale_marks(probes.page, key)
    probes.page.clock.run_for(FIRST_RETRY_MS["high"] + 1000)
    found = until_ended(probes.page, key, 3)

    # The stale wrapper's retry finds it gone too, and removes it.
    assert after == [True]
    assert (ends(found), stale_marks(probes.page, key)) == (["load"] * 3, [])


@pytest.mark.spec(RESULTS)
def test_another_ref_still_stale_leaves_the_count_cleared(probes: Probes) -> None:
    fail, ok = HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK
    failing = probes.new(statuses=[fail])
    key = probes.new(statuses=[fail, ok, fail, ok])
    probes.page.clock.install()
    open_page(probes, f=[failing, key])

    probes.publish(failing)
    probes.publish(key)
    until_ended(probes.page, failing, 1)
    until_ended(probes.page, key, 1)
    probes.page.clock.run_for(FIRST_RETRY_MS["low"] + 1000)
    until_ended(probes.page, failing, 2)
    # The key's retry succeeded while the other ref stays stale: its own count is cleared.
    until_ended(probes.page, key, 2)
    probes.publish(key)
    interval = retry_interval(probes.page, key, 3, FIRST_RETRY_MS["low"])

    assert marks(probes.page, failing) == ["data-lf-stale"]
    assert interval == pytest.approx(FIRST_RETRY_MS["low"], abs=RETRY_SLACK_MS)


@pytest.mark.spec(RESULTS)
@ONE_ANSWER_PER_URL
def test_a_stale_wrapper_kept_gone_leaves_the_count_cleared(probes: Probes) -> None:
    # Both wrappers fail; on the retry one is found gone and kept, stale still, and the other
    # fails again; on the next retry the other succeeds.
    fail, ok, gone = HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK, HTTPStatus.FORBIDDEN
    key = probes.new(statuses=[fail, fail, gone, fail, ok, fail, ok], delays=[0, 0, 0, 500, 0])
    probes.page.add_init_script("window.lfKeep = true;")
    probes.page.clock.install()
    open_page(probes, f=[key, key])

    probes.publish(key)
    until_ended(probes.page, key, 2)
    probes.page.clock.run_for(FIRST_RETRY_MS["low"] + 1000)
    until_ended(probes.page, key, 4)
    probes.page.clock.run_for(FIRST_RETRY_MS["low"] * 2 + 1000)
    until_ended(probes.page, key, 5)
    kept = probes.page.evaluate(
        "(key) => [...document.querySelectorAll(`[data-lf-key='${key}']`)]"
        ".map((el) => ['data-lf-stale', 'data-lf-gone'].filter((name) => el.hasAttribute(name)))",
        key,
    )
    probes.publish(key)
    interval = retry_interval(probes.page, key, 6, FIRST_RETRY_MS["low"])
    until_ended(probes.page, key, 7)

    # Out of reach, the gone wrapper's stale mark doesn't hold the count.
    assert sorted(kept) == [[], ["data-lf-stale", "data-lf-gone"]]
    assert interval == pytest.approx(FIRST_RETRY_MS["low"], abs=RETRY_SLACK_MS)


@pytest.mark.spec(RESULTS)
def test_a_nested_failure_marks_only_the_nested_wrapper(probes: Probes) -> None:
    nested = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK])
    container = probes.new(children=[nested], bare=True)
    open_page(probes, f=[container])

    probes.publish(nested)
    until_ended(probes.page, nested, 1)

    assert (marks(probes.page, container), marks(probes.page, nested)) == ([], ["data-lf-stale"])


@pytest.mark.spec(RESULTS)
def test_a_failure_stays_an_htmx_error(probes: Probes) -> None:
    # Only gone clears htmx's error flag: an app's own error handling still sees a failure.
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR])
    open_page(probes, f=[key])

    probes.publish(key)
    until_ended(probes.page, key, 1)

    assert sorted(recorded(probes.page, "lfErrors")) == ["htmx:error", "htmx:responseError"]
    assert [after["successful"] for after in recorded(probes.page, "lfAfter") if after["key"] == key] == [False]


@pytest.mark.spec(RESULTS)
@pytest.mark.spec(REFRESHING)
@pytest.mark.required("gone")
def test_a_refresh_an_app_cancelled_is_stale_after_30_s_and_the_next_publish_refreshes(probes: Probes) -> None:
    key = probes.new()
    probes.page.clock.install()
    probes.page.add_init_script(
        f"""{{ let cancelled = false;
        document.addEventListener('htmx:beforeRequest', (e) => {{
          if (!cancelled && e.detail.elt.dataset.lfKey === '{key}') {{ cancelled = true; e.preventDefault(); }}
        }}); }}"""
    )
    open_page(probes, f=[key])

    probes.publish(key)
    probes.page.wait_for_timeout(QUIET_MS)
    before = marks(probes.page, key)
    probes.page.clock.fast_forward(TIMER_MS)
    probes.page.wait_for_function("(key) => lf.W(key).hasAttribute('data-lf-stale')", arg=key, timeout=HELD_MS)
    probes.publish(key)
    found = until_ended(probes.page, key, 1)

    assert before == []
    assert (ends(found), shown(probes.page, key), marks(probes.page, key)) == (["load"], "1", [])


@pytest.mark.spec(RESULTS)
@pytest.mark.required("gone")
def test_a_refresh_an_app_aborted_is_stale_and_the_next_publish_refreshes(probes: Probes) -> None:
    key = probes.new(delays=[3000, 0])
    probes.page.clock.install()
    open_page(probes, f=[key])

    probes.publish(key)
    until_sent(probes.page, key, 1)
    probes.page.evaluate("(key) => htmx.trigger(lf.W(key), 'htmx:abort')", key)
    until_ended(probes.page, key, 1)
    aborted = (shown(probes.page, key), marks(probes.page, key))
    probes.publish(key)
    found = until_ended(probes.page, key, 2)

    assert aborted == ("0", ["data-lf-stale"])
    assert (ends(found), shown(probes.page, key), marks(probes.page, key)) == (["abort", "load"], "2", [])


@pytest.mark.spec(RESULTS)
def test_a_ref_that_left_the_page_stops_retrying(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR])
    probes.page.clock.install()
    open_page(probes, f=[key])

    probes.publish(key)
    until_ended(probes.page, key, 1)
    probes.page.evaluate("(key) => lf.W(key).remove()", key)
    probes.page.clock.run_for(RETRY_CAP_MS)
    probes.page.wait_for_timeout(QUIET_MS)

    assert ends(requests(probes.page, key)) == ["load"]


@pytest.mark.spec(RESULTS)
def test_a_network_error_is_a_failure(probes: Probes) -> None:
    key = probes.new()
    dropped: list[str] = []

    def drop_once(route: Route) -> None:
        if dropped:
            route.continue_()
        else:
            dropped.append(route.request.url)
            route.abort()

    probes.page.route(refresh_url(key), drop_once)
    probes.page.clock.install()
    open_page(probes, f=[key])

    probes.publish(key)
    until_ended(probes.page, key, 1)
    failed = (shown(probes.page, key), marks(probes.page, key))
    probes.page.clock.run_for(FIRST_RETRY_MS["low"] + 1000)
    found = until_ended(probes.page, key, 2)

    assert failed == ("0", ["data-lf-stale"])
    assert (ends(found), shown(probes.page, key), marks(probes.page, key)) == (["error", "load"], "1", [])


@pytest.mark.spec(RESULTS)
def test_hx_headers_are_honoured_on_a_failure(page: Page, live_url: str) -> None:
    # Not audited: the tab leaves the page with its stream.
    probes = Probes(page, live_url)
    key = probes.new()
    page.route(
        refresh_url(key),
        lambda route: route.fulfill(status=HTTPStatus.UNAUTHORIZED, headers={"HX-Redirect": "/harness/"}, body=""),
    )
    open_page(probes, f=[key])

    probes.publish(key)

    page.wait_for_url(f"{live_url}/harness/", timeout=HELD_MS)


# A request made inside the fragment.


@pytest.mark.spec(REFRESHING)
@pytest.mark.required("nested result")
def test_a_nested_403_removes_only_the_nested_fragment(probes: Probes) -> None:
    # The container's swap brings the nested fragment back, rendered before its event arrived,
    # so it is refreshed once more (a swap in flight): that refresh finds it on the page.
    nested = probes.new(statuses=[HTTPStatus.FORBIDDEN, HTTPStatus.OK])
    # The nested wrapper directly inside the container's, which is so its nearest ancestor and
    # gets htmx's second `htmx:afterRequest` once the nested one is removed.
    container = probes.new(children=[nested], delays=[1500, 0], bare=True)
    open_page(probes, f=[container])
    watch(probes.page, container)

    probes.publish(container)
    until_sent(probes.page, container, 1)
    probes.publish(nested)
    probes.page.wait_for_function("(key) => lf.W(key) === null", arg=nested, timeout=HELD_MS)
    meanwhile = (on_page(probes.page, container), ends(requests(probes.page, container)))
    until_ended(probes.page, container, 1)
    probes.page.wait_for_timeout(QUIET_MS)

    assert meanwhile == (True, [None])
    assert [gone["ref"] for gone in recorded(probes.page, "lfGone")] == [ref(nested)]
    # Its own refresh is swapped in, and nothing marks it: each change to the fragment set
    # since then hands the stream over, and the new stream's catch-up refreshes it again.
    assert watched(probes.page, container)[0] == "1"
    assert (on_page(probes.page, container), marks(probes.page, container)) == (True, [])


@pytest.mark.spec(REFRESHING)
@pytest.mark.required("nested result")
def test_a_container_failing_after_a_nested_swap_is_stale_and_retried(probes: Probes) -> None:
    nested = probes.new()
    container = probes.new(
        children=[nested], statuses=[HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.OK], delays=[1500, 0], bare=True
    )
    probes.page.clock.install()
    open_page(probes, f=[container])

    probes.publish(container)
    until_sent(probes.page, container, 1)
    # The nested refresh's 200 swaps inside the container, whose wrapper then gets a second
    # `htmx:afterRequest` carrying the nested request.
    probes.publish(nested)
    until_ended(probes.page, nested, 1)
    swapped = shown(probes.page, nested)
    until_ended(probes.page, container, 1)
    failed = (shown(probes.page, container), marks(probes.page, container))
    probes.page.clock.run_for(FIRST_RETRY_MS["low"] + 1000)
    found = until_ended(probes.page, container, 2)

    assert swapped == "1"
    assert failed == ("0", ["data-lf-stale"])
    assert (ends(found), shown(probes.page, container), marks(probes.page, container)) == (["load", "load"], "2", [])


@pytest.mark.spec(RESULTS)
@pytest.mark.spec(REFRESHING)
def test_a_nested_403_after_its_container_swapped_is_no_error(probes: Probes) -> None:
    # The container's swap detaches the nested wrapper before its 403 arrives: its
    # `htmx:beforeSwap` then reaches only the element itself.
    nested = probes.new(statuses=[HTTPStatus.FORBIDDEN], delays=[1500])
    container = probes.new(children=[nested], bare=True)
    errors = console_errors(probes.page)
    open_page(probes, f=[container])

    probes.publish(nested)
    until_sent(probes.page, nested, 1)
    probes.publish(container)
    until_ended(probes.page, container, 1)
    until_ended(probes.page, nested, 1)
    probes.page.wait_for_timeout(200)

    assert recorded(probes.page, "lfErrors") == []
    assert [error for error in errors if BROWSER_RESOURCE_LINE not in error] == []


@pytest.mark.spec(RESULTS)
def test_a_request_inside_keeps_its_own_swap(probes: Probes) -> None:
    # A button inside answered 422, which swap-all swaps into the button, while the
    # fragment's own refresh is in flight: its `htmx:beforeSwap` reaches the wrapper's listener.
    key = probes.new(button="status=422&delay=300", delays=[2000, 0])
    on_dom_content_loaded(probes.page, SWAP_ALL)
    open_page(probes, f=[key])

    probes.page.evaluate("(key) => lf.W(key).querySelector('.probe-button').click()", key)
    probes.publish(key)
    until_sent(probes.page, key, 1)
    probes.page.wait_for_function("() => lf.posts().some((post) => post.ended !== null)", timeout=HELD_MS)
    button = probes.page.evaluate("(key) => lf.W(key).querySelector('.probe-button > b')?.textContent", key)
    in_flight = ends(requests(probes.page, key))
    found = until_ended(probes.page, key, 1)

    assert (button, in_flight) == ("posted", [None])
    assert [post["status"] for post in probes.page.evaluate("lf.posts()")] == [HTTPStatus.UNPROCESSABLE_ENTITY]
    assert (ends(found), shown(probes.page, key), marks(probes.page, key)) == (["load"], "1", [])


# Responses the refresh view didn't send.

FOREIGN = [
    pytest.param("proxy", HTTPStatus.FORBIDDEN, False, id="proxy-403"),
    pytest.param("proxy", HTTPStatus.NOT_FOUND, False, id="proxy-404"),
    pytest.param("proxy", HTTPStatus.OK, False, id="proxy-login-page"),
    pytest.param("middleware", HTTPStatus.UNAUTHORIZED, False, id="middleware-401"),
    pytest.param("middleware", HTTPStatus.UNAUTHORIZED, True, id="middleware-401-marked"),
    pytest.param("middleware", HTTPStatus.TOO_MANY_REQUESTS, False, id="middleware-429"),
    pytest.param("middleware", HTTPStatus.TOO_MANY_REQUESTS, True, id="middleware-429-marked"),
    pytest.param("middleware", HTTPStatus.CREATED, True, id="middleware-201-marked"),
]


def foreign(probes: Probes, source: str, status: int, *, mark: bool) -> str:
    """A probe whose first refresh is answered by `source` with `status`, and then by the view."""
    if source == "middleware":
        return probes.new(statuses=[status, HTTPStatus.OK], mark=mark)
    key = probes.new()
    answered: list[str] = []

    def answer(route: Route) -> None:
        if answered:
            route.continue_()
            return
        answered.append(route.request.url)
        body = LOGIN_PAGE if status == HTTPStatus.OK else "<p class='foreign'>answered by a proxy</p>"
        route.fulfill(status=status, body=body, content_type="text/html")

    probes.page.route(refresh_url(key), answer)
    return key


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.spec(RESULTS)
@pytest.mark.required("foreign response")
@pytest.mark.parametrize(("source", "status", "mark"), FOREIGN)
def test_foreign_response(probes: Probes, source: str, status: int, mark: bool) -> None:  # noqa: FBT001
    key = foreign(probes, source, status, mark=mark)
    open_page(probes, f=[key])

    probes.publish(key)
    found = until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(200)

    assert [request["status"] for request in found] == [status]
    assert (shown(probes.page, key), marks(probes.page, key)) == ("0", ["data-lf-stale"])
    assert probes.page.evaluate("document.querySelectorAll('#login, .foreign').length") == 0
    assert recorded(probes.page, "lfGone") == []


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.spec(RESULTS)
@pytest.mark.required("foreign response")
def test_a_marked_403_under_swap_all_is_gone_with_the_content_in_place(probes: Probes) -> None:
    key = probes.new(statuses=[HTTPStatus.FORBIDDEN])
    on_dom_content_loaded(probes.page, SWAP_ALL)
    probes.page.add_init_script("window.lfKeep = true;")
    open_page(probes, f=[key])

    probes.publish(key)
    probes.page.wait_for_function("(key) => lf.W(key)?.hasAttribute('data-lf-gone')", arg=key, timeout=HELD_MS)

    gone = recorded(probes.page, "lfGone")
    assert [(event["cancelable"], event["connected"], event["shown"]) for event in gone] == [(True, True, "0")]
    assert (shown(probes.page, key), marks(probes.page, key)) == ("0", ["data-lf-gone"])


@pytest.mark.spec(REFRESH_VIEW)
@pytest.mark.spec(RESULTS)
@pytest.mark.required("foreign response")
@pytest.mark.parametrize(
    ("source", "status"), [("view", HTTPStatus.INTERNAL_SERVER_ERROR), ("proxy", HTTPStatus.FORBIDDEN)]
)
def test_a_failure_under_swap_all_is_not_swapped_in(probes: Probes, source: str, status: int) -> None:
    key = probes.new(statuses=[status]) if source == "view" else foreign(probes, source, status, mark=False)
    on_dom_content_loaded(probes.page, SWAP_ALL)
    open_page(probes, f=[key])

    probes.publish(key)
    found = until_ended(probes.page, key, 1)
    probes.page.wait_for_timeout(200)

    assert [request["status"] for request in found] == [status]
    assert (shown(probes.page, key), marks(probes.page, key)) == ("0", ["data-lf-stale"])
    assert probes.page.evaluate("document.querySelectorAll('.foreign').length") == 0
    assert recorded(probes.page, "lfGone") == []

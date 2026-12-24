"""Verify mode: with `data-lf-verify` on the script tag, the client checks one fragment every
60 s while the tab is visible: it picks the next wrapper in turn that has `data-lf-version`
and that the open stream subscribes, fetches its refresh URL outside htmx, compares versions,
and when they differ waits T and then for an id of the same stream past the fetched render,
before it reports one still on the old version with `console.error`
(docs/spec/client.md#verify-mode).

The worker beats every 300 s, so Playwright's clock moves the 60 s turns and the waits
without the client taking the stream for silent (docs/spec/client.md#reconnecting). An id
that passes a render by `CATCH_UP_MARGIN` comes from a publish of a probe without a
version, 5 s of real time after the check's fetch: the ids are the worker's clock. A probe's
version is set through the server, which publishes nothing: a write that doesn't call
`refresh()`. Every page is audited when the test ends.
"""

from __future__ import annotations

import re
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.probes import NO_JITTER
from tests.browser.probes import QUIET_MS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import requests
from tests.browser.probes import until_ended
from tests.browser.probes import until_sent
from tests.browser.streams import HELPERS
from tests.browser.streams import LONG_HEARTBEAT_SECONDS
from tests.browser.streams import RANDOM
from tests.browser.streams import Streams
from tests.browser.streams import heartbeat
from tests.browser.streams import insert
from tests.browser.streams import opened
from tests.browser.streams import ref
from tests.browser.streams import refs_of
from tests.browser.streams import render_probe
from tests.browser.streams import served
from tests.browser.streams import shows
from tests.browser.streams import streams
from tests.browser.streams import warned
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

    from tests.toxiproxy import Proxy
    from tests.workers import Worker

VERIFY = "client.md#verify-mode"
LIVE_FRAGMENT = "fragments.md#livefragment"
# A check every 60 s.
TURN_MS = 60_000
# The freshness invariant's bound (acceptance.md#the-freshness-invariant), which a check waits.
T_MS = 15_000
# On a healthy stream an id passes a check's render within `HEARTBEAT_SECONDS` +
# `LIVENESS_INTERVAL` + `CATCH_UP_MARGIN` of its fetch, and the check is discarded 5 s later.
DISCARD_MS = LONG_HEARTBEAT_SECONDS * 1000 + 10_000 + 5000 + 5000
# Real time after a check's fetch for the worker's clock to pass its render by CATCH_UP_MARGIN (5 s).
PASS_MS = 6000
# Under Playwright's clock, how far a step lands from a timer it must not reach.
MARGIN_MS = 1500
PROBE = "testapp.probe"
ROW = "testapp.probe_row"
# Every message of verify mode, recorded with when it came; every promise rejection nothing
# handled; and the tab hidden while `lfHidden`.
PAGE = """
window.lfReports = [];
window.lfUnhandled = [];
window.addEventListener('unhandledrejection', (event) => lfUnhandled.push(String(event.reason)));
(() => {
  const error = console.error;
  console.error = function (...args) {
    const text = args.map(String).join(' ');
    if (text.includes('verify mode')) lfReports.push({text, at: performance.now()});
    return error.apply(this, args);
  };
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => (window.lfHidden ? 'hidden' : 'visible'),
  });
})();
"""
# The failed-ref and came-back handovers' delays, and every jitter, at their top.
HIGH = f"Math.random = () => {RANDOM['high']};"


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A worker whose heartbeat outlasts what Playwright's clock runs."""
    with served(
        tmp_path_factory.mktemp("steady"), "steady", heartbeat(HEARTBEAT_SECONDS=LONG_HEARTBEAT_SECONDS)
    ) as url:
        yield url


@pytest.fixture
def worker_options() -> list[str]:
    # For `workers`: a heartbeat that outlasts what Playwright's clock runs.
    return serve_options(settings={"HEARTBEAT_SECONDS": LONG_HEARTBEAT_SECONDS})


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    page.add_init_script(HELPERS)
    page.add_init_script(PAGE)
    page.clock.install()
    yield page
    audit(page)


@pytest.fixture
def probes(audited: Page, steady: str) -> Probes:
    return Probes(audited, steady)


def open_verified(probes: Probes, *, init: str = NO_JITTER, verify: bool = True, **path: Any) -> None:
    if verify:
        path["verify"] = "1"
    open_page(probes, init=init, **path)


def turn(page: Page) -> None:
    """Runs the clock to just past the next turn: the turns come every 60 s from the first, and
    a check is sent at its turn, so the time a check waited is the page's from its turn on."""
    first = page.evaluate("lf.fetches.find((f) => f.url.startsWith('/_live/f/'))?.sent ?? null")
    now = page.evaluate("performance.now()")
    if first is None:
        page.clock.run_for(TURN_MS)
        return
    due = first + TURN_MS * (int((now - first) // TURN_MS) + 1)
    page.clock.run_for(round(due - now) + 50)


def checked(page: Page) -> list[str]:
    """The key of each check the page has fetched, in order."""
    found: list[str] = page.evaluate("lf.fetched()")
    return found


def answered(page: Page, count: int, *, read: bool = True) -> dict[str, Any]:
    """The page's check number `count`, once the client has its answer: its status, and its
    body, which the client reads only for a 200 it compares."""
    script = """([count, read]) => {
      const found = lf.fetches.filter((f) => f.url.startsWith('/_live/f/'));
      const it = found[count - 1];
      return it !== undefined && it.status !== null && (!read || it.status !== 200 || it.read !== null) && it;
    }"""
    found: dict[str, Any] = page.wait_for_function(script, arg=[count, read], timeout=SCRIPT_MS).json_value()
    return found


def reports(page: Page) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = page.evaluate("lfReports")
    return found


def reported(page: Page) -> dict[str, Any]:
    page.wait_for_function("() => lfReports.length > 0", timeout=SCRIPT_MS)
    (report,) = reports(page)
    return report


def quiet(page: Page) -> None:
    page.wait_for_timeout(QUIET_MS)
    assert reports(page) == []


def pass_render(page: Page) -> None:
    """Waits, in real time, until the worker's clock has passed the last check's render by
    CATCH_UP_MARGIN; the page's clock runs on meanwhile."""
    page.wait_for_timeout(PASS_MS)


def publish_heard(probes: Probes, key: str, fragment: str = PROBE) -> None:
    """Publishes the probe `key` and waits until its `refresh` frame has arrived, with an id
    that is the worker's clock."""
    count = frames_naming(probes.page, f"{fragment}:{key}")
    probes.publish(key)
    probes.page.wait_for_function(
        "([name, count]) => lf.streams.flatMap((s) => s.frames)"
        ".filter((f) => f.type === 'refresh' && JSON.parse(f.data).includes(name)).length > count",
        arg=[f"{fragment}:{key}", count],
        timeout=SCRIPT_MS,
    )


def frames_naming(page: Page, name: str) -> int:
    found: int = page.evaluate(
        "(name) => lf.streams.flatMap((s) => s.frames)"
        ".filter((f) => f.type === 'refresh' && JSON.parse(f.data).includes(name)).length",
        name,
    )
    return found


def since_fetch(page: Page) -> float:
    """Page time since the last check was sent."""
    found: float = page.evaluate(
        "() => performance.now() - lf.fetches.filter((f) => f.url.startsWith('/_live/f/')).at(-1).sent"
    )
    return found


def stale_check(probes: Probes, key: str, *, count: int = 1) -> None:
    """Writes the probe `key` without a publish, and runs the turn whose check finds it changed:
    check number `count`."""
    probes.version(key, "v2")
    turn(probes.page)
    assert answered(probes.page, count)["status"] == HTTPStatus.OK
    assert checked(probes.page)[-1] == key


def assert_names(report: dict[str, Any], key: str, fragment: str = PROBE) -> None:
    assert f"{fragment}:{key}" in report["text"]
    assert "version v1" in report["text"]
    assert "v2" in report["text"]
    assert "refresh()" in report["text"]


def wait_of(report: dict[str, Any]) -> int:
    match = re.search(r" (\d+) s ", report["text"])
    assert match is not None, report["text"]
    return int(match[1])


# The required tests.


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_write_without_refresh_is_reported_on_a_page_with_one_ref_to_check(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    turn(probes.page)
    answered(probes.page, 1)
    probes.page.clock.run_for(T_MS)
    quiet(probes.page)

    stale_check(probes, a, count=2)
    probes.page.clock.run_for(T_MS)
    quiet(probes.page)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    report = reported(probes.page)

    assert checked(probes.page) == [a, a]
    assert_names(report, a)
    assert (T_MS + PASS_MS) / 1000 <= wait_of(report) <= (T_MS + PASS_MS) / 1000 + 10
    # Nothing swapped, and no htmx request of the ref.
    assert probes.page.evaluate("(key) => lf.W(key).dataset.lfVersion", a) == "v1"
    assert requests(probes.page, a) == []


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_write_without_refresh_is_reported_within_n_turns_on_a_page_with_five_refs(probes: Probes) -> None:
    keys = [probes.new() for _ in range(5)]
    bystander = probes.new()
    for key in keys:
        probes.version(key, "v1")
    open_verified(probes, f=[*keys, bystander])
    turn(probes.page)
    answered(probes.page, 1)
    # Just after its check: it is checked again five checks later.
    probes.version(keys[0], "v2")
    written = probes.page.evaluate("performance.now()")
    for count in range(2, 6):
        turn(probes.page)
        answered(probes.page, count)
        quiet(probes.page)

    turn(probes.page)
    answered(probes.page, 6)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    report = reported(probes.page)

    assert checked(probes.page) == [*keys, keys[0]]
    assert_names(report, keys[0])
    assert report["at"] - written <= len(keys) * TURN_MS + T_MS + PASS_MS + 10_000


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_publish_in_transit_reports_nothing(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a])
    stale_check(probes, a)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)

    # Its own frame carries an id past the render, and its refresh is still to come.
    publish_heard(probes, a)
    until_ended(probes.page, a, 1)

    quiet(probes.page)
    assert probes.page.evaluate("(key) => lf.W(key).dataset.lfVersion", a) == "v2"


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_stream_that_drops_during_the_wait_reports_nothing(
    audited: Page, steady: str, browser_proxy: Callable[[str], Proxy]
) -> None:
    proxy = browser_proxy(steady)
    probes = Probes(audited, proxy.url_for(steady))
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)

    frames = len(streams(audited)[0]["frames"])
    proxy.down()
    audited.wait_for_function("() => lf.streams[0].errors.length > 0", timeout=SCRIPT_MS)
    proxy.up()
    # EventSource's own retry, after the server's `retry:` of 1 to 10 s, reopens the same
    # stream, whose first frame comes again.
    audited.wait_for_function("(frames) => lf.streams[0].frames.length > frames", arg=frames, timeout=15_000)
    audited.clock.run_for(T_MS)
    pass_render(audited)
    publish_heard(probes, bystander)

    quiet(audited)
    assert len(streams(audited)) == 1


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_ids_that_stand_still_past_the_bound_report_nothing_even_when_one_passes_later(probes: Probes) -> None:
    """As through a bus outage that outlasts the wait: the stream stays open, and no id passes
    the check's render until 5 s after the healthy-stream bound."""
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)
    pass_render(probes.page)
    probes.page.clock.run_for(round(DISCARD_MS - since_fetch(probes.page)) + MARGIN_MS)

    publish_heard(probes, bystander)

    quiet(probes.page)
    # The turns that came while it waited checked nothing; the next one checks it again.
    assert checked(probes.page) == [a]
    turn(probes.page)
    answered(probes.page, 2)
    assert checked(probes.page) == [a, a]


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_an_id_that_passes_just_before_the_discard_reports(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)
    pass_render(probes.page)
    probes.page.clock.run_for(round(DISCARD_MS - since_fetch(probes.page)) - MARGIN_MS)
    # One check over the turns it waited through.
    assert checked(probes.page) == [a]

    publish_heard(probes, bystander)

    assert_names(reported(probes.page), a)


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_refresh_of_the_ref_that_fails_during_the_wait_reports_nothing(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    # A failed refresh's first retry after about 6 s.
    open_verified(probes, f=[a], init=HIGH)
    stale_check(probes, a)
    probes.page.wait_for_timeout(PASS_MS + 4000)

    # Its own frame carries an id past the render, and the refresh fails: stale, its retry
    # due after T ends.
    probes.plan(a, statuses=[HTTPStatus.INTERNAL_SERVER_ERROR])
    publish_heard(probes, a)
    until_ended(probes.page, a, 1)
    probes.page.wait_for_function("(key) => lf.W(key).hasAttribute('data-lf-stale')", arg=a, timeout=SCRIPT_MS)
    probes.page.clock.run_for(max(round(T_MS - since_fetch(probes.page)), 0) + 300)
    assert len(requests(probes.page, a)) == 1

    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_403_on_the_check_reports_nothing(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    probes.plan(a, statuses=[HTTPStatus.FORBIDDEN, HTTPStatus.OK])
    probes.version(a, "v2")
    turn(probes.page)
    assert answered(probes.page, 1)["status"] == HTTPStatus.FORBIDDEN

    # The check ended: the next turn checks again, and this time it waits and reports.
    stale_check(probes, a, count=2)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    reported(probes.page)
    assert probes.page.evaluate("(key) => lf.W(key) !== null", a)


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_ref_left_out_of_the_url_is_never_checked(probes: Probes) -> None:
    # 120 refs of about 51 encoded bytes each pass URL_BUDGET: the last few are left out.
    keys = [uuid.uuid4().hex for _ in range(120)]
    probes.version(keys[0], "v1")
    probes.version(keys[-1], "v1")
    open_verified(probes, f=keys)
    assert ref(keys[-1]) not in refs_of(streams(probes.page)[0])
    probes.version(keys[-1], "v2")

    for count in (1, 2):
        turn(probes.page)
        answered(probes.page, count)

    assert checked(probes.page) == [keys[0], keys[0]]
    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_ref_dropped_over_the_cap_is_never_checked(probes: Probes) -> None:
    # 201 short refs fit the budget, and the stream subscribes the first MAX_REFS (200).
    token = uuid.uuid4().hex[:6]
    keys = [f"{token}{n}" for n in range(201)]
    probes.version(keys[0], "v1")
    probes.version(keys[200], "v1")
    open_verified(probes, f=keys)
    assert warned(probes.page, 0)["data"] == {"dropped_refs": 1}
    probes.version(keys[200], "v2")

    for count in (1, 2):
        turn(probes.page)
        answered(probes.page, count)

    assert checked(probes.page) == [keys[0], keys[0]]
    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_ref_named_in_failed_refs_is_never_checked(probes: Probes) -> None:
    r, control = probes.new(raises=[1]), probes.new()
    probes.version(r, "v1")
    probes.version(control, "v1")
    open_verified(probes, f=[r, control], init=HIGH)
    warned(probes.page, 0)
    # The catch-up's refresh of it is done before it changes.
    until_ended(probes.page, r, 1)
    probes.version(r, "v2")

    for count in (1, 2):
        turn(probes.page)
        answered(probes.page, count)
        # The failed-ref handover's stream, made during the turn, reports it too.
        warned(probes.page, count)
        until_ended(probes.page, r, count + 1)

    assert checked(probes.page) == [control, control]
    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.required("verify")
@pytest.mark.timeout(60)
def test_a_ref_named_in_skipped_refs_is_never_checked(probes: Probes) -> None:
    s, control = probes.new(skips=[1]), probes.new()
    probes.version(s, "v1")
    probes.version(control, "v1")
    open_verified(probes, f=[s, control], init=HIGH)
    assert warned(probes.page, 0)["data"] == {"skipped_refs": [ref(s)]}
    # The catch-up's refresh of it, which comes back, is done before it changes.
    until_ended(probes.page, s, 1)
    probes.version(s, "v2")

    for count in (1, 2):
        turn(probes.page)
        answered(probes.page, count)
        # The came-back handover's stream, made during the turn, skips it too.
        warned(probes.page, count)
        until_ended(probes.page, s, count + 1)

    assert checked(probes.page) == [control, control]
    quiet(probes.page)


@pytest.mark.spec(LIVE_FRAGMENT)
@pytest.mark.required("wrapper tag")
@pytest.mark.timeout(60)
def test_a_row_fragment_stays_a_row_of_its_table_and_passes_a_verify_check(probes: Probes) -> None:
    r, bystander = probes.new(), probes.new()
    probes.version(r, "v1")
    open_verified(probes, row=[r], f=[bystander])
    place = """(key) => {
      const el = lf.W(key);
      const near = [el.previousElementSibling, el.nextElementSibling].map((tr) => tr.textContent);
      return [el.tagName, el.parentElement.id, ...near];
    }"""
    assert probes.page.evaluate(place, r) == ["TR", "rows", "before", "after"]

    # Two consecutive updates, each swapped in place: each changes the version, or it is kept.
    for n in ("1", "2"):
        probes.version(r, f"v1.{n}")
        publish_heard(probes, r, ROW)
        shows(probes.page, r, n)
        assert probes.page.evaluate(place, r) == ["TR", "rows", "before", "after"]

    # A check finds it fresh: no report, once T and an id past its render are over.
    turn(probes.page)
    answered(probes.page, 1)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    quiet(probes.page)
    # And stale once it changed.
    stale_check(probes, r, count=2)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    assert_names(reported(probes.page), r, ROW)

    probes.plan(r, statuses=[HTTPStatus.NOT_FOUND])
    probes.publish(r)
    probes.page.wait_for_function("(key) => lf.W(key) === null", arg=r, timeout=SCRIPT_MS)
    rows = probes.page.evaluate("[...document.querySelectorAll('#rows > tr')].map((tr) => tr.textContent)")
    assert rows == ["before", "after"]


# Which wrapper a check picks.


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_wrapper_without_a_version_is_never_checked(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    probes.version(b, "v1")
    open_verified(probes, f=[a, b])

    for count in (1, 2):
        turn(probes.page)
        answered(probes.page, count)

    assert checked(probes.page) == [b, b]


# How long before the third turn `third_turn_with` calls `before`.
LEAD_MS = 3000


def third_turn_with(probes: Probes, a: str, b: str, before: Callable[[], None]) -> None:
    """Checks `a`, then `b`; calls `before` 3 s before the third turn, which would check `a`
    again; then runs that turn."""
    turn(probes.page)
    answered(probes.page, 1)
    turn(probes.page)
    answered(probes.page, 2)
    assert checked(probes.page) == [a, b]
    second = probes.page.evaluate("lf.fetches.filter((f) => f.url.startsWith('/_live/f/'))[1].sent")
    probes.page.clock.run_for(round(second + TURN_MS - probes.page.evaluate("performance.now()")) - LEAD_MS)
    assert checked(probes.page) == [a, b]
    before()
    probes.page.clock.run_for(LEAD_MS + 1000)
    answered(probes.page, 3)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_ref_with_a_refresh_in_flight_is_not_picked(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    open_verified(probes, f=[a, b])

    def refresh_held() -> None:
        probes.plan(a, delays=[3000])
        probes.publish(a)
        until_sent(probes.page, a, 1)

    third_turn_with(probes, a, b, refresh_held)

    assert checked(probes.page) == [a, b, b]
    until_ended(probes.page, a, 1)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_stale_wrapper_is_not_picked(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    open_verified(probes, f=[a, b], init=HIGH)

    def failed() -> None:
        # Its retry comes 6 s later, after the turn.
        probes.plan(a, statuses=[HTTPStatus.INTERNAL_SERVER_ERROR])
        probes.publish(a)
        until_ended(probes.page, a, 1)
        probes.page.wait_for_function("(key) => lf.W(key).hasAttribute('data-lf-stale')", arg=a, timeout=SCRIPT_MS)

    third_turn_with(probes, a, b, failed)

    assert checked(probes.page) == [a, b, b]
    assert len(requests(probes.page, a)) == 1


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_wrapper_marked_gone_is_not_picked(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    probes.page.add_init_script("document.addEventListener('lf:gone', (event) => event.preventDefault());")
    open_verified(probes, f=[a, b])

    def gone() -> None:
        probes.plan(a, statuses=[HTTPStatus.FORBIDDEN])
        probes.publish(a)
        probes.page.wait_for_function(
            "(key) => document.querySelector(`[data-lf-key='${key}']`).hasAttribute('data-lf-gone')",
            arg=a,
            timeout=SCRIPT_MS,
        )

    third_turn_with(probes, a, b, gone)

    assert checked(probes.page) == [a, b, b]


# When a check runs.


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_no_check_runs_while_the_tab_is_hidden(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a])
    probes.page.evaluate("() => { window.lfHidden = true; }")

    turn(probes.page)
    probes.page.wait_for_timeout(QUIET_MS)
    assert checked(probes.page) == []

    probes.page.evaluate("() => { window.lfHidden = false; }")
    turn(probes.page)
    answered(probes.page, 1)
    assert checked(probes.page) == [a]


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_without_data_lf_verify_nothing_is_checked(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a], verify=False)
    assert (
        probes.page.evaluate("document.querySelector('script[data-lf-stream-url]').hasAttribute('data-lf-verify')")
        is False
    )

    for _ in range(3):
        turn(probes.page)
    probes.page.wait_for_timeout(QUIET_MS)

    assert checked(probes.page) == []


# What a check waits for, and when it reports.


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_an_id_that_passes_during_t_reports_once_t_is_over(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    quiet(probes.page)

    probes.page.clock.run_for(round(T_MS - since_fetch(probes.page)) - MARGIN_MS)
    quiet(probes.page)
    probes.page.clock.run_for(2 * MARGIN_MS)

    assert_names(reported(probes.page), a)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_an_id_short_of_the_margin_past_the_render_is_waited_out(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)
    # An id from right after the check's render: not CATCH_UP_MARGIN past it.
    publish_heard(probes, bystander)
    probes.page.clock.run_for(T_MS)
    quiet(probes.page)

    pass_render(probes.page)
    publish_heard(probes, bystander)

    assert_names(reported(probes.page), a)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_handover_during_the_wait_reports_nothing(probes: Probes) -> None:
    a, bystander, added = probes.new(), probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)

    insert(probes.page, render_probe(probes.page, added))
    opened(probes.page, 2)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)

    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_refresh_in_flight_when_the_check_would_report_reports_nothing(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a])
    stale_check(probes, a)
    pass_render(probes.page)

    probes.plan(a, delays=[3000])
    publish_heard(probes, a)
    until_sent(probes.page, a, 1)
    probes.page.clock.run_for(T_MS)
    quiet(probes.page)
    until_ended(probes.page, a, 1)

    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_fragment_refreshed_during_the_wait_reports_nothing(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)
    # By hand: no frame, so no id past the render comes with it.
    probes.page.evaluate("(key) => htmx.trigger(lf.W(key), 'lf:refresh')", a)
    until_ended(probes.page, a, 1)
    probes.page.wait_for_function("(key) => lf.W(key).dataset.lfVersion === 'v2'", arg=a, timeout=SCRIPT_MS)

    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)

    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_an_unmarked_200_on_the_check_ends_it(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a])
    foreign = f'<div data-lf-fragment="testapp.probe" data-lf-key="{a}" data-lf-version="v2" data-lf-at="1">x</div>'
    routed: list[str] = []

    def answer(route: Route) -> None:
        routed.append(route.request.url)
        route.fulfill(status=HTTPStatus.OK, content_type="text/html", body=foreign)

    probes.page.route(f"**/_live/f/testapp.probe/{a}/", answer, times=1)
    turn(probes.page)
    answered(probes.page, 1, read=False)
    assert len(routed) == 1

    # It ended without waiting: the next turn checks again, and finds it fresh.
    turn(probes.page)
    answered(probes.page, 2)
    probes.page.clock.run_for(T_MS)

    assert checked(probes.page) == [a, a]
    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_rounds_go_on_in_dom_order(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    open_verified(probes, f=[a, b])

    for count in range(1, 5):
        turn(probes.page)
        answered(probes.page, count)

    assert checked(probes.page) == [a, b, a, b]


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_ref_whose_refresh_waits_out_its_jitter_is_not_picked(probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    # A refresh frame's jitter at its top, 250 ms.
    open_verified(probes, f=[a, b], init=HIGH)
    turn(probes.page)
    answered(probes.page, 1)
    turn(probes.page)
    answered(probes.page, 2)
    assert checked(probes.page) == [a, b]
    second = probes.page.evaluate("lf.fetches.filter((f) => f.url.startsWith('/_live/f/'))[1].sent")
    left = second + TURN_MS - probes.page.evaluate("performance.now()")
    # The page's time stands 100 ms before the third turn while the frame arrives.
    probes.page.clock.pause_at((probes.page.evaluate("Date.now()") + left - 100) / 1000)

    count = frames_naming(probes.page, ref(a))
    probes.publish(a)
    poll_until(probes.page, lambda: frames_naming(probes.page, ref(a)) > count)
    probes.page.clock.run_for(200)
    probes.page.clock.resume()
    answered(probes.page, 3)

    assert checked(probes.page) == [a, b, b]
    until_ended(probes.page, a, 1)


def poll_until(page: Page, test: Callable[[], bool]) -> None:
    """Waits in real time, without the page's timers: `wait_for_function` polls on them, and a
    paused clock holds them. Each round enters Playwright, which runs the route handlers and
    records the frames meanwhile."""
    deadline = time.monotonic() + SCRIPT_MS / 1000
    while not test():
        assert time.monotonic() < deadline
        page.evaluate("0")
        time.sleep(0.05)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_no_check_runs_while_the_stream_is_not_open(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    held = Streams(probes.page)
    held.holding = True
    probes.page.add_init_script(NO_JITTER)
    probes.open(probes.path(client="head", verify="1", f=[a]))
    held.wait()

    turn(probes.page)
    probes.page.wait_for_timeout(QUIET_MS)
    assert checked(probes.page) == []

    held.release()
    opened(probes.page, 1)
    turn(probes.page)
    answered(probes.page, 1)
    assert checked(probes.page) == [a]


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_check_still_fetching_holds_no_later_turn(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    held: list[Route] = []

    def hold(route: Route) -> None:
        # A bound `list.append` can't be a handler: Playwright marks the handler it is given.
        held.append(route)

    probes.page.route(f"**/_live/f/testapp.probe/{a}/", hold, times=1)
    turn(probes.page)
    poll_until(probes.page, lambda: len(held) == 1)

    # Only a check that waits for an id holds the turns; one whose fetch never answers doesn't.
    stale_check(probes, a, count=2)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    assert_names(reported(probes.page), a)
    # Its answer, coming last, starts nothing.
    held[0].fulfill(status=HTTPStatus.OK, headers={"LF-Response": "1"}, body=render_probe(probes.page, a))
    probes.page.wait_for_timeout(QUIET_MS)
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, bystander)
    probes.page.wait_for_timeout(QUIET_MS)
    assert len(reports(probes.page)) == 1


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_network_error_on_the_check_ends_it(probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a])
    probes.page.route(f"**/_live/f/testapp.probe/{a}/", lambda route: route.abort(), times=1)
    turn(probes.page)
    answered(probes.page, 1, read=False)
    probes.page.wait_for_timeout(QUIET_MS)

    turn(probes.page)
    answered(probes.page, 2)

    assert checked(probes.page) == [a, a]
    assert probes.page.evaluate("lfUnhandled") == []


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_the_margin_counts_from_the_fetched_render(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    # The page's render is now well over CATCH_UP_MARGIN older than the check's will be.
    probes.page.wait_for_timeout(PASS_MS + 1000)
    stale_check(probes, a)

    publish_heard(probes, bystander)
    probes.page.clock.run_for(T_MS)

    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_handover_after_an_id_passed_during_t_reports_nothing(probes: Probes) -> None:
    a, bystander, added = probes.new(), probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    stale_check(probes, a)
    pass_render(probes.page)
    # An id past the render, on the stream the check watches, before T is over.
    publish_heard(probes, bystander)

    insert(probes.page, render_probe(probes.page, added))
    opened(probes.page, 2)
    probes.page.clock.run_for(T_MS)

    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_the_discard_counts_from_when_the_check_was_sent(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_verified(probes, f=[a, bystander])
    # The check's answer comes 4 s after it was sent.
    probes.plan(a, delays=[4000])
    stale_check(probes, a)
    pass_render(probes.page)
    probes.page.clock.run_for(round(DISCARD_MS - since_fetch(probes.page)) + MARGIN_MS)

    publish_heard(probes, bystander)

    quiet(probes.page)


# Holds every frame, not `open` or `error`, of a stream created while `lfHold` is set, until
# `lfRelease()`: the network delivering a stream's headers now and its frames later.
HOLD = """
(() => {
  const Base = window.EventSource;
  const held = [];
  const holders = [];
  window.EventSource = class extends Base {
    constructor(url, init) {
      super(url, init);
      this.lfHold = Boolean(window.lfHold);
      if (this.lfHold) holders.push(this);
    }
    addEventListener(type, listener, options) {
      if (type === 'open' || type === 'error' || typeof listener !== 'function') {
        return super.addEventListener(type, listener, options);
      }
      const self = this;
      const outer = function (e) {
        if (self.lfHold) { held.push(() => listener.call(self, e)); return undefined; }
        return listener.call(this, e);
      };
      return super.addEventListener(type, outer, options);
    }
  };
  window.lfRelease = () => {
    window.lfHold = false;
    for (const es of holders) es.lfHold = false;
    for (const run of held.splice(0)) run();
  };
})();
"""


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(90)
def test_a_warning_after_the_pick_that_names_the_ref_discards_the_check(probes: Probes) -> None:
    token = uuid.uuid4().hex[:6]
    keys = [f"{token}{n}" for n in range(200)]
    r = f"{token}r"
    probes.page.add_init_script(HOLD)
    open_verified(probes, f=keys)
    probes.version(r, "v1")
    # The 201st ref's stream opens, and its frames, the warning that drops the ref first, come later.
    probes.page.evaluate("() => { window.lfHold = true; }")
    insert(probes.page, render_probe(probes.page, r))
    opened(probes.page, 2)
    probes.version(r, "v2")
    assert checked(probes.page) == [r]
    turn(probes.page)
    answered(probes.page, 2)
    assert checked(probes.page) == [r, r]

    probes.page.evaluate("() => lfRelease()")
    assert warned(probes.page, 1)["data"] == {"dropped_refs": 1}
    probes.page.clock.run_for(T_MS)
    pass_render(probes.page)
    publish_heard(probes, keys[0])

    quiet(probes.page)


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_a_refresh_all_whose_refreshes_wait_out_their_jitter_reports_nothing(
    audited: Page, workers: tuple[Worker, Worker]
) -> None:
    worker, _ = workers
    assert worker.proxy is not None
    probes = Probes(audited, worker.url)
    a = probes.new()
    probes.version(a, "v1")
    # A refresh-all's jitter at its top, about 5 s.
    open_verified(probes, f=[a], init=HIGH)
    stale_check(probes, a)
    probes.page.clock.run_for(T_MS)
    pass_render(audited)

    # The listener's reconnect sends `refresh-all`, with an id past the render, on the stream.
    worker.proxy.down()
    worker.proxy.up()
    audited.wait_for_function("() => lf.streams[0].frames.some((f) => f.type === 'refresh-all')", timeout=SCRIPT_MS)
    until_ended(audited, a, 1, timeout=SCRIPT_MS)

    quiet(audited)
    assert len(streams(audited)) == 1
    assert streams(audited)[0]["errors"] == []


@pytest.mark.spec(VERIFY)
@pytest.mark.timeout(60)
def test_the_check_sends_the_session_cookie(probes: Probes, steady: str) -> None:
    username = uuid.uuid4().hex
    assert probes.page.request.post(f"{steady}/users/{username}/login/").status == HTTPStatus.OK
    response = probes.page.request.post(f"{steady}/rooms/", form={"name": "v1", "members": username})
    assert response.status == HTTPStatus.CREATED
    pk = int(response.text())
    probes.page.add_init_script(NO_JITTER)
    probes.page.goto(f"{steady}/live/?room={pk}&verify=1")
    opened(probes.page, 1)

    turn(probes.page)

    # A room shows only to its members: without the session the check gets a 403.
    assert answered(probes.page, 1)["status"] == HTTPStatus.OK
    assert checked(probes.page) == [str(pk)]

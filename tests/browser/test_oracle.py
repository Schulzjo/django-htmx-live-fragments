"""The oracle a scenario ends with: every fragment on each open page shows the version the
database gives now, verify mode checks every ref it picks without reporting, and the refs a
page's stream doesn't subscribe because the page is over a limit are left out
(docs/spec/acceptance.md#the-freshness-invariant).

Most pages are served with the heartbeat the oracle asks for, an hour, so the oracle runs Playwright's clock through
verify mode's turns in one step each; one page with a 5 s heartbeat shows the steps it takes
to keep a stream from going silent.
"""

from __future__ import annotations

import re
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from tests.browser.oracle import ORACLE_SETTINGS
from tests.browser.oracle import URL_BUDGET
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import open_page
from tests.browser.probes import until_ended
from tests.browser.streams import HELPERS
from tests.browser.streams import heartbeat
from tests.browser.streams import insert
from tests.browser.streams import ref
from tests.browser.streams import refs_of
from tests.browser.streams import render_probe
from tests.browser.streams import served
from tests.browser.streams import streams
from tests.browser.streams import warned
from tests.test_client_script import CLIENT

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

    from tests.browser.oracle import Oracle

INVARIANT = "acceptance.md#the-freshness-invariant"
# A check every 60 s, and the wait T of one that found a new version.
TURN_MS = 60_000
T_MS = 15_000
# Real time for the worker's clock to pass a check's render by CATCH_UP_MARGIN (5 s).
PASS_MS = 6000
SHORT_HEARTBEAT_SECONDS = 5


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("oracle"), "oracle", heartbeat(**ORACLE_SETTINGS)) as url:
        yield url


@pytest.fixture(scope="module")
def beating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(
        tmp_path_factory.mktemp("beating"), "beating", heartbeat(HEARTBEAT_SECONDS=SHORT_HEARTBEAT_SECONDS)
    ) as url:
        yield url


@pytest.fixture
def probes(oracle: Oracle, page: Page, steady: str) -> Probes:
    return Probes(page, steady)


def post(page: Page, url: str, form: dict[str, str | float | bool] | None = None) -> str:
    response = page.request.post(url, form=form or {})
    assert response.ok, (url, response.status, response.text())
    return response.text()


def checks(page: Page) -> list[str]:
    """The URL of each check verify mode has fetched, in order."""
    found: list[str] = page.evaluate(
        "lf.fetches.filter((f) => f.method === 'GET' && f.url.startsWith('/_live/f/')).map((f) => f.url)"
    )
    return found


def open_live(page: Page, url: str, query: str) -> None:
    page.goto(f"{url}/live/?{query}")
    page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)


def shows(page: Page, selector: str, text: str) -> None:
    page.wait_for_function(
        "([selector, text]) => [...document.querySelectorAll(selector)].every((el) => el.textContent.trim() === text)",
        arg=[selector, text],
        timeout=SCRIPT_MS,
    )


def report_on_a(probes: Probes) -> str:
    """Makes verify mode report a new probe, whose key it returns: a write without a publish,
    the check at the next turn, its wait, and a frame whose id passes the check's render."""
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_page(probes, f=[a, bystander], verify="1")
    probes.version(a, "v2")
    probes.page.clock.run_for(TURN_MS)
    probes.page.wait_for_function(
        "() => lf.fetches.some((f) => f.url.startsWith('/_live/f/') && f.read !== null)", timeout=SCRIPT_MS
    )
    probes.page.clock.run_for(T_MS)
    probes.page.wait_for_timeout(PASS_MS)
    probes.publish(bystander)
    # The report comes before the frame's refresh is sent.
    probes.page.wait_for_function("() => lf.refreshes().length > 0", timeout=SCRIPT_MS)
    return a


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_page_that_shows_the_current_state_passes_once_verify_mode_checked_every_ref(
    oracle: Oracle, page: Page, steady: str
) -> None:
    pk = uuid.uuid4().int % 2**62
    post(page, f"{steady}/notes/", {"pk": str(pk), "title": "first"})
    username = uuid.uuid4().hex
    post(page, f"{steady}/users/{username}/login/")
    room = post(page, f"{steady}/rooms/", {"name": "kitchen", "members": username})
    open_live(page, steady, f"note={pk}&form={pk}&room={room}&board={pk}&verify")
    post(page, f"{steady}/notes/{pk}/rename/", {"title": "second"})
    post(page, f"{steady}/rooms/{room}/rename/", {"name": "pantry"})
    shows(page, '[data-lf-fragment="testapp.note"]', "second")
    shows(page, '[data-lf-fragment="testapp.note_form"] .title', "second")
    shows(page, '[data-lf-fragment="testapp.room"]', "pantry")

    oracle.check()

    assert set(checks(page)) == {
        f"/_live/f/testapp.note/{pk}/",
        f"/_live/f/testapp.note_form/{pk}/",
        f"/_live/f/testapp.room/{room}/",
        f"/_live/f/testapp.note_board/{pk}/",
    }


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_write_without_refresh_fails_naming_the_ref_and_both_versions(oracle: Oracle, probes: Probes) -> None:
    a, b, unversioned = probes.new(), probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    open_page(probes, f=[a, b, unversioned], verify="1")

    probes.version(a, "v2")

    assert oracle.findings() == [f"/probes/: {ref(a)} shows version 'v1'; the database has 'v2'"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_an_old_render_served_by_a_cache_in_front_of_the_refresh_view_fails(oracle: Oracle, probes: Probes) -> None:
    """Verify mode compares the page with a fresh render, which the cache serves to every
    client; only the database's version shows the page is old."""
    a = probes.new(cache=True)
    probes.version(a, "v1")
    probes.cache(a)
    open_page(probes, f=[a], verify="1")
    probes.version(a, "v2")
    probes.publish(a)
    until_ended(probes.page, a, 1)
    assert probes.page.evaluate("(key) => lf.W(key).dataset.lfVersion", a) == "v1"

    assert oracle.findings() == [f"/probes/: {ref(a)} shows version 'v1'; the database has 'v2'"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_check_whose_render_differs_from_a_current_page_fails(oracle: Oracle, probes: Probes) -> None:
    """The page and the database agree, and the refresh view serves an old render: the oracle
    doesn't end before verify mode's check has been judged."""
    a = probes.new(cache=True)
    probes.version(a, "v1")
    probes.cache(a)
    probes.version(a, "v2")
    open_page(probes, f=[a], verify="1")

    assert oracle.findings() == [
        f"/probes/: verify mode's check of {ref(a)} answered version 'v1'; the page and the database have 'v2'"
    ]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_fragment_the_page_shows_that_the_user_may_no_longer_see_fails(
    oracle: Oracle, page: Page, steady: str
) -> None:
    username = uuid.uuid4().hex
    post(page, f"{steady}/users/{username}/login/")
    room = post(page, f"{steady}/rooms/", {"name": "kitchen", "members": username})
    open_live(page, steady, f"room={room}&verify")

    # Publishes nothing: no refresh tells the page the fragment is gone.
    post(page, f"{steady}/rooms/{room}/members/", {"members": ""})

    assert oracle.findings() == [f"/live/: testapp.room:{room} is on the page, and its fragment answers 403 now"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_check_that_isnt_a_marked_200_fails(oracle: Oracle, probes: Probes) -> None:
    # The page renders through the tag; the check is the probe's first refresh-view request.
    a = probes.new(statuses=[HTTPStatus.INTERNAL_SERVER_ERROR])
    probes.version(a, "v1")
    open_page(probes, f=[a], verify="1")

    assert oracle.findings() == [f"/probes/: verify mode's check of {ref(a)} answered 500"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_check_answered_by_an_unmarked_200_fails(oracle: Oracle, probes: Probes, steady: str) -> None:
    """As a proxy's or a login page's 200 would answer it."""
    a = probes.new()
    probes.version(a, "v1")

    def foreign(route: Route) -> None:
        route.fulfill(status=HTTPStatus.OK, content_type="text/html", body="<p>log in</p>")

    probes.page.route(f"{steady}/_live/f/testapp.probe/{a}/", foreign)
    open_page(probes, f=[a], verify="1")

    assert oracle.findings() == [f"/probes/: verify mode's check of {ref(a)} answered a 200 without LF-Response"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_ref_verify_mode_never_checks_fails(oracle: Oracle, probes: Probes) -> None:
    """Verify mode checks only while the tab is visible."""
    a = probes.new()
    probes.version(a, "v1")
    probes.page.add_init_script(
        "Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'});"
    )
    open_page(probes, f=[a], verify="1")

    assert oracle.findings() == [f"/probes/: verify mode didn't check {ref(a)}"]
    assert checks(probes.page) == []


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_page_without_verify_mode_fails(oracle: Oracle, probes: Probes) -> None:
    a = probes.new()
    probes.version(a, "v1")
    open_page(probes, f=[a])

    assert oracle.findings() == ["/probes/: verify mode is off"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_verify_report_earlier_in_the_test_fails_though_the_page_is_current_now(
    oracle: Oracle, probes: Probes
) -> None:
    a = report_on_a(probes)
    probes.publish(a)
    until_ended(probes.page, a, 1)

    (finding,) = oracle.findings()

    assert finding.startswith(
        f"/probes/: verify mode reported: django-live-fragments: verify mode: {ref(a)} still shows"
    )


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_ref_dropped_over_the_cap_is_left_out_and_a_subscribed_one_is_not(oracle: Oracle, probes: Probes) -> None:
    # 201 short refs fit the URL budget, and the stream subscribes the first MAX_REFS (200).
    token = uuid.uuid4().hex[:6]
    keys = [f"{token}{n}" for n in range(201)]
    probes.version(keys[0], "v1")
    probes.version(keys[200], "v1")
    open_page(probes, f=keys, verify="1")
    assert warned(probes.page, 0)["data"] == {"dropped_refs": 1}

    probes.version(keys[200], "v2")
    assert oracle.findings() == []
    probes.version(keys[0], "v2")
    assert oracle.findings() == [f"/probes/: {ref(keys[0])} shows version 'v1'; the database has 'v2'"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_ref_left_out_to_fit_the_url_budget_is_left_out_and_a_subscribed_one_is_not(
    oracle: Oracle, probes: Probes
) -> None:
    # About 83 bytes a ref: 80 of them pass the 6,000-byte budget.
    token = uuid.uuid4().hex
    keys = [f"{token}{n:032d}" for n in range(80)]
    probes.version(keys[0], "v1")
    probes.version(keys[-1], "v1")
    open_page(probes, f=keys, verify="1")
    assert ref(keys[-1]) not in refs_of(streams(probes.page)[0])

    probes.version(keys[-1], "v2")
    assert oracle.findings() == []
    probes.version(keys[0], "v2")
    assert oracle.findings() == [f"/probes/: {ref(keys[0])} shows version 'v1'; the database has 'v2'"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(120)
def test_on_a_short_heartbeat_the_oracles_turns_keep_the_stream_open(oracle: Oracle, page: Page, beating: str) -> None:
    probes = Probes(page, beating)
    a = probes.new()
    probes.version(a, "v1")
    open_page(probes, f=[a], verify="1")

    oracle.check()

    assert set(checks(page)) == {f"/_live/f/testapp.probe/{a}/"}
    # Never replaced as silent, which a turn run in one step would do after 10 s.
    assert len(streams(page)) == 1
    assert streams(page)[0]["closed"] is None


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_every_open_page_is_checked(oracle: Oracle, probes: Probes) -> None:
    a, b = probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    open_page(probes, f=[a], verify="1")
    other = probes.page.context.new_page()
    Probes(other, probes.live_url)
    other.goto(probes.live_url + probes.path(f=[b], client="head", verify="1"))
    other.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)

    probes.version(a, "v2")
    probes.version(b, "v2")

    assert oracle.findings() == [
        f"/probes/: {ref(a)} shows version 'v1'; the database has 'v2'",
        f"/probes/: {ref(b)} shows version 'v1'; the database has 'v2'",
    ]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_refs_named_in_failed_refs_or_skipped_refs_are_not_expected_checked(oracle: Oracle, probes: Probes) -> None:
    """Verify mode never picks them."""
    failed, skipped, control = probes.new(raises=[1]), probes.new(skips=[1]), probes.new()
    for key in (failed, skipped, control):
        probes.version(key, "v1")
    open_page(probes, f=[failed, skipped, control], verify="1")
    assert warned(probes.page, 0)["data"] == {"failed_refs": [ref(failed)], "skipped_refs": [ref(skipped)]}

    assert oracle.findings() == []
    assert set(checks(probes.page)) == {f"/_live/f/testapp.probe/{control}/"}


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_refs_named_in_failed_refs_or_skipped_refs_are_compared(oracle: Oracle, probes: Probes) -> None:
    """Each new stream names them again and the client refreshes them, so their refreshes
    fail here: otherwise the page would legitimately show the new version."""
    error = [HTTPStatus.INTERNAL_SERVER_ERROR]
    failed, skipped = probes.new(raises=[1], statuses=error), probes.new(skips=[1], statuses=error)
    for key in (failed, skipped):
        probes.version(key, "v1")
    open_page(probes, f=[failed, skipped], verify="1")
    assert warned(probes.page, 0)["data"] == {"failed_refs": [ref(failed)], "skipped_refs": [ref(skipped)]}

    probes.version(failed, "v2")
    probes.version(skipped, "v2")

    assert oracle.findings() == [
        f"/probes/: {ref(failed)} shows version 'v1'; the database has 'v2'",
        f"/probes/: {ref(skipped)} shows version 'v1'; the database has 'v2'",
    ]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_verify_report_from_a_page_closed_before_the_check_fails(oracle: Oracle, probes: Probes) -> None:
    report_on_a(probes)
    probes.page.close()

    (finding,) = oracle.findings()

    assert finding.startswith("a closed page: verify mode reported: django-live-fragments: verify mode: ")


# A page whose stream never hears of a fragment inserted later: the client's observer of
# `document.body` sees nothing, as if the client had missed the change.
DEAF = """
(() => {
  const observe = MutationObserver.prototype.observe;
  MutationObserver.prototype.observe = function (target, options) {
    if (target === document.body) return;
    return observe.call(this, target, options);
  };
})();
"""


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_ref_missing_from_a_url_within_the_budget_is_compared(oracle: Oracle, probes: Probes) -> None:
    """Only a ref the client left out to fit the budget is under the third exception."""
    a, b = probes.new(), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    probes.page.add_init_script(HELPERS)
    probes.page.add_init_script(DEAF)
    open_page(probes, f=[a], verify="1")
    insert(probes.page, render_probe(probes.page, b))
    assert refs_of(streams(probes.page)[-1]) == [ref(a)]

    probes.version(b, "v2")

    assert oracle.findings() == [f"/probes/: {ref(b)} shows version 'v1'; the database has 'v2'"]


# Keeps every element that a refresh finds gone, marked `data-lf-gone` (client.md#results).
KEEP_GONE = "document.addEventListener('lf:gone', (event) => event.preventDefault());"


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_an_element_marked_gone_whose_fragment_answers_now_fails(oracle: Oracle, probes: Probes) -> None:
    # Gone to the refresh view's request, there to the endpoint's.
    a, b = probes.new(statuses=[HTTPStatus.NOT_FOUND]), probes.new()
    probes.version(a, "v1")
    probes.version(b, "v1")
    probes.page.add_init_script(KEEP_GONE)
    open_page(probes, f=[a, b], verify="1")
    probes.publish(a)
    probes.page.wait_for_function("(key) => lf.W(key).hasAttribute('data-lf-gone')", arg=a, timeout=SCRIPT_MS)

    assert oracle.findings() == [f"/probes/: {ref(a)} is marked gone, and its fragment answers 200 now"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_an_element_marked_gone_whose_fragment_is_gone_passes(oracle: Oracle, page: Page, steady: str) -> None:
    username = uuid.uuid4().hex
    post(page, f"{steady}/users/{username}/login/")
    room = post(page, f"{steady}/rooms/", {"name": "kitchen", "members": username})
    page.add_init_script(KEEP_GONE)
    open_live(page, steady, f"room={room}&verify")
    post(page, f"{steady}/rooms/{room}/members/", {"members": ""})
    # A refresh by hand: the room's members changed without a publish.
    page.evaluate("() => htmx.trigger(document.querySelector('[data-lf-fragment]'), 'lf:refresh')")
    page.wait_for_function("() => document.querySelector('[data-lf-fragment]').hasAttribute('data-lf-gone')")

    assert oracle.findings() == []


def over_budget(probes: Probes) -> list[str]:
    """Keys of 64 characters, about 83 bytes a ref: the URL keeps the first 71 of 80."""
    token = uuid.uuid4().hex
    return [f"{token}{n:032d}" for n in range(80)]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_ref_the_url_would_now_have_room_for_is_compared(oracle: Oracle, probes: Probes) -> None:
    """Left out when the URL was built, and within the budget once another ref left the page."""
    keys = over_budget(probes)
    probes.version(keys[71], "v1")
    probes.page.add_init_script(HELPERS)
    probes.page.add_init_script(DEAF)
    open_page(probes, f=keys, verify="1")
    assert ref(keys[71]) not in refs_of(streams(probes.page)[-1])
    probes.page.evaluate("(key) => lf.W(key).remove()", keys[0])

    probes.version(keys[71], "v2")

    assert oracle.findings() == [f"/probes/: {ref(keys[71])} shows version 'v1'; the database has 'v2'"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_ref_missing_from_a_url_that_left_others_out_is_compared(oracle: Oracle, probes: Probes) -> None:
    """A ref first in DOM order is within the budget, whatever the URL left out."""
    keys = over_budget(probes)
    first = f"{uuid.uuid4().hex}{'f' * 32}"
    probes.version(first, "v1")
    probes.page.add_init_script(HELPERS)
    probes.page.add_init_script(DEAF)
    open_page(probes, f=keys, verify="1")
    insert(probes.page, render_probe(probes.page, first), first=True)

    probes.version(first, "v2")

    assert oracle.findings() == [f"/probes/: {ref(first)} shows version 'v1'; the database has 'v2'"]


@pytest.mark.spec(INVARIANT)
@pytest.mark.timeout(60)
def test_a_current_page_with_many_refs_passes(oracle: Oracle, probes: Probes) -> None:
    """Verify mode checks one ref a turn: the oracle's heartbeat leaves room for them all."""
    keys = [probes.new() for _ in range(15)]
    for key in keys:
        probes.version(key, "v1")
    open_page(probes, f=keys, verify="1")

    assert oracle.findings() == []
    assert set(checks(probes.page)) == {f"/_live/f/testapp.probe/{key}/" for key in keys}


def test_the_oracles_url_budget_is_the_clients() -> None:
    # The oracle leaves out what the client would, which it computes with the client's budget.
    found = re.search(r"const URL_BUDGET = (\d+);", CLIENT.read_text())

    assert found is not None
    assert int(found[1]) == URL_BUDGET

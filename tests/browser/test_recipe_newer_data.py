"""The newer-data recipe in a browser: an empty fragment with a `version()` tells the user that
their orders changed, and no row moves.

The test project holds the recipe as recipes.md writes it: `OrdersChanged` (`orders.changed`),
the region (`testapp/_orders.html`) and the script (`static/testapp/newer_data.js`). Orders are
added through the server: by the user's own form, which answers with the region, or for the
user by someone else (`/orders/for/<username>/`). Every page is audited when the test ends.
"""

from __future__ import annotations

import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page

RECIPE = "recipes.md#offering-newer-data"
NOTICE_SHOWN = "() => !document.getElementById('orders-newer').hidden"
ROWS = "() => [...document.querySelectorAll('tr.order')].map((row) => row.textContent)"
# Every refresh of the fragment the page sent has ended.
REFRESHES_ENDED = """(n) => {
  const sent = lf.requests.filter((r) => r.method === 'GET' && r.url.startsWith('/_live/f/orders.changed/'));
  return sent.length >= n && sent.every((r) => r.ended !== null);
}"""


@pytest.fixture
def audited() -> Iterator[list[Page]]:
    pages: list[Page] = []
    yield pages
    for page in pages:
        audit(page)


class Orders:
    def __init__(self, page: Page, live_url: str) -> None:
        self.page = page
        self.live_url = live_url
        Probes(page, live_url)
        page.add_init_script(NO_JITTER)
        self.user = uuid.uuid4().hex
        self.post(f"/users/{self.user}/login/", expect="logged in")

    def post(self, path: str, *, expect: str, form: dict[str, str | float | bool] | None = None) -> None:
        response = self.page.request.post(self.live_url + path, form=form)
        assert (response.status, response.text()) == (HTTPStatus.OK, expect)

    def add_by_someone_else(self, title: str) -> None:
        self.post(f"/orders/for/{self.user}/", form={"title": title}, expect="added")

    def open(self) -> None:
        """Opens the page once its stream is open and nothing is in flight."""
        self.page.goto(f"{self.live_url}/orders/?sort=title")
        self.page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)
        self.page.evaluate("lf.settled()")

    def refreshed(self, count: int) -> None:
        self.page.wait_for_function(REFRESHES_ENDED, arg=count, timeout=HELD_MS)
        self.page.evaluate("lf.settled()")

    def sent(self) -> int:
        found: int = self.page.evaluate(
            "() => lf.requests.filter((r) => r.method === 'GET' && r.url.startsWith('/_live/f/orders.changed/')).length"
        )
        return found

    def notice_shown(self) -> bool:
        shown: bool = self.page.evaluate(NOTICE_SHOWN)
        return shown

    def rows(self) -> list[str]:
        found: list[str] = self.page.evaluate(ROWS)
        return found


@pytest.fixture
def orders(page: Page, live_url: str, audited: list[Page]) -> Orders:
    audited.append(page)
    return Orders(page, live_url)


@pytest.mark.spec(RECIPE)
def test_another_users_change_shows_the_notice_and_moves_no_row(orders: Orders) -> None:
    orders.add_by_someone_else("first")
    orders.open()
    assert orders.rows() == ["first"]
    assert not orders.notice_shown()

    orders.add_by_someone_else("second")
    orders.page.wait_for_function(NOTICE_SHOWN, timeout=HELD_MS)

    assert orders.rows() == ["first"]


@pytest.mark.spec(RECIPE)
def test_the_catch_up_after_a_load_shows_no_notice(orders: Orders) -> None:
    orders.add_by_someone_else("first")
    # Loaded within the catch-up window of that change: the page refreshes the fragment once.
    orders.open()
    orders.refreshed(1)

    assert not orders.notice_shown()
    assert orders.rows() == ["first"]


@pytest.mark.spec(RECIPE)
def test_the_users_own_action_ends_without_a_notice(orders: Orders) -> None:
    orders.open()
    # Someone else's change shows the notice first; the user's action then re-renders it hidden.
    orders.add_by_someone_else("theirs")
    orders.page.wait_for_function(NOTICE_SHOWN, timeout=HELD_MS)
    orders.page.evaluate("lf.settled()")
    sent = orders.sent()

    orders.page.fill("#order-title", "mine")
    orders.page.click("#order-add")
    orders.page.wait_for_function(f"() => ({ROWS})().includes('mine')", timeout=HELD_MS)
    # The publish of the user's own change refreshes the fragment the region brought along.
    orders.refreshed(sent + 1)
    time.sleep(0.5)

    assert not orders.notice_shown()
    assert orders.rows() == ["theirs", "mine"]


@pytest.mark.spec(RECIPE)
def test_loading_the_newer_data_removes_the_notice(orders: Orders) -> None:
    orders.open()
    orders.add_by_someone_else("theirs")
    orders.page.wait_for_function(NOTICE_SHOWN, timeout=HELD_MS)

    orders.page.click("#orders-newer a")
    orders.page.wait_for_function(f"() => ({ROWS})().includes('theirs')", timeout=HELD_MS)
    assert orders.page.url == f"{orders.live_url}/orders/?sort=title"
    orders.page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)
    orders.refreshed(1)

    assert not orders.notice_shown()

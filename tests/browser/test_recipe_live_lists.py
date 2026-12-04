"""Live lists in a browser (docs/spec/recipes.md#live-lists): another user adds, deletes,
edits and moves cards, and Bob's page of two boards follows, in each layout the recipe
writes: pattern A (`board.cards`, the cards plain markup), pattern B (`board.live_cards`, a
container of `board.card`), and pattern B as table rows (`board.card_table` of
`board.card_row`, whose wrapper is the `<tr>`).

Alice writes through the server from her own cookie jar, with the board's services; Bob's
page runs verify mode under the oracle, which every test ends with: a list or a card left
stale anywhere on the page fails it, not only the one the test looks at.
"""

from __future__ import annotations

import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.browser.oracle import ORACLE_SETTINGS
from tests.browser.probes import HELD_MS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import audit
from tests.browser.streams import heartbeat
from tests.browser.streams import served

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import APIRequestContext
    from playwright.sync_api import Page
    from playwright.sync_api import Playwright

    from tests.browser.oracle import Oracle

LIVE_LISTS = "recipes.md#live-lists"
PATTERN_A = "recipes.md#pattern-a-the-list-is-one-fragment"
PATTERN_B = "recipes.md#pattern-b-a-live-container-with-live-items"
# Each layout's container and, in pattern B, its item.
LAYOUTS = {
    "a": ("board.cards", None),
    "b": ("board.live_cards", "board.card"),
    "rows": ("board.card_table", "board.card_row"),
}
# Long enough after the last change for a catch-up frame or a handover's debounce to show.
QUIET_MS = 500

layouts = pytest.mark.parametrize(
    "layout",
    [
        pytest.param("a", marks=pytest.mark.spec(PATTERN_A)),
        pytest.param("b", marks=pytest.mark.spec(PATTERN_B)),
        pytest.param("rows", marks=pytest.mark.spec(PATTERN_B)),
    ],
)

# The titles a board's list shows, in order, or null while it isn't on the page; in a table,
# null unless every card's wrapper is a row of the list's own `<tbody>`.
TITLES = """([name, key, item]) => {
  const list = document.querySelector(`[data-lf-fragment="${name}"][data-lf-key="${key}"]`);
  if (!list) return null;
  if (item === 'board.card_row') {
    const body = list.querySelector('table > tbody');
    const rows = [...list.querySelectorAll(`[data-lf-fragment="${item}"]`)];
    if (!body || rows.some((row) => row.tagName !== 'TR' || row.parentElement !== body)) return null;
  }
  return [...list.querySelectorAll('.card')].map((el) => el.textContent);
}"""
# The page has one stream, open, no refresh in flight, and nothing has changed for a while.
QUIET = """(quiet) => {
  const last = lf.streams.at(-1);
  return !!last && last.opened !== null && lf.openStreams() === 1
    && lf.requests.every((r) => r.ended !== null) && lf.sinceChange() >= quiet;
}"""
# Whether the newest open stream's URL names `ref`.
SUBSCRIBED = """(ref) => {
  const open = lf.streams.filter((s) => s.opened !== null && s.closed === null && s.refused === null);
  return open.length > 0 && new URL(open.at(-1).url, location.href).searchParams.getAll('f').includes(ref);
}"""
# How many refresh-view requests the page has sent for each URL.
SENT = """() => {
  const sent = {};
  for (const r of lf.requests) {
    if (r.method === 'GET' && r.url.startsWith('/_live/f/')) sent[r.url] = (sent[r.url] ?? 0) + 1;
  }
  return sent;
}"""


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("lists"), "lists", heartbeat(**ORACLE_SETTINGS)) as url:
        yield url


class Lists:
    """Bob's page of two boards in one layout, and Alice, who shares both and changes them."""

    def __init__(self, oracle: Oracle, page: Page, alice: APIRequestContext, url: str, layout: str) -> None:
        self.oracle = oracle
        self.page = page
        self.alice = alice
        self.url = url
        self.layout = layout
        self.container, self.item = LAYOUTS[layout]
        bob, alice_name = uuid.uuid4().hex, uuid.uuid4().hex
        self.request(page.request, f"/users/{bob}/login/", expect="logged in")
        self.request(alice, f"/users/{alice_name}/login/", expect="logged in")
        members = f"{alice_name},{bob}"
        self.first = int(
            self.post("/boards/new/", form={"name": "first", "members": members}, status=HTTPStatus.CREATED)
        )
        self.second = int(
            self.post("/boards/new/", form={"name": "second", "members": members}, status=HTTPStatus.CREATED)
        )

    def request(
        self,
        sender: APIRequestContext,
        path: str,
        *,
        form: dict[str, str | float | bool] | None = None,
        expect: str | None = None,
        status: int = HTTPStatus.OK,
    ) -> str:
        response = sender.post(self.url + path, form=form)
        assert response.status == status, (path, response.status, response.text())
        if expect is not None:
            assert response.text() == expect
        return response.text()

    def post(
        self, path: str, *, form: dict[str, str | float | bool], expect: str | None = None, status: int = HTTPStatus.OK
    ) -> str:
        """Alice's request."""
        return self.request(self.alice, path, form=form, expect=expect, status=status)

    def add(self, board: int, title: str, position: int) -> int:
        added = self.post(
            f"/boards/{board}/cards/", form={"title": title, "position": position}, status=HTTPStatus.CREATED
        )
        return int(added)

    def edit(self, card: int, title: str) -> None:
        """Edits the card's title with the service of the page's pattern: pattern A's
        publishes the board too, since its list renders the title."""
        self.post(f"/cards/{card}/edit/", form={"title": title, "pattern": self.layout}, expect="edited")

    def reorder(self, card: int, position: int) -> None:
        """Moves the card within its board: an edit of the field the list sorts on."""
        self.post(f"/cards/{card}/edit/", form={"position": position, "pattern": self.layout}, expect="edited")

    def delete(self, card: int) -> None:
        self.post(f"/cards/{card}/delete/", form={}, expect="deleted")

    def move(self, card: int, board: int) -> None:
        self.post(f"/cards/{card}/move/", form={"board": board}, expect="moved")

    def open(self) -> None:
        self.page.goto(f"{self.url}/boards/?pattern={self.layout}&board={self.first}&board={self.second}&verify")
        self.until_quiet()

    def until_quiet(self) -> None:
        self.page.wait_for_function(QUIET, arg=QUIET_MS, timeout=HELD_MS + QUIET_MS)

    def titles(self, board: int) -> list[str] | None:
        found: list[str] | None = self.page.evaluate(TITLES, [self.container, str(board), self.item])
        return found

    def until_shows(self, board: int, titles: list[str]) -> None:
        try:
            self.page.wait_for_function(
                "([args, titles]) => JSON.stringify((" + TITLES + ")(args)) === JSON.stringify(titles)",
                arg=[[self.container, str(board), self.item], titles],
                timeout=HELD_MS,
            )
        except PlaywrightTimeoutError:
            pytest.fail(f"board {board} shows {self.titles(board)}, not {titles}")
        self.until_quiet()

    def until_subscribed(self, card: int, *, subscribed: bool = True) -> None:
        ref = f"{self.item}:{card}"
        self.page.wait_for_function(
            f"(ref) => {'' if subscribed else '!'}({SUBSCRIBED})(ref)", arg=ref, timeout=SCRIPT_MS
        )

    def sent(self) -> dict[str, int]:
        found: dict[str, int] = self.page.evaluate(SENT)
        return found

    def check(self) -> None:
        self.oracle.check()
        audit(self.page)


@pytest.fixture
def lists(oracle: Oracle, page: Page, playwright: Playwright, steady: str, layout: str) -> Iterator[Lists]:
    alice = playwright.request.new_context()
    page.add_init_script(NO_JITTER)
    try:
        yield Lists(oracle, page, alice, steady, layout)
    finally:
        alice.dispose()


@pytest.mark.spec(LIVE_LISTS)
@pytest.mark.required("live lists")
@layouts
def test_a_card_another_user_adds_appears(lists: Lists) -> None:
    lists.add(lists.first, "one", 10)
    lists.add(lists.first, "two", 20)
    lists.add(lists.second, "three", 10)
    lists.open()
    assert (lists.titles(lists.first), lists.titles(lists.second)) == (["one", "two"], ["three"])

    new = lists.add(lists.first, "new", 15)

    lists.until_shows(lists.first, ["one", "new", "two"])
    if lists.item:
        lists.until_subscribed(new)
    # Only a subscription brings the new card's own topic to the page.
    lists.edit(new, "new, edited")
    lists.until_shows(lists.first, ["one", "new, edited", "two"])
    assert lists.titles(lists.second) == ["three"]
    lists.check()


@pytest.mark.spec(LIVE_LISTS)
@pytest.mark.required("live lists")
@layouts
def test_a_card_another_user_deletes_leaves_the_page(lists: Lists) -> None:
    gone = lists.add(lists.first, "one", 10)
    lists.add(lists.first, "two", 20)
    lists.add(lists.second, "three", 10)
    lists.open()
    if lists.item:
        lists.until_subscribed(gone)

    lists.delete(gone)

    lists.until_shows(lists.first, ["two"])
    if lists.item:
        lists.until_subscribed(gone, subscribed=False)
    assert lists.titles(lists.second) == ["three"]
    lists.check()


@pytest.mark.spec(LIVE_LISTS)
@pytest.mark.required("live lists")
@layouts
def test_a_card_another_user_edits_shows_its_new_title(lists: Lists) -> None:
    lists.add(lists.first, "one", 10)
    edited = lists.add(lists.first, "two", 20)
    lists.add(lists.second, "three", 10)
    lists.open()
    before = lists.sent()

    lists.edit(edited, "two, edited")

    lists.until_shows(lists.first, ["one", "two, edited"])
    after = lists.sent()
    refreshed = {url: after[url] - before.get(url, 0) for url in after if after[url] != before.get(url, 0)}
    if lists.item:
        # Pattern B: only the edited card re-renders, neither list nor any other card.
        assert refreshed == {f"/_live/f/{lists.item}/{edited}/": 1}
    else:
        # Pattern A: the edited card's list re-renders, the other board's doesn't.
        assert refreshed == {f"/_live/f/{lists.container}/{lists.first}/": 1}
    assert lists.titles(lists.second) == ["three"]
    lists.check()


@pytest.mark.spec(LIVE_LISTS)
@pytest.mark.required("live lists")
@layouts
def test_a_card_another_user_moves_leaves_one_board_for_the_other(lists: Lists) -> None:
    lists.add(lists.first, "one", 10)
    moved = lists.add(lists.first, "two", 20)
    lists.add(lists.second, "three", 10)
    lists.open()

    lists.move(moved, lists.second)

    lists.until_shows(lists.first, ["one"])
    lists.until_shows(lists.second, ["three", "two"])
    if lists.item:
        lists.until_subscribed(moved)
    # The moved card still follows its own edits, now in the other board.
    lists.edit(moved, "two, moved")
    lists.until_shows(lists.second, ["three", "two, moved"])
    assert lists.titles(lists.first) == ["one"]
    lists.check()


@pytest.mark.spec(LIVE_LISTS)
@pytest.mark.required("live lists")
@layouts
def test_a_card_another_user_reorders_moves_within_its_board(lists: Lists) -> None:
    lists.add(lists.first, "one", 10)
    reordered = lists.add(lists.first, "two", 20)
    lists.add(lists.second, "three", 10)
    lists.open()
    before = lists.sent()

    lists.reorder(reordered, 5)

    lists.until_shows(lists.first, ["two", "one"])
    container = f"/_live/f/{lists.container}/{lists.first}/"
    assert lists.sent().get(container, 0) > before.get(container, 0)
    # The reordered card still follows its own edits.
    lists.edit(reordered, "two, reordered")
    lists.until_shows(lists.first, ["two, reordered", "one"])
    assert lists.titles(lists.second) == ["three"]
    lists.check()

"""The replacing-polling recipe in a browser: a timed refresh by hand, set by the fragment's
own answer, for text that depends on the time and for progress inside an open transaction.

The test project holds the recipe as recipes.md writes it: `JobStatus` (`testapp.job_status`),
its template and the script (`static/testapp/refresh_in.js`). A job is created, run, finished
and published through the server (`/jobs/<key>/…`); a running job's progress lives outside
the database, in the worker's memory. Every page is audited when the test ends.
"""

from __future__ import annotations

import threading
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import requests

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page

RECIPE = "recipes.md#replacing-polling"
PUBLISHING = "publishing.md#refreshtopic-str-using-str--none--none---none"
# A job that never becomes overdue within a test.
NEVER = 600


@pytest.fixture
def audited() -> Iterator[list[Page]]:
    pages: list[Page] = []
    yield pages
    for page in pages:
        audit(page)


class Jobs:
    def __init__(self, page: Page, live_url: str) -> None:
        self.page = page
        self.live_url = live_url
        Probes(page, live_url)
        page.add_init_script(NO_JITTER)

    def post(self, path: str, *, expect: str, form: dict[str, str | float | bool] | None = None) -> None:
        response = self.page.request.post(self.live_url + path, form=form, timeout=60_000)
        assert (response.status, response.text()) == (HTTPStatus.OK, expect)

    def start(self, *, total: int, expected: float) -> str:
        key = uuid.uuid4().hex
        self.post(f"/jobs/{key}/", form={"total": str(total), "expected": str(expected)}, expect="started")
        return key

    def open(self, key: str) -> None:
        """Opens the job's page once its stream is open and the catch-up refresh of the job
        started just before has landed."""
        self.page.goto(f"{self.live_url}/jobs/?key={key}")
        self.page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)
        self.page.wait_for_function(
            "(key) => lf.refreshesOf(key).length > 0 && lf.refreshesOf(key).every((r) => r.ended !== null)",
            arg=key,
            timeout=HELD_MS,
        )
        self.page.evaluate("lf.settled()")

    def text(self, key: str) -> str:
        found: str = self.page.evaluate("(key) => lf.W(key).textContent.trim()", key)
        return found

    def until_text(self, key: str, text: str, timeout: float = HELD_MS) -> None:
        self.page.wait_for_function(
            "([key, text]) => lf.W(key)?.textContent.trim() === text", arg=[key, text], timeout=timeout
        )

    def frames(self, key: str) -> list[dict[str, Any]]:
        """The stream's `refresh` frames that name the job's fragment."""
        found: list[dict[str, Any]] = self.page.evaluate(
            "(key) => lf.streams.flatMap((s) => s.frames).filter((f) => f.type === 'refresh' && f.data.includes(key))",
            key,
        )
        return found


@pytest.fixture
def jobs(page: Page, live_url: str, audited: list[Page]) -> Jobs:
    audited.append(page)
    return Jobs(page, live_url)


@pytest.mark.spec(RECIPE)
def test_text_changes_once_its_time_is_up_without_a_publish(jobs: Jobs) -> None:
    key = jobs.start(total=3, expected=3)
    jobs.open(key)
    assert jobs.text(key) == "File 0 of 3"
    frames = len(jobs.frames(key))

    jobs.until_text(key, "Taking longer than expected", timeout=8000)

    assert len(jobs.frames(key)) == frames


@pytest.mark.spec(RECIPE)
def test_each_answer_sets_the_next_timer_and_finished_ends_them(jobs: Jobs) -> None:
    key = jobs.start(total=3, expected=2)
    jobs.open(key)
    # The answer that made the text overdue set the next look.
    jobs.until_text(key, "Taking longer than expected", timeout=8000)
    assert jobs.page.evaluate("(key) => lf.W(key).querySelector('[data-refresh-in]').dataset.refreshIn", key) == "60"

    jobs.post(f"/jobs/{key}/finish/", expect="finished")
    jobs.until_text(key, "Finished")
    jobs.page.evaluate("lf.settled()")
    assert jobs.page.evaluate("(key) => lf.W(key).querySelector('[data-refresh-in]')", key) is None
    sent = len(requests(jobs.page, key))
    time.sleep(3)
    assert len(requests(jobs.page, key)) == sent


@pytest.mark.spec(RECIPE)
def test_a_publish_in_between_leaves_one_timer(jobs: Jobs) -> None:
    key = jobs.start(total=3, expected=NEVER)
    jobs.open(key)
    jobs.page.evaluate("(key) => { window.lfFirst = lf.W(key).querySelector('[data-refresh-in]'); }", key)
    before = len(requests(jobs.page, key))

    jobs.post(f"/jobs/{key}/files/", expect="added")
    jobs.page.wait_for_function("() => !window.lfFirst.isConnected", timeout=HELD_MS)
    jobs.page.evaluate("lf.settled()")
    assert jobs.text(key) == "File 0 of 4"
    after_publish = len(requests(jobs.page, key))
    assert after_publish == before + 1
    # Both timers would fire long after the test; the replaced one is fired now, by hand.
    jobs.page.evaluate("() => htmx.trigger(window.lfFirst, 'lf:refresh')")
    time.sleep(1)
    assert len(requests(jobs.page, key)) == after_publish


@pytest.mark.spec(RECIPE)
@pytest.mark.spec(PUBLISHING)
def test_progress_inside_an_open_transaction_shows_before_the_commit(jobs: Jobs) -> None:
    key = jobs.start(total=3, expected=NEVER)
    ran: list[BaseException | None] = []
    # Playwright's sync API belongs to the test's thread: the job's request, which answers
    # only once it committed, is sent from another thread without it.
    runner = threading.Thread(target=_post, args=(jobs.live_url + f"/jobs/{key}/run/", ran))
    runner.start()
    try:
        # A page opened while the job runs; one rendered before its first file looks again
        # only when the job would be overdue, so it is loaded again.
        deadline = time.monotonic() + 10
        jobs.open(key)
        while jobs.text(key) != "File 1 of 3" and time.monotonic() < deadline:
            jobs.open(key)
        assert jobs.text(key) == "File 1 of 3"
        frames = len(jobs.frames(key))
        jobs.post(f"/jobs/{key}/step/", expect="stepped")
        jobs.until_text(key, "File 2 of 3")
        jobs.post(f"/jobs/{key}/step/", expect="stepped")
        jobs.until_text(key, "File 3 of 3")
        # Every refresh() of the job waits for its commit.
        assert len(jobs.frames(key)) == frames
        jobs.post(f"/jobs/{key}/step/", expect="stepped")
        jobs.until_text(key, "Finished")
    finally:
        runner.join(timeout=30)
    assert ran == [None]
    assert len(jobs.frames(key)) == frames + 1


def _post(url: str, ran: list[BaseException | None]) -> None:
    import urllib.request

    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=b"", method="POST"), timeout=60) as response:  # noqa: S310
            assert response.read() == b"ran"
        ran.append(None)
    except BaseException as error:  # noqa: BLE001
        ran.append(error)


@pytest.mark.spec(RECIPE)
def test_a_timer_whose_fragment_left_the_page_does_nothing(jobs: Jobs) -> None:
    key = jobs.start(total=3, expected=2)
    jobs.open(key)
    jobs.page.evaluate("(key) => lf.W(key).remove()", key)
    sent = len(requests(jobs.page, key))
    time.sleep(3.5)
    assert len(requests(jobs.page, key)) == sent

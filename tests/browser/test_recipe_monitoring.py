"""The recipe for watching verify mode, in a browser: the script sends the client's errors to
the app's view, and a check can be told from a refresh by its missing `HX-Request`
(docs/spec/recipes.md#watching-verify-mode-in-production).

The page loads the recipe's script as the recipe says, under the policy of the deployment docs.
The checks run on Playwright's clock, against a worker whose heartbeat outlasts it, as in
tests/browser/test_client_verify.py.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest

from tests.browser.probes import NO_JITTER
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import until_ended
from tests.browser.streams import HELPERS
from tests.browser.streams import LONG_HEARTBEAT_SECONDS
from tests.browser.streams import heartbeat
from tests.browser.streams import served
from tests.browser.test_client_verify import T_MS
from tests.browser.test_client_verify import TURN_MS
from tests.browser.test_client_verify import answered
from tests.browser.test_client_verify import pass_render
from tests.browser.test_client_verify import publish_heard
from tests.browser.test_client_verify import stale_check
from tests.browser.test_csp import serve_under_policy

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Request

RECIPE = "recipes.md#watching-verify-mode-in-production"
REPORT = "/live-fragment-report/"
MINE = "an error of the app's own"
THEIRS = "django-live-fragments: an error of the client's"
# Shows that the policy reached the page.
INLINE = "<script>window.lfInline = true;</script>"


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A worker whose heartbeat outlasts what Playwright's clock runs."""
    with served(
        tmp_path_factory.mktemp("monitored"), "monitored", heartbeat(HEARTBEAT_SECONDS=LONG_HEARTBEAT_SECONDS)
    ) as url:
        yield url


@pytest.fixture
def probes(page: Page, steady: str) -> Iterator[Probes]:
    """A logged-in browser."""
    page.add_init_script(HELPERS)
    page.clock.install()
    assert page.request.post(f"{steady}/users/ann/login/").status == HTTPStatus.OK
    yield Probes(page, steady)
    audit(page)


def open_monitored(probes: Probes, *keys: str) -> None:
    path = probes.path(f=keys, client="head", report="1", verify="1")
    serve_under_policy(probes, probes.live_url, path, INLINE)
    open_page(probes, init=NO_JITTER, f=keys, report="1", verify="1")


@pytest.mark.spec(RECIPE)
@pytest.mark.timeout(60)
def test_a_write_without_refresh_reaches_the_apps_view(probes: Probes) -> None:
    a, bystander = probes.new(), probes.new()
    probes.version(a, "v1")
    open_monitored(probes, a, bystander)
    page = probes.page

    stale_check(probes, a)
    page.clock.run_for(T_MS)
    pass_render(page)
    with page.expect_response(f"**{REPORT}", timeout=SCRIPT_MS) as sent:
        publish_heard(probes, bystander)

    assert sent.value.status == HTTPStatus.NO_CONTENT
    text = sent.value.request.post_data
    assert text is not None
    assert text.startswith("/probes/: django-live-fragments: verify mode: ")
    assert f"testapp.probe:{a}" in text
    # The policy refused the inline script and nothing of the recipe's.
    assert page.evaluate("() => window.lfViolations") == ["script-src-elem inline"]


@pytest.mark.spec(RECIPE)
def test_only_the_clients_errors_are_sent_and_all_reach_the_console(probes: Probes) -> None:
    open_monitored(probes, probes.new())
    page = probes.page
    said: list[str] = []
    reports: list[str | None] = []
    page.on("console", lambda message: said.append(message.text))
    page.on("request", lambda request: reports.append(request.post_data) if request.url.endswith(REPORT) else None)

    with page.expect_response(f"**{REPORT}", timeout=SCRIPT_MS):
        page.evaluate("(texts) => texts.forEach((text) => console.error(text))", [MINE, THEIRS])

    assert reports == [f"/probes/: {THEIRS}"]
    assert [text for text in said if text in {MINE, THEIRS}] == [MINE, THEIRS]


@pytest.mark.spec(RECIPE)
@pytest.mark.timeout(60)
def test_htmx_names_itself_in_a_refresh_and_not_in_a_check(probes: Probes) -> None:
    key = probes.new()
    probes.version(key, "v1")
    open_monitored(probes, key)
    page = probes.page
    seen: list[Request] = []
    page.on("request", lambda request: seen.append(request) if "/_live/f/" in request.url else None)

    page.clock.run_for(TURN_MS)
    answered(page, 1)
    probes.version(key, "v2")
    probes.publish(key)
    until_ended(page, key, 1)

    assert [request.header_value("HX-Request") for request in seen] == [None, "true"]

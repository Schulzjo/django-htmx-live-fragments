"""Behind nginx and Caddy with HTTP/2 and TLS, configured as the deployment docs show.

`compose.yaml` runs both from `tests/proxies/`, in front of a worker on this host that the
`proxied` fixture serves on `UPSTREAM_PORT`. `LF_TEST_PROXIES` names their URLs, as
`name=url` pairs (`nginx=https://localhost:16443,caddy=https://localhost:16444`); like a
bus test, a test here skips while one is missing, and fails in CI. Each test's browser
context accepts the proxies' test certificates.
"""

from __future__ import annotations

import os
import shlex
import ssl
import time
import urllib.request
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest
from uvicorn.main import main as uvicorn_cli

from tests.browser import serve
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import shown
from tests.browser.probes import until_ended
from tests.browser.streams import query
from tests.browser.streams import streams
from tests.bus_fixtures import _missing
from tests.sse import now_ms
from tests.test_deployment import blocks
from tests.workers import Worker

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Browser
    from playwright.sync_api import BrowserContext
    from playwright.sync_api import Page

VARIABLE = "LF_TEST_PROXIES"
# The port both configurations proxy to (tests/proxies/nginx.conf, tests/proxies/Caddyfile).
UPSTREAM_PORT = 16450
# The proxy answers once the worker behind it is up; a loaded runner takes seconds.
READY_SECONDS = 15
# The client's budget for the stream URL (docs/spec/settings.md#module-constants).
URL_BUDGET = 6000
# A page or a refresh that stalls, as from the 6th tab over HTTP/1.1, shows within this.
STALL_MS = 10_000
# A warning the worker logged reaches its stderr within milliseconds; a loaded runner, a second.
LOGGED_SECONDS = 5
TABS = 10
# nginx's `limit_conn` on the stream location (tests/proxies/nginx.conf, docs/deployment.md).
STREAMS_PER_IP = 50

PROXY_ROW = "acceptance.md#capacity-and-endurance"
DEPLOYMENT = "acceptance.md#compatibility"
LIMITS = "stream.md#limits-on-the-connect-path"
PER_IP = "security.md#a-limit-on-concurrent-streams"
SHUTDOWN = "stream.md#stream-lifecycle"


def _proxies() -> dict[str, str]:
    found = {}
    for item in filter(None, (item.strip() for item in os.environ.get(VARIABLE, "").split(","))):
        name, _, url = item.partition("=")
        found[name] = url.rstrip("/")
    return found


@pytest.fixture(scope="module")
def proxied(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Worker]:
    """The worker behind both proxies, on the port their configurations name."""
    if not _proxies():
        _missing(f"{VARIABLE} is unset: run `docker compose up -d` and set it as AGENTS.md shows")
    worker = Worker("proxied", database=tmp_path_factory.mktemp("proxied") / "db.sqlite3", port=UPSTREAM_PORT)
    try:
        worker.start()
    except RuntimeError as error:
        pytest.fail(str(error))
    try:
        yield worker
    finally:
        worker.stop()


def _unverified() -> ssl.SSLContext:
    """A TLS context that accepts the proxies' test certificates, as the browser context does."""
    unverified = ssl.create_default_context()
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    return unverified


def behind(name: str) -> str:
    """The base URL of the proxy `name`, once it answers for the worker behind it."""
    url = _proxies().get(name)
    if url is None:
        _missing(f"{VARIABLE} names no {name}: run `docker compose up -d` and set it as AGENTS.md shows")
    assert url is not None
    unverified = _unverified()
    deadline = time.monotonic() + READY_SECONDS
    while True:
        try:
            with urllib.request.urlopen(f"{url}/harness/process/", timeout=READY_SECONDS, context=unverified) as answer:  # noqa: S310
                if answer.status == HTTPStatus.OK:
                    return url
        except OSError as error:
            if time.monotonic() > deadline:
                pytest.fail(f"{name} at {url} didn't answer for the worker behind it: {error}")
        time.sleep(0.2)


@pytest.fixture
def context(browser: Browser) -> Iterator[BrowserContext]:
    """A browser context that accepts the proxies' test certificates."""
    context = browser.new_context(ignore_https_errors=True)
    context.set_default_timeout(STALL_MS)
    try:
        yield context
    finally:
        context.close()


def protocol(page: Page) -> str:
    """The protocol the page's own load used, as the browser reports it."""
    found: str = page.evaluate("performance.getEntriesByType('navigation')[0].nextHopProtocol")
    return found


@pytest.mark.spec(PROXY_ROW)
@pytest.mark.spec(DEPLOYMENT)
@pytest.mark.parametrize("proxy", ["nginx", "caddy"])
@pytest.mark.timeout(120)
def test_ten_tabs_in_one_browser_stay_live(proxy: str, proxied: Worker, context: BrowserContext) -> None:
    del proxied
    base = behind(proxy)
    tabs = [Probes(context.new_page(), base) for _ in range(TABS)]
    key = tabs[0].new()
    # Over HTTP/1.1, each tab's stream holds one of the browser's six connections to the
    # origin, and the 6th tab's page never loads (docs/spec/backends.md#what-a-backend-does).
    for probes in tabs:
        open_page(probes, f=[key])
    assert [protocol(probes.page) for probes in tabs] == ["h2"] * TABS
    assert [shown(probes.page, key) for probes in tabs] == ["0"] * TABS

    tabs[0].publish(key)

    # Every tab's refresh is answered: the refresh frame passed the proxy unbuffered, and
    # the request got a connection beside ten open streams.
    for probes in tabs:
        assert [request["status"] for request in until_ended(probes.page, key, 1, timeout=STALL_MS)] == [200]
        # The count of refreshes the server had seen when it rendered: concurrent ones may share it.
        probes.page.wait_for_function("(key) => lf.W(key)?.querySelector(':scope > .n')?.textContent !== '0'", arg=key)
        assert 1 <= int(shown(probes.page, key) or 0) <= TABS
        audit(probes.page)


@pytest.mark.spec(LIMITS)
@pytest.mark.required("URL budget")
@pytest.mark.timeout(60)
def test_the_url_budget_behind_nginx_with_its_default_buffers(proxied: Worker, context: BrowserContext) -> None:
    base = behind("nginx")
    page = context.new_page()
    errors: list[str] = []
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    probes = Probes(page, base)
    keys = [str(uuid.uuid4()) for _ in range(200)]
    probes.plan(keys[0])
    refs = [f"testapp.probe_item:{key}" for key in keys]

    # Without the budget, the URL of all 200 refs, which nginx refuses before Django sees it.
    # Over HTTP/2 its 8 KB limit is on the Huffman-coded path, which passes about 11 KB of
    # such a URL: `testapp.probe` refs would pass it, these don't.
    unbudgeted = "/_live/stream/?" + urlencode([("f", ref) for ref in refs])
    page.goto(f"{base}/harness/process/")
    status = page.evaluate(
        """async (url) => {
          const abort = new AbortController();
          try {
            const response = await fetch(url, {signal: abort.signal});
            abort.abort();
            return response.status;
          } catch (error) {
            return 0;
          }
        }""",
        unbudgeted,
    )
    assert status != HTTPStatus.OK

    # The worker serves every test of the module, and logged the same line for another engine.
    start = len(proxied.logged)
    open_page(probes, item=keys)

    (stream,) = streams(page)
    assert stream["opened"] is not None
    assert len(stream["url"].encode()) <= URL_BUDGET
    fields = query(stream["url"])
    kept = fields["f"]
    left = refs[len(kept) :]
    assert kept == refs[: len(kept)]
    assert left
    assert fields["dropped"] == [str(len(left))]
    (logged,) = [error for error in errors if "left out of the stream URL" in error]
    assert logged.startswith(f"django-live-fragments: {len(left)} refs left out of the stream URL")
    assert logged.endswith(" ".join(left))
    warning = (
        "WARNING: A stream connect had more refs than it subscribes: 0 over MAX_REFS (200), "
        f"and {len(left)} the client left out to fit the URL budget.\n"
    )
    deadline = time.monotonic() + LOGGED_SECONDS
    while warning not in proxied.logged[start:] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert warning in proxied.logged[start:]

    # A fragment in the URL stays live.
    probes.publish(keys[0])
    assert [request["status"] for request in until_ended(page, keys[0], 1)] == [200]
    page.wait_for_function("(key) => lf.W(key)?.querySelector(':scope > .n')?.textContent === '1'", arg=keys[0])


@pytest.mark.spec(PER_IP)
@pytest.mark.timeout(120)
def test_nginx_refuses_a_stream_past_the_per_ip_limit(proxied: Worker, context: BrowserContext) -> None:
    del proxied
    base = behind("nginx")
    page = context.new_page()
    probes = Probes(page, base)
    key = probes.new()
    page.goto(f"{base}/harness/process/")
    assert protocol(page) == "h2"
    stream = f"/_live/stream/?f=testapp.probe:{key}&since={now_ms()}"

    # Every request of the page shares its one HTTP/2 connection, where nginx counts each
    # request as a connection of its own.
    statuses = page.evaluate(
        """async ({stream, refresh, limit}) => {
          window.held = [];
          const open = async (url) => {
            const abort = new AbortController();
            window.held.push(abort);
            const response = await fetch(url, {signal: abort.signal});
            return response.status;
          };
          const streams = await Promise.all(Array.from({length: limit}, () => open(stream)));
          const refused = await open(stream);
          // The refresh view shares the package's prefix; refreshes aren't limited.
          const refreshed = await open(refresh);
          window.held.forEach((abort) => abort.abort());
          return {streams, refused, refreshed};
        }""",
        {"stream": stream, "refresh": f"/_live/f/testapp.probe/{key}/", "limit": STREAMS_PER_IP},
    )

    assert statuses == {
        "streams": [HTTPStatus.OK] * STREAMS_PER_IP,
        "refused": HTTPStatus.TOO_MANY_REQUESTS,
        "refreshed": HTTPStatus.OK,
    }


@pytest.mark.spec(SHUTDOWN)
def test_the_uvicorn_commands_are_accepted_and_close_streams_when_they_stop() -> None:
    """The production command, and the development one, whose reload is a stop too."""
    production, development = [
        uvicorn_cli.make_context("uvicorn", shlex.split(block, comments=True)[1:]).params
        for block in blocks("bash")
        if block.startswith("uvicorn ")
    ]

    assert production["app"].endswith(":application")
    assert not production["reload"]
    # The workers behind the proxies stop within the same grace (serve.py).
    assert production["timeout_graceful_shutdown"] == serve.GRACEFUL_SHUTDOWN_SECONDS
    assert development["app"] == production["app"]
    assert development["reload"]
    assert development["timeout_graceful_shutdown"] == 1

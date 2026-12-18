"""What the deployment docs' "A Content Security Policy" says about a page with the client.

The policy costs the package nothing: the stream and the refreshes stay on the page's
origin, and the client is one static file with no inline script and no `eval`. The page is
served with the docs' own header, and must stay live without the browser reporting a
violation. An injected element that shadows a `document` method the client uses breaks
live updates on the page, which is why the docs ask for a sanitiser.
"""

from __future__ import annotations

import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from tests.browser.probes import HELD_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import shown
from tests.test_deployment import policy

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

# Elements that shadow `document.querySelectorAll`: a `name` on any of five elements, an
# `id` on an object.
SHADOWING = {
    "form-name": '<form name="querySelectorAll"></form>',
    "img-name": '<img name="querySelectorAll" alt="">',
    "embed-name": '<embed name="querySelectorAll">',
    "iframe-name": '<iframe name="querySelectorAll"></iframe>',
    "object-name": '<object name="querySelectorAll"></object>',
    "object-id": '<object id="querySelectorAll"></object>',
}
# Another origin, where nothing listens: what matters is whether the browser sends.
ELSEWHERE = "http://127.0.0.1:9"
# The requests from a script to another origin: a fetch, an XHR and an EventSource.
REFUSED = 3
# The user's own htmx that evaluates a string: an `hx-on` handler, a `js:` value, a filter.
EVALUATING = (
    '<button id="on" hx-on:click="document.body.dataset.ran = 1">on</button>'
    """<button id="vals" hx-get="/probes/?b=vals" hx-vals='js:{"a": 1}' hx-swap="none">vals</button>"""
    '<button id="filter" hx-get="/probes/?b=filter" hx-trigger="click[false]" hx-swap="none">filter</button>'
)
# Long enough for a stream the client would open to show.
QUIET_MS = 1000

# Each violation the browser reports, before any of the page's scripts run.
VIOLATIONS = """
window.lfViolations = [];
document.addEventListener("securitypolicyviolation", (event) => {
  window.lfViolations.push(`${event.violatedDirective} ${event.blockedURI}`);
});
"""


@pytest.fixture
def probes(page: Page, live_url: str) -> Probes:
    return Probes(page, live_url)


def serve_under_policy(probes: Probes, live_url: str, path: str, body: str = "") -> None:
    """Serves `path` with the docs' policy, and `body` added at the end of the page's body."""
    header = policy()

    def with_policy(route: Route) -> None:
        response = route.fetch()
        route.fulfill(
            response=response,
            headers={**response.headers, "content-security-policy": header},
            body=response.text().replace("</body>", f"{body}</body>"),
        )

    probes.page.route(live_url + path, with_policy)
    probes.page.add_init_script(VIOLATIONS)


def test_a_page_under_the_documented_policy_stays_live(probes: Probes, live_url: str) -> None:
    key = probes.new()
    serve_under_policy(probes, live_url, probes.path(client="head", f=[key]))

    open_page(probes, f=[key])
    before = shown(probes.page, key)
    probes.publish(key)
    probes.page.wait_for_function(
        "([key, before]) => lf.W(key)?.querySelector(':scope > .n')?.textContent !== before",
        arg=[key, before],
        timeout=HELD_MS,
    )

    assert probes.page.evaluate("() => window.lfViolations") == []
    # The policy reached the page: a request to another origin is refused.
    probes.page.evaluate("(url) => fetch(url).catch(() => null)", f"{ELSEWHERE}/")
    probes.page.wait_for_function("() => window.lfViolations.length > 0", timeout=HELD_MS)
    (violation,) = probes.page.evaluate("() => window.lfViolations")
    assert violation.startswith(f"connect-src {ELSEWHERE}")
    audit(probes.page)


@pytest.fixture
def elsewhere() -> Iterator[str]:
    """Another origin, on a port no browser refuses by itself (as all but Chromium refuse 9)."""

    class Answering(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Answering)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_the_documented_policy_refuses_a_script_s_requests_but_not_an_image_or_a_form(
    probes: Probes, live_url: str, elsewhere: str
) -> None:
    origin = elsewhere
    key = probes.new()
    serve_under_policy(probes, live_url, probes.path(client="head", f=[key]), '<iframe name="sink"></iframe>')
    # What the browser sends; Chromium then refuses a loopback response to a page, which
    # is its own Local Network Access check, not the policy.
    sent: list[str] = []
    probes.page.on("request", lambda request: sent.append(request.url.rstrip("?")))
    open_page(probes, f=[key])

    probes.page.evaluate(
        """(origin) => {
          new Image().src = `${origin}/img`;
          const form = Object.assign(document.createElement("form"), { action: `${origin}/form`, target: "sink" });
          document.body.append(form);
          form.submit();
        }""",
        origin,
    )
    probes.page.wait_for_timeout(QUIET_MS)
    assert sorted(url for url in sent if url.startswith(origin)) == [f"{origin}/form", f"{origin}/img"]
    assert probes.page.evaluate("() => window.lfViolations") == []

    probes.page.evaluate(
        """(origin) => {
          fetch(`${origin}/fetch`).catch(() => null);
          const xhr = new XMLHttpRequest();
          xhr.open("GET", `${origin}/xhr`);
          xhr.send();
          // WebKit throws as well as reporting the violation.
          try { new EventSource(`${origin}/stream`); } catch {}
        }""",
        origin,
    )
    probes.page.wait_for_function("(count) => window.lfViolations.length >= count", arg=REFUSED, timeout=HELD_MS)
    probes.page.wait_for_timeout(QUIET_MS)
    violations = probes.page.evaluate("() => window.lfViolations")

    # Chromium reports a refused XHR as a request too: the violations are what count.
    assert len(violations) == REFUSED
    assert [violation for violation in violations if not violation.startswith(f"connect-src {origin}")] == []


def test_under_the_documented_policy_htmx_evaluates_no_string(probes: Probes, live_url: str) -> None:
    key = probes.new()
    serve_under_policy(probes, live_url, probes.path(client="head", f=[key]), EVALUATING)
    requested: list[str] = []
    probes.page.on("request", lambda request: requested.append(request.url))
    open_page(probes, f=[key])

    # Real clicks: a click from `page.evaluate` would run the handler past the policy.
    for button in ("#on", "#vals", "#filter"):
        probes.page.click(button)
    probes.page.wait_for_timeout(QUIET_MS)

    assert probes.page.evaluate("() => document.body.dataset.ran ?? null") is None
    assert [url for url in requested if "b=vals" in url] == []
    # The filter is never evaluated, so it filters nothing: the click sends its request.
    assert len([url for url in requested if "b=filter" in url]) == 1
    assert [violation for violation in probes.page.evaluate("() => window.lfViolations") if "eval" in violation] != []


@pytest.mark.parametrize("payload", SHADOWING.values(), ids=SHADOWING.keys())
def test_an_element_shadowing_a_document_method_breaks_live_updates(
    probes: Probes, live_url: str, payload: str
) -> None:
    uncaught: list[str] = []
    probes.page.on("pageerror", lambda error: uncaught.append(str(error)))
    key = probes.new()
    path = probes.path(client="head", f=[key])

    def with_payload(route: Route) -> None:
        # Where stored user content would put it: in the body, before the client runs.
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace("</body>", f"{payload}</body>"))

    probes.page.route(live_url + path, with_payload)
    probes.page.goto(live_url + path)
    probes.page.wait_for_load_state("load")
    probes.page.wait_for_timeout(QUIET_MS)

    assert probes.page.evaluate("() => typeof document.querySelectorAll") != "function"
    assert probes.page.evaluate("() => lf.streams") == []
    assert [error for error in uncaught if "querySelectorAll" in error] != []

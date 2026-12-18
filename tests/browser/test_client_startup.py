"""The client's start-up: the script under uvicorn, its refs, its one stream, and the fan-out.

The page loads the client with `{% live_fragments_js %}` (the probe page's `client`). Until
the client refreshes by its own rules, the fan-out triggers `lf:refresh` on the ref's
wrappers, and these tests see each refresh as the refresh-view request htmx sends.
"""

from __future__ import annotations

import json
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urlsplit

import pytest

from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes

if TYPE_CHECKING:
    from playwright.sync_api import Page
    from playwright.sync_api import Response
    from playwright.sync_api import Route

SUBSCRIBING = "client.md#subscribing"
REFRESHING = "client.md#refreshing"
LIMITS = "stream.md#limits-on-the-connect-path"
# The client's own console lines start with this.
PREFIX = "django-live-fragments:"
URL_BUDGET = 6000
STREAM_PATH = "/_live/stream/"
# Long enough for a stream the client wrongly opens late, or a second one, to show.
QUIET_MS = 1000


@pytest.fixture
def probes(page: Page, live_url: str) -> Probes:
    return Probes(page, live_url)


@pytest.fixture
def errors(page: Page) -> list[str]:
    """Every console error and uncaught exception of the page, in order."""
    seen: list[str] = []
    page.on("console", lambda message: seen.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda error: seen.append(f"uncaught: {error}"))
    return seen


def ref(key: str) -> str:
    return f"testapp.probe:{key}"


def ours(errors: list[str]) -> list[str]:
    return [error for error in errors if error.startswith(PREFIX)]


def opened(page: Page, count: int = 1) -> list[dict[str, Any]]:
    """The page's streams, once `count` of them have opened."""
    page.wait_for_function(
        "(count) => lf.streams.filter((stream) => stream.opened !== null).length >= count", arg=count, timeout=SCRIPT_MS
    )
    streams: list[dict[str, Any]] = page.evaluate("lf.streams")
    return streams


def query(url: str) -> list[tuple[str, str]]:
    parts = urlsplit(url)
    assert parts.path == STREAM_PATH
    return parse_qsl(parts.query, keep_blank_values=True)


def refs_of(url: str) -> list[str]:
    return [value for name, value in query(url) if name == "f"]


def on_dom_content_loaded(page: Page, script: str) -> None:
    """Runs `script` on `DOMContentLoaded`, before the client starts: its listener is added first."""
    page.add_init_script(f"document.addEventListener('DOMContentLoaded', () => {{ {script} }});")


# Start-up.


@pytest.mark.spec("index.md#what-the-user-writes")
@pytest.mark.required("script runs under uvicorn")
def test_the_client_script_runs_under_uvicorn(probes: Probes, errors: list[str]) -> None:
    responses: dict[str, Response] = {}
    probes.page.on("response", lambda response: responses.update({urlsplit(response.url).path: response}))
    key = probes.new()

    probes.open(probes.path(f=[key], client="head"))

    assert refs_of(opened(probes.page)[0]["url"]) == [ref(key)]
    script = responses["/static/live_fragments/client.js"]
    assert script.status == HTTPStatus.OK
    assert script.headers["server"] == "uvicorn"
    assert errors == []


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec("stream.md#the-stream")
@pytest.mark.required("one EventSource")
def test_one_event_source_per_page(probes: Probes, errors: list[str]) -> None:
    nested = [probes.new(), probes.new()]
    keys = [probes.new(), probes.new(children=nested), probes.new(), probes.new()]

    probes.open(probes.path(f=keys, client="head"))
    opened(probes.page)
    probes.page.wait_for_timeout(QUIET_MS)

    streams = probes.page.evaluate("lf.streams")
    assert len(streams) == 1
    assert streams[0]["closed"] is None
    assert refs_of(streams[0]["url"]) == [ref(key) for key in [*keys[:2], *nested, *keys[2:]]]
    assert errors == []


@pytest.mark.spec(SUBSCRIBING)
def test_the_refs_are_deduplicated_in_dom_order_without_gone_elements(probes: Probes, errors: list[str]) -> None:
    first, gone, nested, last = (probes.new() for _ in range(4))
    second = probes.new(children=[nested])
    on_dom_content_loaded(probes.page, f"lf.W('{gone}').setAttribute('data-lf-gone', '');")

    probes.open(probes.path(f=[first, second, gone, first, last], client="head"))

    assert refs_of(opened(probes.page)[0]["url"]) == [ref(first), ref(second), ref(nested), ref(last)]
    assert errors == []


@pytest.mark.spec("client.md#reconnecting")
def test_the_first_since_is_the_smallest_data_lf_at_on_the_page(probes: Probes) -> None:
    keys = [probes.new() for _ in range(3)]
    # Every wrapper of one page has the request's start time: the page's own script spreads them.
    on_dom_content_loaded(
        probes.page,
        f"""const at = Number(lf.W('{keys[0]}').dataset.lfAt);
        lf.W('{keys[1]}').dataset.lfAt = String(at - 1000);
        lf.W('{keys[2]}').dataset.lfAt = String(at + 1000);
        window.lfAt = at;""",
    )

    probes.open(probes.path(f=keys, client="head"))

    since = dict(query(opened(probes.page)[0]["url"]))["since"]
    assert int(since) == probes.page.evaluate("window.lfAt") - 1000


@pytest.mark.spec(SUBSCRIBING)
def test_a_page_without_fragments_opens_no_stream(probes: Probes, errors: list[str]) -> None:
    # An absence: the stream a mutant opens shows within QUIET_MS.
    with probes.page.expect_response("**/static/live_fragments/client.js") as script:
        probes.open(probes.path(client="head"))
    probes.page.wait_for_load_state("load")
    probes.page.wait_for_timeout(QUIET_MS)

    assert script.value.status == HTTPStatus.OK
    assert probes.page.evaluate("lf.streams") == []
    assert errors == []


@pytest.mark.spec(SUBSCRIBING)
def test_without_htmx_the_client_logs_and_does_nothing(probes: Probes, live_url: str, errors: list[str]) -> None:
    probes.page.route("**/static/testapp/htmx-*.js", lambda route: route.abort())
    key = probes.new()

    probes.page.goto(live_url + probes.path(f=[key], client="head"))
    probes.page.wait_for_load_state("load")
    probes.page.wait_for_timeout(QUIET_MS)

    assert probes.page.evaluate("window.htmx") is None
    assert len(ours(errors)) == 1
    assert "htmx" in ours(errors)[0].removeprefix(PREFIX)
    assert [error for error in errors if error.startswith("uncaught")] == []
    assert probes.page.evaluate("lf.streams") == []


CLOBBERING = [
    # The element points the client at another origin's stream.
    '<img name="currentScript" data-lf-stream-url="http://127.0.0.1:9/s" data-lf-heartbeat="25">',
    # The element names no stream: a client that reads it asks for `undefined`.
    '<img name="currentScript">',
    # Two elements of one name: `document.currentScript` is then a collection.
    '<form name="currentScript"></form><form name="currentScript"></form>',
]


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec("security.md#attacks-and-expected-results")
@pytest.mark.parametrize("payload", CLOBBERING, ids=["redirect", "no-url", "collection"])
def test_an_element_named_currentscript_makes_the_client_log_and_do_nothing(
    probes: Probes, live_url: str, errors: list[str], payload: str
) -> None:
    key = probes.new()
    path = probes.path(f=[key], client="head")

    def with_payload(route: Route) -> None:
        # Where stored user content would put it: in the body, before the client runs.
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace("</body>", f"{payload}</body>"))

    probes.page.route(live_url + path, with_payload)
    requested: list[str] = []
    probes.page.on("request", lambda request: requested.append(request.url))

    probes.open(path)
    probes.page.wait_for_load_state("load")
    probes.page.wait_for_timeout(QUIET_MS)
    # The app's own `lf:refresh` reaches htmx once: a client that listens re-dispatches it.
    dispatched = probes.page.evaluate(
        """() => {
          let seen = 0;
          window.addEventListener("lf:refresh", () => { seen += 1; }, true);
          htmx.trigger(document.querySelector("[data-lf-fragment]"), "lf:refresh");
          return seen;
        }"""
    )

    assert dispatched == 1
    assert probes.page.evaluate("document.getElementsByName('currentScript').length") >= 1
    assert len(ours(errors)) == 1
    assert "currentScript" in ours(errors)[0].removeprefix(PREFIX)
    assert [error for error in errors if error.startswith("uncaught")] == []
    assert probes.page.evaluate("lf.streams") == []
    assert [url for url in requested if "127.0.0.1:9" in url or "undefined" in url] == []


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec("fragments.md#the-template-tags")
def test_the_client_waits_for_htmx_whatever_the_tag_order(probes: Probes, errors: list[str]) -> None:
    key = probes.new()
    # The client's script tag comes before htmx's: both are deferred, so the client runs first.
    probes.open(probes.path(f=[key], client="first"))

    assert probes.page.evaluate(
        "[...document.scripts].map((s) => s.src).findIndex((src) => src.includes('live_fragments/client.js'))"
        " < [...document.scripts].map((s) => s.src).findIndex((src) => src.includes('/htmx-'))"
    )
    assert refs_of(opened(probes.page)[0]["url"]) == [ref(key)]
    assert errors == []


@pytest.mark.spec(SUBSCRIBING)
def test_a_client_loaded_after_the_page_starts_at_once(probes: Probes, errors: list[str]) -> None:
    key = probes.new()
    probes.open(probes.path(f=[key]))
    probes.page.wait_for_load_state("load")

    state = probes.page.evaluate(
        """(stream) => {
          const script = document.createElement('script');
          script.src = '/static/live_fragments/client.js';
          script.dataset.lfStreamUrl = stream;
          script.dataset.lfHeartbeat = '25';
          document.head.append(script);
          return document.readyState;
        }""",
        STREAM_PATH,
    )

    assert state == "complete"
    assert refs_of(opened(probes.page)[0]["url"]) == [ref(key)]
    assert errors == []


# A subresource that holds `load` back until the test lets it go, appended on DOMContentLoaded.
HOLD_LOAD = "{ const image = document.createElement('img'); image.src = '/held.png'; document.body.append(image); }"


def hold_load(probes: Probes) -> list[Route]:
    held: list[Route] = []
    # Playwright can't take a bound builtin such as `held.append` as a handler.
    probes.page.route("**/held.png", lambda route: held.append(route))  # noqa: PLW0108
    on_dom_content_loaded(probes.page, HOLD_LOAD)
    return held


@pytest.mark.spec(SUBSCRIBING)
def test_the_client_starts_on_dom_content_loaded_before_load(probes: Probes) -> None:
    held = hold_load(probes)
    key = probes.new()

    probes.page.goto(probes.live_url + probes.path(f=[key], client="head"), wait_until="domcontentloaded")
    probes.page.wait_for_function("() => lf.streams.length === 1", timeout=SCRIPT_MS)

    assert probes.page.evaluate("document.readyState") == "interactive"
    assert refs_of(probes.page.evaluate("lf.streams[0].url")) == [ref(key)]
    held[0].fulfill(status=HTTPStatus.NOT_FOUND)


@pytest.mark.spec(SUBSCRIBING)
def test_a_client_loaded_between_dom_content_loaded_and_load_starts_on_load(probes: Probes, errors: list[str]) -> None:
    held = hold_load(probes)
    key = probes.new()
    probes.page.goto(probes.live_url + probes.path(f=[key]), wait_until="domcontentloaded")
    probes.page.wait_for_function("() => window.htmx !== undefined", timeout=SCRIPT_MS)

    state = probes.page.evaluate(
        """(stream) => new Promise((done) => {
          const script = document.createElement('script');
          script.src = '/static/live_fragments/client.js';
          script.dataset.lfStreamUrl = stream;
          script.dataset.lfHeartbeat = '25';
          script.onload = () => done(document.readyState);
          document.head.append(script);
        })""",
        STREAM_PATH,
    )
    assert state == "interactive"
    held[0].fulfill(status=HTTPStatus.NOT_FOUND)
    probes.page.wait_for_load_state("load")

    assert refs_of(opened(probes.page)[0]["url"]) == [ref(key)]
    assert [error for error in errors if not error.startswith("Failed to load resource")] == []


# The URL budget and the ref cap.


@pytest.mark.spec(LIMITS)
@pytest.mark.timeout(60)
def test_the_url_stays_within_the_budget(probes: Probes, errors: list[str]) -> None:
    # UUID keys reach the budget before the ref cap (stream.md: at about 100 refs).
    keys = [str(uuid.uuid4()) for _ in range(200)]

    probes.open(probes.path(f=keys, client="head"))

    url = opened(probes.page)[0]["url"]
    fields = query(url)
    kept = refs_of(url)
    left_out = keys[len(kept) :]
    assert len(url) <= URL_BUDGET
    assert 0 < len(kept) < len(keys)
    assert kept == [ref(key) for key in keys[: len(kept)]]
    assert [name for name, _ in fields] == ["f"] * len(kept) + ["since", "dropped"]
    assert dict(fields)["dropped"] == str(len(left_out))
    # It stopped before the budget, not earlier: one more ref would pass it.
    one_more = [("f", ref(key)) for key in keys[: len(kept) + 1]]
    one_more += [("since", dict(fields)["since"]), ("dropped", str(len(left_out) - 1))]
    assert len(f"{STREAM_PATH}?{urlencode(one_more)}") > URL_BUDGET
    logged = " ".join(ours(errors))
    assert all(ref(key) in logged for key in left_out)
    assert not any(ref(key) in logged for key in keys[: len(kept)])


def stream_url(keys: list[str], dropped: int = 0, *, since: str = "1" * 13) -> str:
    """The URL the client builds for `keys`, with a `since` as long as a `data-lf-at` (13 digits)."""
    fields = [("f", ref(key)) for key in keys] + [("since", since)] + ([("dropped", str(dropped))] if dropped else [])
    return f"{STREAM_PATH}?{urlencode(fields)}"


@pytest.mark.spec(LIMITS)
def test_a_url_of_exactly_the_budget_is_within_it(probes: Probes) -> None:
    keys = [str(uuid.uuid4()) for _ in range(107)]
    pad = URL_BUDGET - len(stream_url([*keys, ""]))
    assert 1 <= pad <= 64  # noqa: PLR2004 (a key's length, wire-format.md#refs-and-keys)
    keys.append((uuid.uuid4().hex * 2)[:pad])

    probes.open(probes.path(f=keys, client="head"))

    url = opened(probes.page)[0]["url"]
    assert len(dict(query(url))["since"]) == 13  # noqa: PLR2004
    assert len(url) == URL_BUDGET
    assert refs_of(url) == [ref(key) for key in keys]


@pytest.mark.spec(LIMITS)
def test_the_budget_counts_since_and_dropped_and_stops_at_the_first_ref_over(probes: Probes) -> None:
    keys = [str(uuid.uuid4()) for _ in range(107)]
    over = (uuid.uuid4().hex * 2)[:61]
    after = ["a", "b"]
    # `over` fits with the refs and either `since` or `dropped`, not with both; the refs
    # after it would fit in its place.
    refs_only = f"{STREAM_PATH}?{urlencode([('f', ref(key)) for key in [*keys, over]])}"
    assert len(refs_only) + len(f"&dropped={len(after)}") <= URL_BUDGET
    assert len(stream_url([*keys, over])) <= URL_BUDGET
    assert len(stream_url([*keys, over], dropped=len(after))) > URL_BUDGET
    assert len(stream_url([*keys, *after], dropped=1)) <= URL_BUDGET

    probes.open(probes.path(f=[*keys, over, *after], client="head"))

    url = opened(probes.page)[0]["url"]
    assert len(url) <= URL_BUDGET
    assert refs_of(url) == [ref(key) for key in keys]
    assert dict(query(url))["dropped"] == "3"


@pytest.mark.spec(LIMITS)
def test_a_warning_of_refs_over_the_cap_is_logged(probes: Probes, errors: list[str]) -> None:
    # 201 short refs fit the budget, and the stream subscribes the first MAX_REFS (200).
    token = uuid.uuid4().hex[:6]
    keys = [f"{token}{n}" for n in range(201)]

    probes.open(probes.path(f=keys, client="head"))
    probes.page.wait_for_function(
        "() => lf.streams.length && lf.streams[0].frames.some((f) => f.type === 'warning')", timeout=SCRIPT_MS
    )

    assert refs_of(probes.page.evaluate("lf.streams[0].url")) == [ref(key) for key in keys]
    assert json.loads(probes.page.evaluate("lf.streams[0].frames.find((f) => f.type === 'warning').data")) == {
        "dropped_refs": 1
    }
    assert len(ours(errors)) == 1
    assert "dropped 1 " in ours(errors)[0]


# Fan-out.

# Each draw alternates between the two ends of a random range, so refs drawn one by one get both.
ALTERNATING = "{ let n = 0; Math.random = () => (n++ % 2 ? 0.999 : 0); }"


def publish(probes: Probes, topic: str) -> None:
    response = probes.page.request.post(f"{probes.live_url}/probes/{topic}/publish/")
    assert (response.status, response.text()) == (HTTPStatus.OK, "published")


def delays(page: Page, frame: str) -> list[float]:
    """The delays the stream's listeners asked `setTimeout` for while handling `frame`, in order."""
    found: list[float] = page.evaluate("(type) => lf.timers.filter((t) => t.type === type).map((t) => t.delay)", frame)
    return found


@pytest.mark.spec(REFRESHING)
def test_refresh_fans_out_each_ref_after_its_own_0_to_250_ms(probes: Probes) -> None:
    probes.page.add_init_script(ALTERNATING)
    topic = uuid.uuid4().hex
    shared = [probes.new(topic=topic), probes.new(topic=topic)]
    probes.open(probes.path(f=[*shared, probes.new()], client="head"))
    opened(probes.page)

    publish(probes, topic)
    probes.page.wait_for_function("(keys) => keys.every((key) => lf.refreshesOf(key).length)", arg=shared)
    probes.page.wait_for_timeout(QUIET_MS)

    frames = probes.page.evaluate("lf.streams[0].frames.filter((f) => f.type === 'refresh')")
    assert [sorted(json.loads(frame["data"])) for frame in frames] == [sorted(ref(key) for key in shared)]
    assert sorted(delays(probes.page, "refresh")) == pytest.approx([0, 0.999 * 250])
    assert sorted(probes.page.evaluate("lf.refreshes()")) == sorted(shared)


@pytest.mark.spec(REFRESHING)
@pytest.mark.timeout(60)
def test_refresh_all_fans_out_to_every_ref_after_its_own_0_to_5_s(probes: Probes) -> None:
    probes.page.add_init_script(ALTERNATING)
    # A connect without `since` can't be caught up: the stream sends `refresh-all` first.
    probes.page.add_init_script("window.lfStreamUrl = (url) => { url.searchParams.delete('since'); return url; };")
    # More refs than the URL carries: refresh-all reaches those the stream doesn't subscribe.
    keys = [str(uuid.uuid4()) for _ in range(120)]

    probes.open(probes.path(f=keys, client="head"))
    url = opened(probes.page)[0]["url"]
    probes.page.wait_for_function(
        "(count) => new Set(lf.refreshes()).size === count", arg=len(keys), timeout=5000 + SCRIPT_MS
    )
    probes.page.wait_for_timeout(QUIET_MS)

    assert len(refs_of(url)) < len(keys)
    frames = probes.page.evaluate("lf.streams[0].frames.filter((f) => f.type.startsWith('refresh'))")
    assert [frame["type"] for frame in frames] == ["refresh-all"]
    assert sorted(delays(probes.page, "refresh-all")) == pytest.approx([0] * 60 + [0.999 * 5000] * 60)
    assert sorted(probes.page.evaluate("lf.refreshes()")) == sorted(keys)


@pytest.mark.spec(REFRESHING)
def test_refresh_reaches_every_unmarked_wrapper_of_the_ref(probes: Probes) -> None:
    probes.page.add_init_script("Math.random = () => 0;")
    key = probes.new()
    on_dom_content_loaded(
        probes.page, f"document.querySelectorAll('[data-lf-key=\"{key}\"]')[2].setAttribute('data-lf-gone', '');"
    )
    probes.open(probes.path(f=[key, key, key], client="head"))
    opened(probes.page)

    publish(probes, key)
    probes.page.wait_for_function("(key) => lf.refreshesOf(key).length", arg=key, timeout=SCRIPT_MS)
    probes.page.wait_for_timeout(QUIET_MS)

    # The two unmarked wrappers, and not the one marked `data-lf-gone`.
    assert len(probes.page.evaluate("(key) => lf.refreshesOf(key)", key)) == 2  # noqa: PLR2004
    assert probes.page.evaluate("(key) => lf.W(key) !== null", key)

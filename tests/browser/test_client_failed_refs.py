"""Failed refs: a ref whose server code raised at connect is reported in `failed_refs`, and
the client logs it and retries it with a handover after a random, growing delay, the old
stream open meanwhile (docs/spec/client.md#unsubscribed-refs, "failed refs"); a stream that
opens while no element on the page is new cancels the pending retry, and its own warning
arms it again (docs/spec/client.md#subscribing, "one handover at a time").

A probe planned with `raises` has its `allowed()` raise in the stream connects the plan
names (`tests/project/testapp/probes.py`), and nowhere else: the page's render and the
refresh view see it allowed. The handovers that must resume from the last `id`, though the
old stream can't vouch for it, are here too (docs/spec/client.md#reconnecting, "since").
Every page is audited when the test ends: one stream open, never two refreshes of one ref
in flight.
"""

from __future__ import annotations

import json
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.probes import until_ended
from tests.browser.streams import HEARTBEAT_SECONDS
from tests.browser.streams import HELPERS
from tests.browser.streams import LONG_HEARTBEAT_SECONDS
from tests.browser.streams import STREAM_PATH
from tests.browser.streams import Streams
from tests.browser.streams import heartbeat
from tests.browser.streams import insert
from tests.browser.streams import next_heartbeat
from tests.browser.streams import opened
from tests.browser.streams import ref
from tests.browser.streams import refs_of
from tests.browser.streams import render_probe
from tests.browser.streams import served
from tests.browser.streams import since_of
from tests.browser.streams import streams
from tests.sse import now_ms
from tests.workers import reopen
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

    from tests.workers import Worker

UNSUBSCRIBED = "client.md#unsubscribed-refs"
SUBSCRIBING = "client.md#subscribing"
RECONNECTING = "client.md#reconnecting"
STREAM_VIEW = "stream.md#the-stream-view"
TIME = "wire-format.md#time"
# A failed-ref handover's delay: a random 1 to 10 s, doubled per consecutive stream that
# reported failed refs, up to 5 minutes.
FIRST_RETRY_MS = (1000, 10_000)
RETRY_CAP_MS = 300_000
# `Math.random` at each end of its range.
RANDOM = {"low": 0.0, "high": 0.999}
# The failed-ref handover's delay at about 10 s, and every other random delay at its lower bound.
FIRST_HIGH = "(() => { let n = 0; Math.random = () => (n++ === 0 ? 0.999 : 0); })();"
# The freshness invariant's bound (acceptance.md#the-freshness-invariant).
T_MS = 15_000
# How far before `since` catch-up looks (settings.md#module-constants).
CATCH_UP_MARGIN_MS = 5000
# Under Playwright's clock, only the steps the test takes in between.
CLOCK_SLACK_MS = 300
# Ten minutes from now: a render no id the stream sends during a test reaches.
TEN_MINUTES_MS = 600_000


@pytest.fixture(scope="module")
def beating(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with served(tmp_path_factory.mktemp("beating"), "beating", heartbeat()) as url:
        yield url


@pytest.fixture(scope="module")
def steady(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A worker whose heartbeat outlasts what a test holds, or runs on Playwright's clock."""
    with served(
        tmp_path_factory.mktemp("steady"), "steady", heartbeat(HEARTBEAT_SECONDS=LONG_HEARTBEAT_SECONDS)
    ) as url:
        yield url


@pytest.fixture
def worker_options() -> list[str]:
    # For `workers`: a heartbeat every second, its id at most half a second old.
    return serve_options(settings={"HEARTBEAT_SECONDS": HEARTBEAT_SECONDS}, liveness_interval=0.5)


@pytest.fixture
def audited(page: Page) -> Iterator[Page]:
    page.add_init_script(HELPERS)
    yield page
    audit(page)


@pytest.fixture
def probes(audited: Page, beating: str) -> Probes:
    return Probes(audited, beating)


@pytest.fixture
def steady_probes(audited: Page, steady: str) -> Probes:
    return Probes(audited, steady)


def random_at(end: str) -> str:
    return f"Math.random = () => {RANDOM[end]};"


def retry_ms(end: str, streams: int) -> list[float]:
    """Each failed-ref handover's delay after `streams` consecutive reports, `Math.random` at `end`."""
    low, high = FIRST_RETRY_MS
    first = low + RANDOM[end] * (high - low)
    return [min(first * 2**n, RETRY_CAP_MS) for n in range(streams)]


def warned(page: Page, index: int, timeout: float = SCRIPT_MS) -> dict[str, Any]:
    """The first `event: warning` of stream `index`, once it has come, with its data parsed.
    EventSource's own reconnect can bring a stream a second one."""
    page.wait_for_function(
        "(index) => lf.streams[index]?.frames.some((f) => f.type === 'warning')", arg=index, timeout=timeout
    )
    frame = next(frame for frame in streams(page)[index]["frames"] if frame["type"] == "warning")
    return {**frame, "data": json.loads(frame["data"])}


def created(page: Page, count: int, timeout: float = SCRIPT_MS) -> list[dict[str, Any]]:
    page.wait_for_function("(count) => lf.streams.length >= count", arg=count, timeout=timeout)
    return streams(page)


def asked(page: Page) -> list[float]:
    """Each delay the page's streams asked for while handling a warning."""
    found: list[float] = page.evaluate("lf.timers.filter((t) => t.type === 'warning').map((t) => t.delay)")
    return found


def shows(page: Page, key: str, value: str, timeout: float = SCRIPT_MS) -> None:
    page.wait_for_function(
        "([key, value]) => lf.W(key)?.querySelector(':scope > .n')?.textContent === value",
        arg=[key, value],
        timeout=timeout,
    )


def frame_types(found: list[dict[str, Any]]) -> set[str]:
    return {frame["type"] for stream in found for frame in stream["frames"]}


def ids_after_first(stream: dict[str, Any]) -> set[int]:
    """The ids of a stream's frames after its first. A warning has none of its own: EventSource
    repeats the last one on it."""
    return {int(frame["id"]) for frame in stream["frames"][1:] if frame["type"] != "warning"}


class Answers:
    """Answers the page's stream requests in order: a status refuses one as a proxy would, a
    function gives an event stream's whole body from the request's URL, and `None`, or a
    request past the list, reaches the worker."""

    def __init__(self, page: Page, *answers: int | Callable[[str], str] | None) -> None:
        self.answers = list(answers)
        self.urls: list[str] = []
        page.route(lambda url: urlsplit(url).path == STREAM_PATH, self._route)

    def _route(self, route: Route) -> None:
        count = len(self.urls)
        self.urls.append(route.request.url)
        answer = self.answers[count] if count < len(self.answers) else None
        if answer is None:
            route.continue_()
        elif isinstance(answer, int):
            route.fulfill(status=answer, body=HTTPStatus(answer).phrase)
        else:
            route.fulfill(status=HTTPStatus.OK, content_type="text/event-stream", body=answer(route.request.url))


def first_frame_only(retry_ms: int, warning: dict[str, list[str]] | None = None) -> Callable[[str], str]:
    """A stream that sends its first frame, whose id is the connect's `since`, then `warning`
    if given, and ends; EventSource retries it after `retry_ms`."""

    def body(url: str) -> str:
        parts = urlsplit(url)
        since = since_of({"url": f"{parts.path}?{parts.query}"})
        frames = f"retry: {retry_ms}\nid: {since}\nevent: heartbeat\ndata: \n\n"
        if warning is not None:
            frames += f"event: warning\ndata: {json.dumps(warning)}\n\n"
        return frames

    return body


# The required tests.


@pytest.mark.spec(STREAM_VIEW)
@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.required("raising ref")
@pytest.mark.timeout(60)
def test_raising_ref(probes: Probes) -> None:
    errors: list[str] = []
    probes.page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    a, r = probes.new(), probes.new(raises=[1, 0])
    open_page(probes, f=[a, r], init=random_at("high"))
    warning = warned(probes.page, 0)
    # The catch-up frame named it, so the client fetched it at once.
    shows(probes.page, r, "1")

    # The other ref stays live while the raising one waits for its retry.
    probes.publish(a)
    shows(probes.page, a, "1")
    assert len(streams(probes.page)) == 1
    found = opened(probes.page, 2, timeout=T_MS)
    probes.page.wait_for_function("() => lf.streams[0].closed !== null", timeout=SCRIPT_MS)
    probes.publish(r)
    shows(probes.page, r, "2")
    found = streams(probes.page)

    assert warning["data"] == {"failed_refs": [ref(r)]}
    assert [error for error in errors if ref(r) in error] != []
    assert refs_of(found[1]) == [ref(a), ref(r)]
    assert "warning" not in {frame["type"] for frame in found[1]["frames"]}
    assert found[1]["opened"] - found[0]["opened"] < T_MS
    # The old stream stayed open until the new one was live.
    assert found[0]["closed"] >= found[1]["opened"]


@pytest.mark.spec(TIME)
@pytest.mark.required("held id")
@pytest.mark.timeout(60)
def test_held_id(probes: Probes) -> None:
    a, r = probes.new(), probes.new(raises=[1, 0])
    open_page(probes, f=[a, r], init=random_at("high"))
    warned(probes.page, 0)
    shows(probes.page, r, "1")

    probes.publish(a)
    shows(probes.page, a, "1")
    # After its fetch, and after a live frame for another ref: a stream whose id moved on
    # would claim this publish by the retry, more than CATCH_UP_MARGIN later.
    published = probes.page.evaluate("performance.now()")
    probes.publish(r)
    found = opened(probes.page, 2, timeout=T_MS)
    shows(probes.page, r, "2")
    found = streams(probes.page)

    (held,) = ids_after_first(found[0])
    assert found[1]["created"] - published > CATCH_UP_MARGIN_MS
    assert since_of(found[1]) == held
    assert held < now_ms()


@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.required("always-raising ref")
@pytest.mark.parametrize(("end", "reports"), [("low", 11), ("high", 7)])
@pytest.mark.timeout(90)
def test_always_raising_ref(steady_probes: Probes, end: str, reports: int) -> None:
    probes = steady_probes
    errors: list[str] = []
    probes.page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    r = probes.new(raises=[1])
    delays = retry_ms(end, reports)
    assert delays[-2:] == [RETRY_CAP_MS, RETRY_CAP_MS]
    probes.page.clock.install()
    probes.page.add_init_script(random_at(end))
    probes.open(probes.path(client="head", f=[r]))

    for index, delay in enumerate(delays):
        warned(probes.page, index)
        # Its fetch done before the clock jumps past the 30 s a refresh may wait.
        probes.page.wait_for_function(
            "(index) => lf.streams[index].frames.some((f) => f.type === 'refresh')", arg=index, timeout=SCRIPT_MS
        )
        probes.page.clock.run_for(300)
        until_ended(probes.page, r, index + 1)
        probes.page.clock.run_for(round(delay) + 700)
        created(probes.page, index + 2)
    warned(probes.page, reports)
    found = streams(probes.page)

    warnings = [next(frame for frame in stream["frames"] if frame["type"] == "warning") for stream in found]
    assert [json.loads(frame["data"]) for frame in warnings] == [{"failed_refs": [ref(r)]}] * (reports + 1)
    gaps = [later["created"] - frame["at"] for frame, later in zip(warnings, found[1:], strict=False)]
    assert gaps == pytest.approx(delays, abs=CLOCK_SLACK_MS)
    assert len([error for error in errors if ref(r) in error]) == reports + 1
    assert "refresh-all" not in frame_types(found)


@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("handover from a stream that can't vouch")
def test_a_fragment_injected_while_the_old_stream_retries_resumes_from_its_last_id(steady_probes: Probes) -> None:
    probes = steady_probes
    a, x = probes.new(), probes.new()
    # The first stream ends after its first frame, and EventSource waits 10 minutes to retry it.
    Answers(probes.page, first_frame_only(TEN_MINUTES_MS))
    open_page(probes, f=[a])
    probes.page.wait_for_function("() => lf.streams[0].errors.length > 0", timeout=SCRIPT_MS)

    probes.publish(a)
    insert(probes.page, render_probe(probes.page, x), at=now_ms() + TEN_MINUTES_MS)
    found = opened(probes.page, 2)
    shows(probes.page, a, "1")

    assert streams(probes.page)[0]["errors"][0]["state"] == 0
    assert since_of(found[1]) == since_of(found[0])


@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("handover from a stream that can't vouch")
def test_a_fragment_injected_while_the_old_stream_waits_to_reopen_resumes_from_its_last_id(
    steady_probes: Probes,
) -> None:
    probes = steady_probes
    a, x = probes.new(), probes.new()
    # Its native retry is refused: the reopen waits about 10 s.
    Answers(probes.page, first_frame_only(10), HTTPStatus.BAD_GATEWAY)
    open_page(probes, f=[a], init=random_at("high"))
    probes.page.wait_for_function("() => lf.streams[0].refused !== null", timeout=SCRIPT_MS)

    probes.publish(a)
    insert(probes.page, render_probe(probes.page, x), at=now_ms() + TEN_MINUTES_MS)
    found = opened(probes.page, 2)
    shows(probes.page, a, "1")

    assert since_of(found[1]) == since_of(found[0])


@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("handover from a stream that can't vouch")
def test_a_fragment_injected_while_the_old_stream_holds_its_id_resumes_from_it(probes: Probes) -> None:
    a, r, x = probes.new(), probes.new(raises=[1, 0]), probes.new()
    # The failed-ref handover waits about 10 s: the injected fragment's comes first.
    open_page(probes, f=[a, r], init=random_at("high"))
    warned(probes.page, 0)
    shows(probes.page, r, "1")
    next_heartbeat(probes.page)

    probes.publish(r)
    insert(probes.page, render_probe(probes.page, x), at=now_ms() + TEN_MINUTES_MS)
    found = opened(probes.page, 2)
    shows(probes.page, r, "2")

    (held,) = ids_after_first(found[0])
    assert since_of(found[1]) == held
    assert refs_of(found[1]) == [ref(a), ref(r), ref(x)]


@pytest.mark.spec(RECONNECTING)
@pytest.mark.required("handover from a stream that can't vouch")
@pytest.mark.timeout(60)
def test_a_fragment_injected_while_the_old_stream_is_open_on_a_stalled_worker_resumes_from_its_last_id(
    audited: Page, workers: tuple[Worker, Worker]
) -> None:
    worker, other = workers
    assert worker.proxy is not None
    probes = Probes(audited, worker.url)
    a, x = probes.new(), probes.new()
    held = Streams(audited)
    # The reopen after the refusal waits about 10 s: the worker's listener is back by then.
    open_page(probes, f=[a], init=random_at("high"))
    next_heartbeat(audited)

    # Its ids stop: the listener's PING goes unanswered.
    worker.proxy.stall()
    audited.wait_for_timeout(1500)
    last_id = int(streams(audited)[0]["frames"][-1]["id"])
    # Through the other worker: this one's bus connection never hears it.
    assert other.post(f"/probes/{a}/publish/", {}) == (HTTPStatus.OK, "published")
    held.holding = True
    insert(audited, render_probe(audited, x), at=now_ms() + TEN_MINUTES_MS)
    held.wait()
    # The stalled worker would refuse the connect after CONNECT_TIMEOUT: a proxy does it sooner,
    # and the client closes the old stream, so the reopen alone can bring the publish.
    held.refuse()
    audited.wait_for_function("() => lf.streams[0].closed !== null", timeout=SCRIPT_MS)
    worker.proxy.heal()
    reopen(worker, ref(a), last_id, within=10).close()
    assert len(streams(audited)) == len(["the first", "the refused handover"])
    opened(audited, 2, timeout=2 * FIRST_RETRY_MS[1])
    shows(audited, a, "1")
    found = streams(audited)

    assert [since_of(stream) for stream in found[1:]] == [last_id, last_id]


# The count of consecutive reports.


@pytest.mark.spec(UNSUBSCRIBED)
@pytest.mark.timeout(60)
def test_the_count_resets_on_a_stream_that_reports_no_failed_refs(probes: Probes) -> None:
    a, r, x = probes.new(), probes.new(raises=[1, 1, 0, 1]), probes.new()
    open_page(probes, f=[a, r], init=random_at("low"))
    warned(probes.page, 1)
    # The third stream reports none: its first event after its first frame is a heartbeat.
    opened(probes.page, 3)
    next_heartbeat(probes.page)
    probes.page.wait_for_function("() => lf.streams[2].frames.length >= 2", timeout=SCRIPT_MS)

    insert(probes.page, render_probe(probes.page, x))
    warned(probes.page, 3)
    created(probes.page, 5)

    assert asked(probes.page)[:3] == retry_ms("low", 2) + retry_ms("low", 1)


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_stream_that_ends_before_reporting_resets_the_count(probes: Probes) -> None:
    r = probes.new(raises=[1])
    # The failed-ref handover's stream sends its first frame and ends; its retry reports again.
    Answers(probes.page, None, first_frame_only(10))
    open_page(probes, f=[r], init=random_at("low"))
    warned(probes.page, 0)
    probes.page.wait_for_function(
        "() => lf.streams[1]?.frames.filter((f) => f.type === 'warning').length === 1", timeout=SCRIPT_MS
    )
    found = streams(probes.page)

    assert found[1]["errors"][0]["state"] == 0
    assert asked(probes.page) == retry_ms("low", 1) * 2


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_warning_naming_only_skipped_refs_resets_the_count(probes: Probes) -> None:
    r = probes.new(raises=[1])
    # The retry's stream reports only a skipped ref, then ends; its native retry reports r again.
    Answers(probes.page, None, first_frame_only(10, {"skipped_refs": [ref(r)]}))
    open_page(probes, f=[r], init=random_at("low"))
    warned(probes.page, 0)
    probes.page.wait_for_function(
        "() => lf.streams[1]?.frames.filter((f) => f.type === 'warning').length === 2", timeout=SCRIPT_MS
    )

    assert asked(probes.page) == retry_ms("low", 1) * 2


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_stream_the_client_closes_before_it_reports_resets_the_count(steady_probes: Probes) -> None:
    probes = steady_probes
    r, x = probes.new(raises=[1, 0, 1]), probes.new()
    open_page(probes, f=[r], init=random_at("low"))
    warned(probes.page, 0)
    # The retry's stream reports none, and sends nothing after its first frame for a long heartbeat.
    opened(probes.page, 2)
    # A change hands it over before then: it ends without a second event.
    insert(probes.page, render_probe(probes.page, x))
    warned(probes.page, 2)

    assert len(streams(probes.page)[1]["frames"]) == 1
    assert asked(probes.page) == retry_ms("low", 1) * 2


@pytest.mark.spec(UNSUBSCRIBED)
def test_each_connect_of_an_event_source_reports_on_its_own(probes: Probes) -> None:
    r, x = probes.new(raises=[0, 1]), probes.new()
    # The first connect reports r; EventSource's own retry reaches the worker and reports none.
    Answers(probes.page, first_frame_only(10, {"failed_refs": [ref(r)]}))
    open_page(probes, f=[r], init=random_at("low"))
    warned(probes.page, 0)
    probes.page.wait_for_function(
        "() => lf.streams[0].frames.filter((f) => f.type === 'heartbeat').length >= 3", timeout=SCRIPT_MS
    )
    insert(probes.page, render_probe(probes.page, x))
    warned(probes.page, 1)

    assert asked(probes.page) == retry_ms("low", 1) * 2


@pytest.mark.spec(UNSUBSCRIBED)
def test_a_reconnect_that_reports_failed_refs_again_doubles_the_delay(probes: Probes) -> None:
    r = probes.new(raises=[1])
    # The first connect reports r and ends; EventSource's own retry reaches the worker and reports it again.
    Answers(probes.page, first_frame_only(10, {"failed_refs": [ref(r)]}))
    open_page(probes, f=[r], init=random_at("low"))
    probes.page.wait_for_function(
        "() => lf.streams[0].frames.filter((f) => f.type === 'warning').length === 2", timeout=SCRIPT_MS
    )

    assert asked(probes.page)[:2] == retry_ms("low", 2)


# A stream that opens cancels the pending failed-ref handover.


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_a_stream_that_opens_while_no_element_is_new_cancels_the_failed_ref_handover(
    steady_probes: Probes,
) -> None:
    probes = steady_probes
    a, b, r = probes.new(), probes.new(), probes.new(raises=[1, 0])
    probes.page.clock.install()
    open_page(probes, f=[a, b, r], init=random_at("high"))
    warned(probes.page, 0)

    # A change that only removed a fragment: no element is new once its stream opens.
    probes.page.evaluate("(key) => lf.W(key).remove()", b)
    probes.page.clock.run_for(100)
    opened(probes.page, 2)
    probes.page.clock.run_for(round(retry_ms("high", 1)[0]) + 1000)
    probes.page.wait_for_timeout(1000)

    assert len(streams(probes.page)) == len(["the first", "the removal's"])


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_a_stream_that_opens_while_an_element_is_new_keeps_the_failed_ref_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    r = probes.new(raises=[1, 0])
    # Over the URL budget: the refs left out of every stream's URL stay new.
    keys = [r, *(uuid.uuid4().hex for _ in range(120))]
    probes.page.clock.install()
    open_page(probes, f=keys, init=random_at("high"))
    warning = warned(probes.page, 0)
    assert len(refs_of(streams(probes.page)[0])) < len(keys)

    probes.page.evaluate("(key) => lf.W(key).remove()", keys[1])
    probes.page.clock.run_for(100)
    opened(probes.page, 2)
    probes.page.clock.run_for(round(retry_ms("high", 1)[0]))
    found = created(probes.page, 3)

    assert found[2]["created"] - warning["at"] == pytest.approx(retry_ms("high", 1)[0], abs=CLOCK_SLACK_MS)
    assert "warning" not in {frame["type"] for frame in found[1]["frames"]}


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_a_second_warning_replaces_the_pending_failed_ref_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    r = probes.new(raises=[1])
    keys = [r, *(uuid.uuid4().hex for _ in range(120))]
    probes.page.clock.install()
    open_page(probes, f=keys, init=random_at("high"))
    warned(probes.page, 0)

    # Over the URL budget, the removal's stream keeps the retry pending, and reports r again.
    probes.page.evaluate("(key) => lf.W(key).remove()", keys[1])
    probes.page.clock.run_for(100)
    opened(probes.page, 2)
    warning = warned(probes.page, 1)
    first, second = retry_ms("high", 2)
    probes.page.clock.run_for(round(first) + 500)
    probes.page.wait_for_timeout(1000)
    assert len(streams(probes.page)) == len(["the first", "the removal's"])
    probes.page.clock.run_for(round(second - first))
    found = created(probes.page, 3)

    assert found[2]["created"] - warning["at"] == pytest.approx(second, abs=CLOCK_SLACK_MS)


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_eventsources_own_reconnect_cancels_the_failed_ref_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    r = probes.new()
    # The first connect reports r and ends; EventSource's own retry reaches the worker and opens.
    Answers(probes.page, first_frame_only(10, {"failed_refs": [ref(r)]}))
    probes.page.clock.install()
    open_page(probes, f=[r], init=FIRST_HIGH)
    warned(probes.page, 0)
    probes.page.wait_for_function(
        "() => lf.streams[0].frames.filter((f) => f.type === 'heartbeat').length >= 2", timeout=SCRIPT_MS
    )
    probes.page.clock.run_for(round(retry_ms("high", 1)[0]) + 2000)
    probes.page.wait_for_timeout(1000)

    assert len(streams(probes.page)) == 1


@pytest.mark.spec(SUBSCRIBING)
@pytest.mark.spec(UNSUBSCRIBED)
def test_a_reopen_after_a_refusal_cancels_the_failed_ref_handover(steady_probes: Probes) -> None:
    probes = steady_probes
    r = probes.new()
    # The first connect reports r and ends; EventSource's own retry is refused, and reopened after 1 s.
    Answers(probes.page, first_frame_only(10, {"failed_refs": [ref(r)]}), HTTPStatus.BAD_GATEWAY)
    probes.page.clock.install()
    open_page(probes, f=[r], init=FIRST_HIGH)
    warned(probes.page, 0)
    probes.page.wait_for_function("() => lf.streams[0].refused !== null", timeout=SCRIPT_MS)
    probes.page.clock.run_for(FIRST_RETRY_MS[0] + 500)
    opened(probes.page, 2)
    probes.page.clock.run_for(round(retry_ms("high", 1)[0]))
    probes.page.wait_for_timeout(1000)

    assert len(streams(probes.page)) == len(["the refused", "the reopen"])

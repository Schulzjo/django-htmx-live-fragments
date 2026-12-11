"""The fault rows that act on the bus, each converging under the oracle
(docs/spec/acceptance.md#fault-injection): two workers, a and b, each with `PubSubBackend`
through a Toxiproxy of its own, against each of CI's servers.

Bob's page is a probe page on a, with verify mode on. A probe's version lives in the worker
that renders it (`tests/project/testapp/probes.py`), so a test sets it there without
publishing, as a write that skips `refresh()` would, and publishes its topic through b, as
another request would: b serves no stream, so it has no listener, and its bus connection is
its publisher's alone. Every test ends with the oracle, and with each page audited.

What the server alone shows of these rows is in `tests/bus/`: `test_bus_faults.py`,
`test_bus_stalls.py` (the 60 s stall's heartbeats and their ids), `test_pubsub_publisher.py`
and `test_slow_publish.py`.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import redis
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import conf
from django_live_fragments.backends import pubsub
from tests.browser.oracle import ORACLE_SETTINGS
from tests.browser.probes import NO_JITTER
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.streams import since_of
from tests.browser.streams import streams
from tests.project.testapp.topics import probe_topic
from tests.pubsub_backends import FORCED
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import Page
    from playwright.sync_api import Route

    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.browser.oracle import Oracle
    from tests.workers import Worker

FAULT = "acceptance.md#fault-injection"
# A worker's listener is back at most RECONNECT_BACKOFF's cap plus PUBLISH_TIMEOUT, plus one
# connect, after the bus is (docs/spec/backends.md#the-two-backends); 500,000 topics take
# seconds more to subscribe on a loaded runner.
BACK_MS = 20_000
MANY_BACK_MS = 90_000
STALL_SECONDS = 60
# The invariant's T, and the bound of a fragment whose page's stream was refused: the reopen
# comes at most 60 s after the last refusal (docs/spec/acceptance.md#the-freshness-invariant).
T_MS = 15_000
REFUSED_BOUND_MS = 60_000 + T_MS
# Room for a loaded runner past a deadline under test, far from a request that hangs.
SLACK_SECONDS = 3
# Long enough for a frame the fault wrongly let through to arrive.
QUIET_MS = 1000
CLOCK_BEHIND = 1.5
# Past the 32 MB of confirmations one SUBSCRIBE of them all would queue, which the bus
# answers by closing the connection (docs/spec/backends.md#the-two-backends).
MANY_TOPICS = 500_000
LONG_LIVENESS_SECONDS = 30
LOAD_MS = 120_000

# The version the wrapper of `key` shows, or null while there is none.
VERSION = """(key) => document.querySelector(`[data-lf-fragment="testapp.probe"][data-lf-key="${key}"]`)
  ?.getAttribute('data-lf-version') ?? null"""
# Whether a stream of the page received `refresh-all` after the page time `after`.
REFRESHED_ALL_AFTER = """(after) => lf.streams.some(
  (s) => s.frames.some((f) => f.type === 'refresh-all' && f.at > after))"""


@pytest.fixture
def worker_options() -> list[str]:
    settings: dict[str, object] = {**ORACLE_SETTINGS}
    return serve_options(settings=settings)


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself."""
    client = redis.Redis.from_url(bus_url, socket_timeout=5)
    try:
        yield client
    finally:
        client.close()


def new_probe(worker: Worker) -> str:
    key = uuid.uuid4().hex
    set_version(worker, key, "v1")
    return key


def set_version(worker: Worker, key: str, version: str) -> None:
    """Sets the probe's version on `worker`, and publishes nothing."""
    assert worker.post(f"/probes/{key}/version/", {"version": version}) == (HTTPStatus.OK, "set")


def publish(worker: Worker, key: str) -> tuple[int, str]:
    """`refresh()` of the probe's topic in a request to `worker`: its status and body."""
    return worker.post(f"/probes/{key}/publish/", {})


def open_on(page: Page, worker: Worker, *keys: str) -> Probes:
    """A page of the probes `keys` on `worker`, verify mode on, once its stream is open."""
    probes = Probes(page, worker.url)
    open_page(probes, f=list(keys), verify="1")
    return probes


def shows(page: Page, key: str, version: str, timeout: float = SCRIPT_MS) -> None:
    page.wait_for_function(f"([key, version]) => ({VERSION})(key) === version", arg=[key, version], timeout=timeout)


def page_now(page: Page) -> float:
    now: float = page.evaluate("performance.now()")
    return now


def refreshed_all_after(page: Page, after: float, timeout: float) -> None:
    page.wait_for_function(REFRESHED_ALL_AFTER, arg=after, timeout=timeout)


def not_published(worker: Worker) -> list[str]:
    """The lines `refresh()` logged in `worker` for a failed publish, with their level."""
    return [line.strip() for line in worker.logged if "was not published" in line]


def lost(worker: Worker) -> list[str]:
    """The lines `worker`'s listener logged when it lost its bus connection."""
    return [line.strip() for line in worker.logged if "The bus listener lost its connection" in line]


def kept_its_stream(page: Page) -> None:
    """The page's one stream never ended: a stream the server ends is reconnected by
    EventSource, whose catch-up after a bus gap would send `refresh-all` too."""
    assert [stream["errors"] for stream in streams(page)] == [[]]


def warmed(worker: Worker) -> None:
    """`worker`'s publisher connected, as a worker's is once it has published."""
    assert publish(worker, uuid.uuid4().hex) == (HTTPStatus.OK, "published")


# ---- Kill the bus server mid-stream, restart it ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(240)
@pytest.mark.parametrize("topics", [0, MANY_TOPICS], ids=["plain", "500k-topics"])
def test_a_bus_killed_mid_stream_and_restarted_refreshes_every_page(
    oracle: Oracle,
    page: Page,
    workers: tuple[Worker, Worker],
    restart_bus: Callable[[], None],
    topics: int,
) -> None:
    a, b = workers
    if topics:
        # a's listener serves them, and subscribes them all again when it reconnects.
        response = page.request.post(
            f"{a.url}/listener/topics/", form={"prefix": uuid.uuid4().hex, "count": str(topics)}, timeout=LOAD_MS
        )
        assert (response.status, response.text()) == (HTTPStatus.OK, "subscribed")
    on_a, on_b = new_probe(a), new_probe(b)
    open_on(page, a, on_a)
    other = page.context.new_page()
    open_on(other, b, on_b)
    # Writes whose publishes the outage lost: only a `refresh-all` brings them.
    set_version(a, on_a, "v2")
    set_version(b, on_b, "v2")
    before = {view: page_now(view) for view in (page, other)}

    restart_bus()

    for view, key in ((page, on_a), (other, on_b)):
        refreshed_all_after(view, before[view], MANY_BACK_MS if topics else BACK_MS)
        shows(view, key, "v2")
        kept_its_stream(view)
    oracle.check()
    audit(page)
    audit(other)


# ---- Stall the bus connection for 60 s ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(180)
def test_a_60_s_stall_of_a_workers_bus_connection_ends_in_refresh_all(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker]
) -> None:
    a, b = workers
    assert a.proxy is not None
    key = new_probe(a)
    open_on(page, a, key)

    a.proxy.stall()
    set_version(a, key, "v2")
    # It reaches the bus through b; a's listener, stalled, never sees it.
    assert publish(b, key) == (HTTPStatus.OK, "published")
    page.wait_for_timeout(STALL_SECONDS * 1000)
    assert page.evaluate(VERSION, key) == "v1"
    # Healing the proxy closes every connection through it: only a loss logged before the
    # heal is one the listener noticed, by its PING going unanswered.
    noticed = lost(a)
    healed = page_now(page)
    a.proxy.heal()

    assert len(noticed) == 1
    refreshed_all_after(page, healed, BACK_MS)
    shows(page, key, "v2")
    kept_its_stream(page)
    oracle.check()
    audit(page)


# ---- Bus unreachable for everyone during refresh() ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(90)
def test_a_publish_while_the_bus_is_unreachable_for_everyone_logs_and_converges(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker]
) -> None:
    a, b = workers
    assert a.proxy is not None
    assert b.proxy is not None
    key = new_probe(a)
    open_on(page, a, key)
    warmed(b)

    a.proxy.down()
    b.proxy.down()
    set_version(a, key, "v2")
    answered = publish(b, key)
    logged = not_published(b)
    down = page_now(page)
    a.proxy.up()
    b.proxy.up()

    assert answered == (HTTPStatus.OK, "published")
    assert logged == [f"ERROR: refresh('{probe_topic(key)}') was not published"]
    refreshed_all_after(page, down, BACK_MS)
    shows(page, key, "v2")
    kept_its_stream(page)
    oracle.check()
    audit(page)


# ---- Bus connection stalled during refresh() ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(90)
def test_a_publish_while_the_bus_is_stalled_returns_within_the_deadline_and_converges(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker]
) -> None:
    a, b = workers
    assert a.proxy is not None
    assert b.proxy is not None
    key = new_probe(a)
    open_on(page, a, key)
    warmed(b)

    a.proxy.stall()
    b.proxy.stall()
    set_version(a, key, "v2")
    started = time.monotonic()
    # Without the deadline the request hangs, and the worker's client gives up at 10 s.
    answered = publish(b, key)
    took = time.monotonic() - started
    logged = not_published(b)
    stalled = page_now(page)
    a.proxy.heal()
    b.proxy.heal()

    assert answered == (HTTPStatus.OK, "published")
    assert took < conf.PUBLISH_TIMEOUT + SLACK_SECONDS
    assert logged == [f"ERROR: refresh('{probe_topic(key)}') was not published"]
    refreshed_all_after(page, stalled, BACK_MS)
    shows(page, key, "v2")
    kept_its_stream(page)
    oracle.check()
    audit(page)


# ---- Bus connection stalled while a stream connects ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(150)
# The listener notices the stall only after LIVENESS_INTERVAL, here far past CONNECT_TIMEOUT:
# until then the connect's SUBSCRIBE waits on the stalled connection, and only
# CONNECT_TIMEOUT ends it.
@pytest.mark.parametrize(
    "worker_options",
    [serve_options(settings={**ORACLE_SETTINGS}, liveness_interval=LONG_LIVENESS_SECONDS)],
    ids=["liveness-30s"],
)
def test_a_stream_connecting_through_a_stalled_bus_is_refused_then_converges(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker]
) -> None:
    a, b = workers
    assert a.proxy is not None
    key = new_probe(a)
    # a's listener is live, as a worker's is while it serves other pages.
    assert a.post("/listener/topics/", {"prefix": uuid.uuid4().hex, "count": "1"}) == (HTTPStatus.OK, "subscribed")
    a.proxy.stall()
    probes = Probes(page, a.url)
    page.add_init_script(NO_JITTER)
    probes.open(probes.path(client="head", f=[key], verify="1"))
    page.wait_for_function(
        "() => lf.streams.length > 0 && lf.streams[0].refused !== null", timeout=SCRIPT_MS + conf.CONNECT_TIMEOUT * 1000
    )
    first = streams(page)[0]
    # Django logs each 503; WebKit doesn't report an EventSource's response to Playwright.
    refused = [line.strip() for line in a.logged if "/_live/stream/" in line]
    # A publish while the page has no stream: the reopen's catch-up brings it.
    set_version(a, key, "v2")
    assert publish(b, key) == (HTTPStatus.OK, "published")
    a.proxy.heal()

    shows(page, key, "v2", timeout=REFUSED_BOUND_MS)
    assert refused == ["Service Unavailable: /_live/stream/"]
    assert first["refused"] - first["created"] < (conf.CONNECT_TIMEOUT + SLACK_SECONDS) * 1000
    oracle.check()
    audit(page)


# ---- Bus unreachable for the publisher only ----


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(90)
def test_a_publish_unreachable_for_the_publisher_only_logs_and_waits_for_the_next(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker]
) -> None:
    a, b = workers
    assert b.proxy is not None
    key = new_probe(a)
    open_on(page, a, key)
    warmed(b)
    down = page_now(page)

    b.proxy.down()
    set_version(a, key, "v2")
    answered = publish(b, key)
    logged = not_published(b)
    b.proxy.up()

    assert answered == (HTTPStatus.OK, "published")
    assert logged == [f"ERROR: refresh('{probe_topic(key)}') was not published"]
    # a's listener kept its connection: nothing reaches the page, and no convergence is
    # asserted until the topic's next publish (the invariant's first exception).
    page.wait_for_timeout(QUIET_MS)
    assert not page.evaluate(REFRESHED_ALL_AFTER, down)
    assert publish(b, key) == (HTTPStatus.OK, "published")
    shows(page, key, "v2")
    oracle.check()
    audit(page)


# ---- Publisher's clock 1.5 s behind the web worker's ----


@pytest.fixture
def publisher(monkeypatch: pytest.MonkeyPatch, bus_library: str, bus_url: str) -> PubSubBackend:
    """`PubSubBackend` in this process, its clock `CLOCK_BEHIND` seconds behind the workers'."""
    given = {"BACKEND": FORCED[bus_library], "BACKEND_URL": bus_url}
    with override_settings(LIVE_FRAGMENTS=given):
        backend: PubSubBackend = import_string(FORCED[bus_library])()
    behind = SimpleNamespace(time=lambda: time.time() - CLOCK_BEHIND, monotonic=time.monotonic)
    monkeypatch.setattr(pubsub, "time", behind)
    return backend


def stamp_of(direct: redis.Redis, topic: str) -> int:
    """The time the publisher stamped its last publish to `topic` with, as the bus keeps it."""
    hashed = hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]
    return int(direct.get(f"lf:last:{hashed}") or 0)


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(60)
def test_a_publish_from_a_clock_1_5_s_behind_between_render_and_connect_is_caught_up(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker], publisher: PubSubBackend, direct: redis.Redis
) -> None:
    a, _ = workers
    key = new_probe(a)
    topic = probe_topic(key)
    probes = Probes(page, a.url)
    page.add_init_script(NO_JITTER)
    url = a.url + probes.path(client="head", f=[key], verify="1")

    def published_after_render(route: Route) -> None:
        # The server has rendered the page; it reaches the browser, and connects, after this.
        rendered = route.fetch()
        set_version(a, key, "v2")
        publisher.publish(topic)
        route.fulfill(response=rendered)

    page.route(lambda found: found == url, published_after_render)
    page.goto(url)
    page.wait_for_function("() => lf.streams.some((s) => s.opened !== null)", timeout=SCRIPT_MS)

    shows(page, key, "v2")
    first = streams(page)[0]
    # Stamped before the render: only the margin catches it up.
    assert stamp_of(direct, topic) < since_of(first)
    assert [json.loads(frame["data"]) for frame in first["frames"] if frame["type"] == "refresh"] == [
        [f"testapp.probe:{key}"]
    ]
    oracle.check()
    audit(page)

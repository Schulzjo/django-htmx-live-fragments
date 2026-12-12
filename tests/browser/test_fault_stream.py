"""The fault rows that act on the stream, each converging under the oracle
(docs/spec/acceptance.md#fault-injection): two workers, a and b, each with `PubSubBackend`
through a Toxiproxy of its own, against each of CI's servers.

Bob's page is a probe page on a, with verify mode on; where the fault sits between the
browser and a, the page is served through a Toxiproxy of its own (`browser_proxy`). A
probe's version lives in the worker that renders it (`tests/project/testapp/probes.py`), so
a test sets it there without publishing and publishes its topic elsewhere: through b, which
serves no stream, or from this process. Every test ends with the oracle, and with the page
audited.

What the server alone shows of these rows is in `tests/test_catch_up.py` (a reconnect's
`since` and its window), `tests/test_memory_backend.py` (the overflow) and
`tests/test_stream_rotation.py`.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest
import redis
from django.test import override_settings
from django.utils.module_loading import import_string

from django_live_fragments import conf
from tests.browser.oracle import ORACLE_SETTINGS
from tests.browser.probes import SCRIPT_MS
from tests.browser.probes import Probes
from tests.browser.probes import audit
from tests.browser.probes import open_page
from tests.browser.streams import ref
from tests.browser.streams import since_of
from tests.browser.streams import streams
from tests.project.testapp.topics import probe_topic
from tests.pubsub_backends import FORCED
from tests.toxiproxy import SECONDS as TOXIPROXY_SECONDS
from tests.workers import serve_options

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from playwright.sync_api import Page

    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.browser.oracle import Oracle
    from tests.toxiproxy import Proxy
    from tests.workers import Worker

FAULT = "acceptance.md#fault-injection"
# Long enough for a frame the fault wrongly let through, or a second `refresh-all`, to arrive.
QUIET_MS = 1000
# EventSource retries after the server's `retry:`, at most 10 s (docs/spec/stream.md#stream-lifecycle).
RETRY_MS = 10_000

# The version the wrapper of `key` shows, or null while there is none.
VERSION = """(key) => document.querySelector(`[data-lf-fragment="testapp.probe"][data-lf-key="${key}"]`)
  ?.getAttribute('data-lf-version') ?? null"""


@pytest.fixture
def worker_options() -> list[str]:
    return serve_options(settings={**ORACLE_SETTINGS})


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself."""
    client = redis.Redis.from_url(bus_url, socket_timeout=TOXIPROXY_SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def publisher(bus_library: str, bus_url: str) -> PubSubBackend:
    """`PubSubBackend` in this process, publishing straight to the bus server."""
    given = {"BACKEND": FORCED[bus_library], "BACKEND_URL": bus_url}
    with override_settings(LIVE_FRAGMENTS=given):
        backend: PubSubBackend = import_string(FORCED[bus_library])()
    return backend


def new_probe(worker: Worker, key: str | None = None, topic: str | None = None) -> str:
    """A probe at version v1 on `worker`, refreshing on `topic` if given, else on its key."""
    key = key or uuid.uuid4().hex
    if topic is not None:
        assert worker.post(f"/probes/{key}/", {"topic": topic}) == (HTTPStatus.OK, "planned")
    set_version(worker, key, "v1")
    return key


def set_version(worker: Worker, key: str, version: str) -> None:
    """Sets the probe's version on `worker`, and publishes nothing."""
    assert worker.post(f"/probes/{key}/version/", {"version": version}) == (HTTPStatus.OK, "set")


def publish(worker: Worker, topic: str) -> None:
    """`refresh()` of a probe topic in a request to `worker`."""
    assert worker.post(f"/probes/{topic}/publish/", {}) == (HTTPStatus.OK, "published")


def open_on(page: Page, url: str, keys: list[str]) -> None:
    """A page of the probes `keys` served from `url`, verify mode on, once its stream is open."""
    open_page(Probes(page, url), f=keys, verify="1")


def shows(page: Page, key: str, version: str, timeout: float = SCRIPT_MS) -> None:
    page.wait_for_function(f"([key, version]) => ({VERSION})(key) === version", arg=[key, version], timeout=timeout)


def stamp_of(direct: redis.Redis, topic: str) -> int:
    """The time the publisher stamped its last publish to `topic` with, as the bus keeps it."""
    hashed = hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]
    return int(direct.get(f"lf:last:{hashed}") or 0)


def refreshed(frames: list[dict[str, Any]]) -> set[str]:
    """Every ref the `refresh` frames among `frames` name."""
    return {named for frame in frames if frame["type"] == "refresh" for named in json.loads(frame["data"])}


def refreshes_all(page: Page) -> list[dict[str, Any]]:
    """Every `refresh-all` frame any stream of the page received."""
    return [frame for stream in streams(page) for frame in stream["frames"] if frame["type"] == "refresh-all"]


# ---- A drop, then a reconnect with Last-Event-ID ----

# The window before the last event that a reconnect also refreshes is `LIVENESS_INTERVAL` +
# `CATCH_UP_MARGIN` (docs/spec/stream.md#stream-lifecycle): 6 s on a worker that pings the
# bus every second. A publish 8 s before that event is outside it, on a loaded runner too,
# and inside twice the margin. The last event's id is the last PING the bus answered, before
# the publish that made the event: a publish followed by more than a PING's interval, and
# then that event, is stamped before its id and inside the margin.
LIVENESS_SECONDS = 1
WINDOW_MS = int((LIVENESS_SECONDS + conf.CATCH_UP_MARGIN) * 1000)
MARGIN_MS = int(conf.CATCH_UP_MARGIN * 1000)
EARLY_MS = WINDOW_MS + 2000
PINGED_MS = 2500
# The frames of stream 0 after its first `error`: those of EventSource's own retry.
AFTER_THE_DROP = """() => {
  const stream = lf.streams[0];
  const dropped = stream.errors[0].at;
  return stream.frames.filter((f) => f.at > dropped);
}"""


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "worker_options",
    [serve_options(settings={**ORACLE_SETTINGS}, liveness_interval=LIVENESS_SECONDS)],
    ids=["liveness-1s"],
)
def test_a_dropped_stream_reconnects_with_last_event_id_and_catches_up_only_what_it_missed(
    oracle: Oracle,
    page: Page,
    workers: tuple[Worker, Worker],
    browser_proxy: Callable[[str], Proxy],
    direct: redis.Redis,
) -> None:
    a, b = workers
    proxy = browser_proxy(a.url)
    # Published long before the last event, before its id inside the window, by the last
    # event itself, while the stream is down, never.
    early, window, last_event, dropped, quiet = (new_probe(a) for _ in range(5))
    open_on(page, proxy.url_for(a.url), [early, window, last_event, dropped, quiet])
    set_version(a, early, "v2")
    publish(b, early)
    shows(page, early, "v2")
    page.wait_for_timeout(EARLY_MS - PINGED_MS)
    set_version(a, window, "v2")
    publish(b, window)
    shows(page, window, "v2")
    page.wait_for_timeout(PINGED_MS)
    set_version(a, last_event, "v2")
    publish(b, last_event)
    shows(page, last_event, "v2")
    last = streams(page)[0]["frames"][-1]
    assert (last["type"], json.loads(last["data"])) == ("refresh", [ref(last_event)])
    last_id = int(last["id"])

    proxy.down()
    page.wait_for_function("() => lf.streams[0].errors.length > 0", timeout=SCRIPT_MS)
    set_version(a, dropped, "v2")
    publish(b, dropped)
    proxy.up()

    shows(page, dropped, "v2", timeout=RETRY_MS + SCRIPT_MS)
    page.wait_for_timeout(QUIET_MS)
    (stream,) = streams(page)
    retried: list[dict[str, Any]] = page.evaluate(AFTER_THE_DROP)
    # The retry resumes from the id of the last event, not from the URL's `since`, which is
    # older than the early publish: a catch-up from there would refresh it too.
    assert since_of(stream) < stamp_of(direct, probe_topic(early)) <= last_id - WINDOW_MS
    # Refreshed only through the margin: published before the id the retry resumes from.
    assert last_id - MARGIN_MS < stamp_of(direct, probe_topic(window)) < last_id
    assert (retried[0]["type"], int(retried[0]["id"])) == ("heartbeat", last_id)
    assert refreshed(retried) == {ref(window), ref(last_event), ref(dropped)}
    assert [error["state"] for error in stream["errors"]] == [0]
    assert refreshes_all(page) == []
    oracle.check()
    audit(page)


# ---- A client too slow to drain its queue ----

# Publishes past the overflow: the queue then holds `REFRESH_ALL` and one fewer topic.
PAST_THE_OVERFLOW = 10
# A queue read back unchanged this many times, this far apart, has taken every publish sent.
SETTLED_READS = 3
SETTLED_SECONDS = 0.05


def hold(worker: Worker, *, held: bool) -> None:
    """Holds back every stream's bytes on `worker`, as a client too slow to drain them does,
    or lets them go (`tests/project/held.py`)."""
    expected = "held" if held else "released"
    assert worker.post("/streams/hold/", {"held": "1" if held else "0"}) == (HTTPStatus.OK, expected)


def queued(worker: Worker) -> int:
    """The length of the queue of `worker`'s one subscription, once every publish sent has reached it."""
    reads: list[int] = []
    while len(reads) < SETTLED_READS or len(set(reads[-SETTLED_READS:])) > 1:
        status, body = worker.get("/listener/queues/")
        assert status == HTTPStatus.OK, (status, body)
        (length,) = json.loads(body)
        reads.append(length)
        time.sleep(SETTLED_SECONDS)
    return reads[-1]


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(120)
def test_a_client_too_slow_to_drain_its_queue_gets_one_refresh_all(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker], publisher: PubSubBackend
) -> None:
    a, _ = workers
    busy, lost = new_probe(a), new_probe(a)
    open_on(page, a.url, [busy, lost])
    # A browser can fire `open` on the headers, before the first frame (Chromium and WebKit
    # do): that frame was sent before the hold, and is the only one, since nothing is
    # published, skipped or failed.
    page.wait_for_function("() => lf.streams[0].frames.length > 0", timeout=SCRIPT_MS)
    assert [frame["type"] for frame in streams(page)[0]["frames"]] == ["heartbeat"]
    before = 1

    hold(a, held=True)
    # The stream takes the first from its queue, and waits on its frame; the rest wait in the queue.
    for _ in range(conf.QUEUE_SIZE):
        publisher.publish(probe_topic(busy))
    assert queued(a) == conf.QUEUE_SIZE - 1
    # A write whose publish the overflow drops: only `refresh-all` brings it.
    set_version(a, lost, "v2")
    publisher.publish(probe_topic(lost))
    for _ in range(PAST_THE_OVERFLOW):
        publisher.publish(probe_topic(busy))
    assert queued(a) == PAST_THE_OVERFLOW
    assert len(streams(page)[0]["frames"]) == before
    hold(a, held=False)

    shows(page, lost, "v2")
    page.wait_for_timeout(QUIET_MS)
    (stream,) = streams(page)
    released = [frame["type"] for frame in stream["frames"][before:]]
    # The frame the stream waited on, the overflow, and what came after it.
    assert released == ["refresh", "refresh-all", *["refresh"] * (PAST_THE_OVERFLOW - 1)]
    assert stream["errors"] == []
    oracle.check()
    audit(page)


# ---- Planned rotation during a publish burst ----

# A heartbeat short enough for a rotation within seconds: `STREAM_MAX_AGE` must be more than
# twice it. The first rotation comes 8.8 to 13.2 s after the stream connects.
ROTATING: dict[str, object] = {"HEARTBEAT_SECONDS": 5, "STREAM_MAX_AGE": 11}
ROTATED_WITHIN_SECONDS = 11 * 1.2 + 10
# The burst goes on this long after the handover, through the new stream. Each write is
# published this many times, hundreds a second: a new stream's queue holds topics before
# its first frame is written.
AFTER_THE_HANDOVER_SECONDS = 1.0
PUBLISHES_PER_WRITE = 20
# A stream that received `rotate`, a stream created after it that has opened, and the
# rotated stream closed by the page: the handover is done.
HANDED_OVER = """() => lf.streams.some((s, i) => s.frames.some((f) => f.type === 'rotate') && s.closed !== null
  && lf.streams.slice(i + 1).some((n) => n.opened !== null))"""


@pytest.mark.spec(FAULT)
@pytest.mark.timeout(300)
@pytest.mark.parametrize("worker_options", [serve_options(settings=ROTATING)], ids=["max-age-11s"])
def test_a_planned_rotation_during_a_publish_burst_sends_no_refresh_all(
    oracle: Oracle, page: Page, workers: tuple[Worker, Worker], publisher: PubSubBackend
) -> None:
    a, _ = workers
    busy = new_probe(a)
    open_on(page, a.url, [busy])

    deadline = time.monotonic() + ROTATED_WITHIN_SECONDS
    handed_over: float | None = None
    version = 1
    while handed_over is None or time.monotonic() < handed_over + AFTER_THE_HANDOVER_SECONDS:
        assert time.monotonic() < deadline, "no handover"
        version += 1
        set_version(a, busy, f"v{version}")
        for _ in range(PUBLISHES_PER_WRITE):
            publisher.publish(probe_topic(busy))
        if handed_over is None and page.evaluate(HANDED_OVER):
            handed_over = time.monotonic()

    shows(page, busy, f"v{version}")
    assert refreshes_all(page) == []
    # The oracle's turns, on this heartbeat, run through more rotations.
    oracle.check()
    found = streams(page)
    assert len(found) >= len(["the first stream", "the stream it handed over to"])
    assert [stream["errors"] for stream in found] == [[] for _ in found]
    assert refreshes_all(page) == []
    audit(page)

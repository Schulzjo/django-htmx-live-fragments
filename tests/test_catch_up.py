"""Catch-up on connect, `refresh-all` in its place, the connect's deadline and the stream's ids.

See docs/spec/stream.md#stream-lifecycle, docs/spec/stream.md#the-stream-view and
docs/spec/wire-format.md#time. Times are in milliseconds. The fragments touch no database.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import math
import os
import re
import threading
import time
from http import HTTPStatus
from typing import TYPE_CHECKING
from typing import Any

import pytest
from django.core.signals import request_finished
from django.test import AsyncClient
from django.test import RequestFactory
from django.test import override_settings

from django_live_fragments import LiveFragment
from django_live_fragments import conf
from django_live_fragments import stream
from django_live_fragments.backends import get_backend
from django_live_fragments.backends.base import REFRESH_ALL
from django_live_fragments.fragments import fragment_class
from django_live_fragments.rendering import render_fragment
from tests.backends import LATE_TOPIC
from tests.backends import ClockBackend
from tests.backends import ConnectFaultBackend
from tests.backends import TrackingBackend
from tests.backends import publish_at
from tests.sse import AsgiConnection
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.sse import Frame

LIFECYCLE = "stream.md#stream-lifecycle"
VIEW = "stream.md#the-stream-view"
TIME = "wire-format.md#time"

URL = "/_live/stream/"
MARGIN = int(conf.CATCH_UP_MARGIN * 1000)
TTL = int(conf.LAST_PUBLISHED_TTL * 1000)

# Topics no ref name contains.
TOPIC_A = "topic-a-5d1e"
TOPIC_B = "topic-b-c07f"
TOPIC_C = "topic-c-8e42"


def define(name: str, topics: list[str]) -> None:
    """Register a public fragment named `name`, refreshed by `topics`."""
    attributes = {
        "name": name,
        "template": "testapp/_note.html",
        "allowed": lambda _: True,
        "refresh_on": lambda _: topics,
    }
    type(name.replace(".", "_"), (LiveFragment,), attributes)


@pytest.fixture(autouse=True)
def fragments(registry: None) -> None:
    define("cu.a", [TOPIC_A])
    define("cu.b", [TOPIC_B])
    define("cu.c", [TOPIC_C])
    define("cu.late", [LATE_TOPIC])


def live(backend: str, **given: object) -> Any:
    """`override_settings` with `tests.backends.<backend>` and short heartbeats, unless given."""
    return override_settings(
        LIVE_FRAGMENTS={"BACKEND": f"tests.backends.{backend}", "HEARTBEAT_SECONDS": 0.05, **given}
    )


@pytest.fixture
def memory() -> Iterator[TrackingBackend]:
    """A `MemoryBackend` as it is: its gap is its creation less the margin, its clock is now."""
    with live("TrackingBackend"):
        built = get_backend()
        assert type(built) is TrackingBackend
        yield built


@pytest.fixture
def clock() -> Iterator[ClockBackend]:
    """A backend with no gap and a confirmed time the test sets."""
    with live("ClockBackend"):
        built = get_backend()
        assert isinstance(built, ClockBackend)
        yield built


async def open_stream(query: str, **headers: str) -> StreamReader:
    response = await AsyncClient().get(f"{URL}?{query}", headers=headers)
    assert response.status_code == HTTPStatus.OK, response.status_code
    return StreamReader(response)


async def read(query: str, count: int = 3, last_event_id: str | None = None) -> list[Frame]:
    """The first `count` frames of a stream, which is then left."""
    headers = {} if last_event_id is None else {"Last-Event-ID": last_event_id}
    reader = await open_stream(query, **headers)
    try:
        return [await reader.frame() for _ in range(count)]
    finally:
        await reader.close()


def refs_of(frame: Frame) -> list[str]:
    assert frame.data is not None
    refs = json.loads(frame.data)
    assert isinstance(refs, list)
    return sorted(refs)


def events(frames: list[Frame]) -> list[str | None]:
    return [frame.event for frame in frames]


def render_page(*names: str) -> int:
    """Render each fragment as a page does, and return the page's `since`: its smallest `data-lf-at`."""
    request = RequestFactory().get("/page/")
    classes = [fragment_class(name) for name in names]
    html = "".join(render_fragment(cls(request)) for cls in classes if cls is not None)
    stamps = [int(stamp) for stamp in re.findall(r'data-lf-at="([0-9]+)"', html)]
    assert len(stamps) == len(names), html
    return min(stamps)


# ---- the required test ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("catch-up")
@pytest.mark.asyncio
async def test_catch_up_refreshes_exactly_the_fragment_published_after_render(memory: TrackingBackend) -> None:
    since = render_page("cu.a", "cu.b", "cu.c")
    # Nothing published in the margin before the request; cu.b long before it.
    publish_at(memory, TOPIC_B, since - MARGIN - 1_000)
    memory.publish(TOPIC_A)

    frames = await read(f"f=cu.a&f=cu.b&f=cu.c&since={since}")

    assert events(frames) == ["heartbeat", "refresh", "heartbeat"]
    assert frames[0].id == str(since)
    assert refs_of(frames[1]) == ["cu.a"]


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("catch-up")
@pytest.mark.asyncio
async def test_a_page_with_no_publish_since_its_render_issues_zero_refreshes(memory: TrackingBackend) -> None:
    since = render_page("cu.a", "cu.b")
    publish_at(memory, TOPIC_B, since - MARGIN - 1_000)

    frames = await read(f"f=cu.a&f=cu.b&since={since}")

    assert events(frames) == ["heartbeat", "heartbeat", "heartbeat"]


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.required("catch-up")
@pytest.mark.asyncio
async def test_a_since_older_than_the_ttl_gets_refresh_all(clock: ClockBackend) -> None:
    # No gap: only the TTL can make catch-up impossible here.
    since = now_ms() - TTL - MARGIN - 1_000

    frames = await read(f"f=cu.a&since={since}")

    assert events(frames) == ["heartbeat", "refresh-all", "heartbeat"]
    assert frames[1].data == ""


# ---- the comparisons ----


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_a_topic_is_caught_up_only_after_since_less_the_margin(clock: ClockBackend) -> None:
    since = now_ms()
    publish_at(clock, TOPIC_A, since - MARGIN)
    publish_at(clock, TOPIC_C, since - MARGIN + 1)

    frames = await read(f"f=cu.a&f=cu.c&since={since}", count=2)

    assert frames[1].event == "refresh"
    assert refs_of(frames[1]) == ["cu.c"]


@pytest.mark.spec(TIME)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.parametrize(
    ("gap_offset", "second"),
    [
        pytest.param(None, "heartbeat", id="no gap"),
        pytest.param(-MARGIN, "heartbeat", id="gap at since less the margin"),
        pytest.param(-MARGIN + 1, "refresh-all", id="gap after since less the margin"),
    ],
)
@pytest.mark.asyncio
async def test_refresh_all_when_the_gap_is_after_since_less_the_margin(
    clock: ClockBackend, gap_offset: int | None, second: str
) -> None:
    since = now_ms()
    clock.gap = None if gap_offset is None else since + gap_offset

    frames = await read(f"f=cu.a&since={since}", count=2)

    assert frames[1].event == second


@pytest.mark.spec(TIME)
@pytest.mark.spec(LIFECYCLE)
@pytest.mark.parametrize(
    ("since_offset", "second"),
    [
        pytest.param(-TTL + MARGIN, "heartbeat", id="since less the margin at the TTL"),
        pytest.param(-TTL + MARGIN - 1, "refresh-all", id="since less the margin past the TTL"),
    ],
)
@pytest.mark.asyncio
async def test_refresh_all_when_since_less_the_margin_is_older_than_the_ttl(
    clock: ClockBackend, monkeypatch: pytest.MonkeyPatch, since_offset: int, second: str
) -> None:
    now = now_ms()
    monkeypatch.setattr(stream, "_now_ms", lambda: now)

    frames = await read(f"f=cu.a&since={now + since_offset}", count=2)

    assert frames[1].event == second


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.parametrize(
    ("query", "header"),
    [
        pytest.param("", None, id="missing"),
        pytest.param("since=", None, id="empty"),
        pytest.param("since=abc", None, id="letters"),
        pytest.param("since=%D9%A3", None, id="non-ASCII digit"),
        pytest.param("since=" + "9" * 16, None, id="16 digits"),
        pytest.param("since=-1", None, id="negative"),
        pytest.param("since={now}", "abc", id="malformed Last-Event-ID beside a good since"),
    ],
)
@pytest.mark.asyncio
async def test_refresh_all_when_since_is_missing_or_malformed(
    clock: ClockBackend, query: str, header: str | None
) -> None:
    # A catch-up would name cu.a.
    clock.publish(TOPIC_A)
    frames = await read(f"f=cu.a&{query.format(now=now_ms())}", last_event_id=header)

    assert events(frames) == ["heartbeat", "refresh-all", "heartbeat"]


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_catch_up_starts_from_last_event_id_over_since(clock: ClockBackend) -> None:
    last_event_id = now_ms()
    # After the URL's since less the margin, before the header's.
    publish_at(clock, TOPIC_B, last_event_id - 10_000)
    clock.publish(TOPIC_A)

    frames = await read(f"f=cu.a&f=cu.b&since={last_event_id - 30_000}", count=2, last_event_id=str(last_event_id))

    assert refs_of(frames[1]) == ["cu.a"]


# ---- refresh-all from the queue ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_a_queue_overflowed_before_the_catch_up_gets_refresh_all_in_its_place(memory: TrackingBackend) -> None:
    since = now_ms()
    # A catch-up would name cu.b: refresh-all must take its place, not follow it.
    memory.publish(TOPIC_B)
    reader = await open_stream(f"f=cu.a&f=cu.b&since={since}")
    # The body hasn't started: every publish waits in the queue, the last one overflows it.
    for _ in range(conf.QUEUE_SIZE + 1):
        memory.publish(TOPIC_A)
    try:
        frames = [await reader.frame() for _ in range(3)]
    finally:
        await reader.close()

    assert events(frames) == ["heartbeat", "refresh-all", "heartbeat"]


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_refresh_all_in_the_queue_later_sends_refresh_all(memory: TrackingBackend) -> None:
    reader = await open_stream(f"f=cu.a&since={now_ms()}")
    try:
        frames = [await reader.frame(), await reader.frame()]
        (subscription,) = memory.subscriptions
        # As a listener that reconnected puts it.
        subscription.queue.put_nowait(REFRESH_ALL)
        frames.append(await reader.frame())
    finally:
        await reader.close()

    assert events(frames) == ["heartbeat", "heartbeat", "refresh-all"]
    assert frames[2].data == ""
    assert frames[2].id is not None
    assert frames[2].id.isdigit(), frames[2].raw


# ---- the order and the deadline of the connect ----


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_publish_just_after_the_read_is_delivered() -> None:
    # The backend publishes right after reading the times: only a subscription made before
    # the read receives it.
    with live("LateReadBackend"):
        # Built before `since` is taken, or its gap is later than the margin allows.
        get_backend()
        frames = await read(f"f=cu.late&since={now_ms()}", count=2)

    assert frames[1].event == "refresh"
    assert refs_of(frames[1]) == ["cu.late"]


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_subscribe_comes_before_both_reads() -> None:
    with live("ConnectFaultBackend"):
        backend = get_backend()
        assert isinstance(backend, ConnectFaultBackend)
        await read(f"f=cu.a&since={now_ms()}", count=1)

    assert sorted(backend.calls) == ["last_gap", "last_published", "subscribe"]
    assert backend.calls[0] == "subscribe"


async def faulty_connect(
    monkeypatch: pytest.MonkeyPatch, delays: dict[str, float], raises: set[str]
) -> tuple[int, float, ConnectFaultBackend]:
    """The status of a connect whose steps stall or raise, how long it took, and the backend."""
    monkeypatch.setattr(conf, "CONNECT_TIMEOUT", 0.3)
    monkeypatch.setattr(ConnectFaultBackend, "delays", delays)
    monkeypatch.setattr(ConnectFaultBackend, "raises", frozenset(raises))
    timing = _Timing(monkeypatch)
    with live("ConnectFaultBackend"):
        backend = get_backend()
        assert isinstance(backend, ConnectFaultBackend)
        loop = asyncio.get_running_loop()
        started = loop.time()
        timing.start(started)
        try:
            async with asyncio.timeout(5):
                response = await AsyncClient().get(f"{URL}?f=cu.a&since={now_ms()}")
        finally:
            timing.mark("response")
            await timing.stop()
        took = loop.time() - started
    TIMELINES.append(timing.line(took))
    if response.status_code == HTTPStatus.OK:
        await StreamReader(response).close()
    return response.status_code, took, backend


# Diagnostics of this branch only: where a slow connect spends its time on a CI runner.
TIMELINES: list[str] = []


class _Timing:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.marks: list[tuple[str, float]] = []
        self.gc: list[str] = []
        self.lag = (0.0, 0.0)
        self._gc_started = 0.0
        self._started = 0.0
        self._monitor: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        connect, resolve, step = stream.connect, stream._resolve_refs, ConnectFaultBackend._step  # noqa: SLF001

        async def timed_connect(*args: Any, **kwargs: Any) -> Any:
            self.mark("connect entered")
            try:
                return await connect(*args, **kwargs)
            finally:
                self.mark("connect returned")

        def timed_resolve(*args: Any, **kwargs: Any) -> Any:
            self.mark(f"resolve started in {threading.current_thread().name}")
            try:
                return resolve(*args, **kwargs)
            finally:
                self.mark("resolve ended")

        async def timed_step(backend: ConnectFaultBackend, name: str) -> None:
            self.mark(f"{name} started")
            try:
                await step(backend, name)
            except asyncio.CancelledError:
                self.mark(f"{name} cancelled")
                raise
            self.mark(f"{name} ended")

        def finished(**_: object) -> None:
            self.mark(f"request_finished in {threading.current_thread().name}")

        self._finished = finished
        monkeypatch.setattr(stream, "connect", timed_connect)
        monkeypatch.setattr(stream, "_resolve_refs", timed_resolve)
        monkeypatch.setattr(ConnectFaultBackend, "_step", timed_step)

    def now(self) -> float:
        # Loop time is time.monotonic(), readable from any thread.
        return time.monotonic()

    def mark(self, what: str) -> None:
        self.marks.append((what, self.now()))

    def _on_gc(self, phase: str, info: dict[str, int]) -> None:
        if phase == "start":
            self._gc_started = self.now()
        else:
            took = (self.now() - self._gc_started) * 1000
            at = (self._gc_started - self._started) * 1000
            self.gc.append(f"gen{info['generation']} at {at:.0f} ms took {took:.1f} ms")

    async def _watch_loop(self) -> None:
        while True:
            before = self.now()
            await asyncio.sleep(0.01)
            lag = self.now() - before - 0.01
            if lag > self.lag[0]:
                self.lag = (lag, before - self._started)

    def start(self, started: float) -> None:
        self._started = started
        request_finished.connect(self._finished)
        gc.callbacks.append(self._on_gc)
        self._monitor = asyncio.get_running_loop().create_task(self._watch_loop())

    async def stop(self) -> None:
        request_finished.disconnect(self._finished)
        gc.callbacks.remove(self._on_gc)
        assert self._monitor is not None
        self._monitor.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._monitor

    def line(self, took: float) -> str:
        marks = ", ".join(f"{what} {(at - self._started) * 1000:.0f}" for what, at in self.marks)
        lag, at = self.lag
        return (
            f"took {took * 1000:.0f} ms | {marks} | worst loop lag {lag * 1000:.0f} ms at {at * 1000:.0f} | "
            f"gc: {'; '.join(self.gc) or 'none'} | threads {threading.active_count()}"
        )


@pytest.fixture(autouse=True, scope="module")
def _write_timelines() -> Iterator[None]:
    yield
    if (path := os.environ.get("LF_TIMING_FILE")) and TIMELINES:
        with open(path, "a") as file:  # noqa: PTH123
            file.writelines(f"{line}\n" for line in TIMELINES)


@pytest.mark.spec(VIEW)
@pytest.mark.parametrize(
    "delays",
    [
        pytest.param({"subscribe": math.inf}, id="subscribe never returns"),
        pytest.param({"last_published": math.inf}, id="the times never return"),
        pytest.param({"last_gap": math.inf}, id="the gap never returns"),
        pytest.param({"subscribe": 0.2, "last_published": 0.2}, id="each in time, together not"),
        pytest.param({"subscribe": 0.2, "last_gap": 0.2}, id="subscribe and the gap together"),
    ],
)
@pytest.mark.asyncio
async def test_503_when_the_connect_takes_longer_than_connect_timeout(
    monkeypatch: pytest.MonkeyPatch, delays: dict[str, float]
) -> None:
    status, took, backend = await faulty_connect(monkeypatch, delays, set())

    assert status == HTTPStatus.SERVICE_UNAVAILABLE
    assert took < 1, TIMELINES[-1]
    assert all(backend.closed(subscription) for subscription in backend.subscriptions)
    assert len(backend.subscriptions) == (0 if "subscribe" in delays and math.isinf(delays["subscribe"]) else 1)


@pytest.mark.spec(VIEW)
@pytest.mark.parametrize("step", ["subscribe", "last_published", "last_gap"])
@pytest.mark.asyncio
async def test_503_when_subscribe_or_a_read_fails(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    status, _, backend = await faulty_connect(monkeypatch, {}, {step})

    assert status == HTTPStatus.SERVICE_UNAVAILABLE
    assert len(backend.subscriptions) == (0 if step == "subscribe" else 1)
    assert all(backend.closed(subscription) for subscription in backend.subscriptions)


# ---- ids ----


@pytest.mark.spec(TIME)
@pytest.mark.parametrize(
    ("since", "first_id", "second"),
    [
        pytest.param("now", "now", "refresh", id="catch-up"),
        pytest.param(None, "0", "refresh-all", id="refresh-all"),
    ],
)
@pytest.mark.asyncio
async def test_the_frame_after_the_first_carries_the_confirmed_time(
    clock: ClockBackend, since: str | None, first_id: str, second: str
) -> None:
    now = str(now_ms())
    clock.publish(TOPIC_A)
    clock.clock = 111
    query = "f=cu.a" if since is None else f"f=cu.a&since={now}"
    reader = await open_stream(query)
    clock.clock = 222
    try:
        frames = [await reader.frame(), await reader.frame()]
    finally:
        await reader.close()

    assert frames[0].id == (now if first_id == "now" else first_id)
    assert frames[1].event == second
    assert frames[1].id == "222"


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_ids_stand_still_through_a_backlog() -> None:
    with live("ClockBackend", HEARTBEAT_SECONDS=25):
        backend = get_backend()
        assert isinstance(backend, ClockBackend)
        backend.clock = 111
        reader = await open_stream(f"f=cu.a&f=cu.c&since={now_ms()}")
    try:
        await reader.frame()
        # The body passes its catch-up, which is empty, and waits on the queue.
        waiting = asyncio.ensure_future(reader.frame())
        await asyncio.sleep(0.05)
        backend.clock = 222
        # Both reach the queue before the body wakes for the first.
        backend.publish(TOPIC_A)
        backend.publish(TOPIC_C)
        frames = [await waiting, await reader.frame()]
    finally:
        await reader.close()

    assert [refs_of(frame) for frame in frames] == [["cu.a"], ["cu.c"]]
    # The first refresh leaves cu.c in the queue: it keeps the value taken when the
    # subscription went live. The second empties it and takes the new one.
    assert [frame.id for frame in frames] == ["111", "222"]


@pytest.mark.spec(TIME)
@pytest.mark.asyncio
async def test_heartbeat_ids_advance_with_the_confirmed_time(clock: ClockBackend) -> None:
    clock.clock = 111
    reader = await open_stream(f"f=cu.a&since={now_ms()}")
    try:
        await reader.frame()
        # One heartbeat first: the body is past its catch-up, which takes a time of its own.
        assert (await reader.frame()).event == "heartbeat"
        clock.clock = 222
        heartbeat = await reader.frame()
    finally:
        await reader.close()

    assert heartbeat.event == "heartbeat"
    assert heartbeat.id == "222"


@pytest.mark.spec(VIEW)
@pytest.mark.asyncio
async def test_a_client_that_leaves_during_the_reads_leaves_no_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(conf, "CONNECT_TIMEOUT", 30)
    monkeypatch.setattr(ConnectFaultBackend, "delays", {"last_published": math.inf})
    with live("ConnectFaultBackend"):
        backend = get_backend()
        assert isinstance(backend, ConnectFaultBackend)
        connection = AsgiConnection(f"{URL}?f=cu.a&since={now_ms()}")
        connection.start()
        async with asyncio.timeout(5):
            await backend.reached["last_published"].wait()
        (subscription,) = backend.subscriptions
        open_before = not backend.closed(subscription)

        # Django's ASGI handler cancels the view on the disconnect.
        await connection.disconnect()

    assert open_before
    assert backend.closed(subscription)


# ---- faults ----


@pytest.mark.spec(LIFECYCLE)
@pytest.mark.asyncio
async def test_a_drop_then_a_reconnect_with_last_event_id(memory: TrackingBackend) -> None:
    page_since = now_ms()
    reader = await open_stream(f"f=cu.a&f=cu.b&f=cu.c&since={page_since}")
    try:
        await reader.frame()
        last = await reader.frame()
    finally:
        # The drop.
        await reader.close()
    assert last.event == "heartbeat"
    assert last.id is not None
    last_id = int(last.id)

    # Before the window, in it, and after the last event.
    publish_at(memory, TOPIC_B, last_id - MARGIN - 1_000)
    publish_at(memory, TOPIC_C, last_id - MARGIN + 1_000)
    memory.publish(TOPIC_A)
    # EventSource's retry repeats the URL, whose since the gap and the TTL leave alone.
    frames = await read(f"f=cu.a&f=cu.b&f=cu.c&since={page_since}", last_event_id=str(last_id))

    assert frames[0].id == str(last_id)
    assert events(frames) == ["heartbeat", "refresh", "heartbeat"]
    assert refs_of(frames[1]) == ["cu.a", "cu.c"]

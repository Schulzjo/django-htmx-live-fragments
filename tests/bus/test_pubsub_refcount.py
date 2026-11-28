"""`PubSubBackend`'s topics counted across streams, against real servers, with each client library.

A topic is subscribed with the first stream that needs it and unsubscribed after the last
(docs/spec/backends.md#what-a-backend-does). `subscribe`, `close()` and the queues keep the
interface's promises (docs/spec/backends.md#interface), and the command connections don't
grow with the streams (docs/spec/backends.md#the-two-backends).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
import uuid
from http import HTTPStatus
from importlib import import_module
from typing import TYPE_CHECKING
from typing import Any

import pytest
import redis
from django.conf import settings
from django.test import AsyncClient
from django.test import override_settings
from django.utils.deprecation import MiddlewareMixin
from django.utils.module_loading import import_string

from django_live_fragments import LiveFragment
from django_live_fragments import conf
from django_live_fragments.backends import get_backend
from django_live_fragments.backends import pubsub
from django_live_fragments.backends.base import CLOSED
from django_live_fragments.backends.base import REFRESH_ALL
from tests.pubsub_backends import FORCED
from tests.sse import AsgiConnection
from tests.sse import StreamReader
from tests.sse import now_ms

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    from django.http import HttpRequest
    from django.http import HttpResponse

    from django_live_fragments.backends.base import Subscription
    from django_live_fragments.backends.pubsub import PubSubBackend
    from tests.toxiproxy import Proxy

SECONDS = 5
INTERFACE = "backends.md#interface"
WHAT = "backends.md#what-a-backend-does"
BACKENDS = "backends.md#the-two-backends"
STREAM = "/_live/stream/"
STREAMS = 200
THIS = "tests.bus.test_pubsub_refcount"


@pytest.fixture(params=["redis", "valkey"])
def library(request: pytest.FixtureRequest) -> str:
    """The client library the backend is forced to; each test runs once per library."""
    name: str = request.param
    return name


@pytest.fixture
def direct(bus_url: str) -> Iterator[redis.Redis]:
    """A client of the bus server itself, for what the test observes."""
    client = redis.Redis.from_url(bus_url, socket_timeout=SECONDS)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def build(library: str) -> Callable[[str], PubSubBackend]:
    """Builds the backend for `library` on a URL, as `get_backend()` does from the settings."""

    def built(url: str) -> PubSubBackend:
        with override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": url}):
            backend: PubSubBackend = import_string(FORCED[library])()
        return backend

    return built


@pytest.fixture
def item_topic(registry: None) -> str:
    """The prefix of `rc.item`'s topics: the fragment `rc.item:<n>` refreshes on `<prefix>:<n>`."""
    prefix = a_topic()
    attributes = {
        "name": "rc.item",
        "template": "unused.html",
        "key_type": staticmethod(int),
        "allowed": lambda _: True,
        "refresh_on": lambda self: [f"{prefix}:{self.key}"],
    }
    type("RcItem", (LiveFragment,), attributes)
    return prefix


def hashed(topic: str) -> str:
    return hashlib.sha256(topic.encode("utf-8")).hexdigest()[:32]


def a_topic() -> str:
    return f"refcount:{uuid.uuid4().hex}"


def numsub(direct: redis.Redis, *topics: str) -> list[int]:
    """How many connections the bus has subscribed to each topic's channel."""
    counts: list[tuple[bytes, int]] = direct.pubsub_numsub(*(f"lf:{hashed(topic)}" for topic in topics))  # type: ignore[assignment]
    return [int(count) for _, count in counts]


def client_ids(direct: redis.Redis, kind: str | None = None) -> set[int]:
    """The ids of the server's connections, of one `kind` (`pubsub`, `normal`) or of all."""
    entries = direct.client_list(_type=kind) if kind else direct.client_list()
    return {int(entry["id"]) for entry in entries}


def calls(direct: redis.Redis, command: str) -> int:
    stats: dict[str, Any] = direct.info("commandstats")
    return int(stats.get(f"cmdstat_{command}", {}).get("calls", 0))


async def next_item(subscription: Subscription, within: float = SECONDS) -> str | object:
    return await asyncio.wait_for(subscription.queue.get(), within)


async def eventually(condition: Callable[[], bool], within: float = SECONDS) -> bool:
    deadline = time.monotonic() + within
    # The bus changes outside this process, which sets no event.
    while not condition() and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    return condition()


def live(library: str, url: str, **more: object) -> Any:
    return override_settings(LIVE_FRAGMENTS={"BACKEND": FORCED[library], "BACKEND_URL": url, **more})


# ---- the required test ----


@pytest.mark.spec(WHAT)
@pytest.mark.required("one subscription")
@pytest.mark.asyncio
async def test_200_concurrent_streams_share_one_subscription_and_leave_none_behind(
    item_topic: str, direct: redis.Redis, library: str, bus_url: str
) -> None:
    topics = [f"{item_topic}:{n}" for n in range(STREAMS)]
    before = client_ids(direct, "pubsub")
    with live(library, bus_url):
        since = now_ms()
        responses = await asyncio.gather(
            *(AsyncClient().get(f"{STREAM}?f=rc.item:{n}&since={since}") for n in range(STREAMS))
        )
        readers = [StreamReader(response) for response in responses]
        try:
            assert {response.status_code for response in responses} == {HTTPStatus.OK}
            assert {(await reader.frame()).event for reader in readers} == {"heartbeat"}
            opened = client_ids(direct, "pubsub") - before
            get_backend().publish(topics[7])
            frame = await readers[7].frame()
        finally:
            await asyncio.gather(*(reader.close() for reader in readers))

    assert len(opened) == 1
    assert (frame.event, json.loads(frame.data or "")) == ("refresh", ["rc.item:7"])
    assert await eventually(lambda: set(numsub(direct, *topics)) == {0})


entered = threading.Event()
release = threading.Event()


class HoldingMiddleware(MiddlewareMixin):
    """Holds the response phase open until the test has left; bounded, so no thread outlives a failure."""

    def process_response(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        entered.set()
        release.wait(SECONDS * 2)
        return response


@pytest.fixture
def gate() -> Iterator[None]:
    entered.clear()
    release.clear()
    yield
    release.set()


@pytest.mark.spec(WHAT)
@pytest.mark.required("one subscription")
@pytest.mark.usefixtures("gate")
@pytest.mark.asyncio
async def test_a_connect_whose_client_leaves_during_the_response_phase_leaves_no_subscription(
    item_topic: str, direct: redis.Redis, library: str, bus_url: str
) -> None:
    topic = f"{item_topic}:1"
    connection = AsgiConnection(f"{STREAM}?f=rc.item:1&since={now_ms()}")
    with live(library, bus_url), override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, f"{THIS}.HoldingMiddleware"]):
        connection.start()
        assert await eventually(entered.is_set)
        while_held = numsub(direct, topic)
        leaving = asyncio.ensure_future(connection.disconnect())
        # Django sees the disconnect while the response phase still runs, then drops the response.
        await asyncio.sleep(0.1)
        release.set()
        await leaving

    assert while_held == [1]
    assert connection.messages == []
    assert await eventually(lambda: numsub(direct, topic) == [0])


# ---- counted across streams ----


@pytest.mark.spec(WHAT)
@pytest.mark.asyncio
async def test_a_topic_is_unsubscribed_after_its_last_subscription_closes(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    topic = a_topic()
    first = await backend.subscribe([topic])
    sent = calls(direct, "subscribe")
    second = await backend.subscribe([topic])
    second_sent = calls(direct, "subscribe") - sent

    await first.close()
    # Time for an UNSUBSCRIBE sent at the first close to reach the bus.
    await asyncio.sleep(0.3)
    after_first = numsub(direct, topic)
    await second.close()

    assert second_sent == 0
    assert after_first == [1]
    assert await eventually(lambda: numsub(direct, topic) == [0])


@pytest.mark.spec(WHAT)
@pytest.mark.asyncio
async def test_a_topic_unsubscribed_and_subscribed_again_delivers(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    topic = a_topic()
    await (await backend.subscribe([topic])).close()
    assert await eventually(lambda: numsub(direct, topic) == [0])

    again = await backend.subscribe([topic])
    backend.publish(topic)
    assert await next_item(again) == topic

    # Subscribed again before the close's UNSUBSCRIBE goes out, which must then not be sent.
    await again.close()
    third = await backend.subscribe([topic])
    await asyncio.sleep(0.3)
    backend.publish(topic)
    assert await next_item(third) == topic


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_cancelled_subscribe_leaves_no_topic_subscribed(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    # Cancelled as CONNECT_TIMEOUT cancels it, while its SUBSCRIBE is on its way to the bus.
    backend = build(bus_proxy.url_for(bus_url))
    await backend.subscribe([a_topic()])
    topic = a_topic()
    sent = calls(direct, "subscribe")
    bus_proxy.latency(400, stream="upstream")
    subscribing = asyncio.ensure_future(backend.subscribe([topic]))
    await asyncio.sleep(0.1)

    subscribing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await subscribing
    assert await eventually(lambda: calls(direct, "subscribe") > sent)
    assert await eventually(lambda: numsub(direct, topic) == [0])
    # An UNSUBSCRIBE that overtook the confirmation would leave the listener counting the
    # topic as subscribed, and the next subscribe would send nothing.
    await asyncio.sleep(0.5)
    again = await backend.subscribe([topic])
    # Straight to the bus: the proxy still holds every command 400 ms.
    direct.publish(f"lf:{hashed(topic)}", "1")
    assert await next_item(again) == topic


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_subscribe_cancelled_while_the_listener_connects_leaves_no_topic_subscribed(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    # The first subscribe of a listener waits for its connect, which the latency slows.
    bus_proxy.latency(400, stream="upstream")
    backend = build(bus_proxy.url_for(bus_url))
    topic = a_topic()
    subscribing = asyncio.ensure_future(backend.subscribe([topic]))
    await asyncio.sleep(0.1)
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    assert not listener.live.is_set()

    subscribing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await subscribing
    # Returns once the listener's connect has subscribed what it serves.
    other = a_topic()
    await backend.subscribe([other])
    await asyncio.sleep(0.5)
    assert backend._listeners[asyncio.get_running_loop()] is listener  # noqa: SLF001
    assert numsub(direct, other) == [1]
    assert await eventually(lambda: numsub(direct, topic) == [0])


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_subscribe_that_raises_leaves_no_topic_counted(
    monkeypatch: pytest.MonkeyPatch,
    direct: redis.Redis,
    build: Callable[[str], PubSubBackend],
    library: str,
    bus_url: str,
) -> None:
    backend = build(bus_url)
    await backend.subscribe([a_topic()])
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    error = backend._library.ConnectionError  # noqa: SLF001
    topic = a_topic()

    async def failing(self: Any, *channels: Any, **kwargs: Any) -> None:
        msg = "the send failed"
        raise error(msg)

    with monkeypatch.context() as patched:
        patched.setattr(import_module(f"{library}.asyncio.client").PubSub, "subscribe", failing)
        with pytest.raises(error):
            await backend.subscribe([topic])

    assert backend._listeners[asyncio.get_running_loop()] is listener  # noqa: SLF001
    await (await backend.subscribe([topic])).close()
    assert await eventually(lambda: numsub(direct, topic) == [0])


# ---- close() ----


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_close_after_closed_opens_no_connection(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_url: str
) -> None:
    backend = build(bus_url)
    subscription = await backend.subscribe([a_topic()])
    task = backend._listeners[asyncio.get_running_loop()].task  # noqa: SLF001
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert subscription.queue.get_nowait() is CLOSED
    before = client_ids(direct)

    await subscription.close()
    await subscription.close()

    # Time for a command sent on the stopped listener's PubSub to open a connection.
    await asyncio.sleep(0.3)
    assert client_ids(direct) - before == set()


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_close_while_the_bus_is_down_never_raises(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    topic = a_topic()
    subscription = await backend.subscribe([topic])
    other = await backend.subscribe([a_topic()])
    keeper = await backend.subscribe([a_topic()])
    listener = backend._listeners[asyncio.get_running_loop()]  # noqa: SLF001
    bus_proxy.down()
    assert await eventually(lambda: not listener.live.is_set())

    await subscription.close()
    await subscription.close()
    await other.close()

    # Closed while the listener was away: its reconnect subscribes the topic no more.
    bus_proxy.up()
    assert await next_item(keeper, within=10) is REFRESH_ALL
    assert numsub(direct, topic) == [0]


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_close_returns_at_once_while_the_bus_is_slow(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    topic = a_topic()
    subscription = await backend.subscribe([topic])
    # Another subscribe's SUBSCRIBE takes 2.5 s to reach the bus, and waits for its confirmation.
    bus_proxy.latency(2500, stream="upstream")
    other = asyncio.ensure_future(backend.subscribe([a_topic()]))
    await asyncio.sleep(0.1)

    started = time.monotonic()
    await subscription.close()
    took = time.monotonic() - started

    assert took < 1
    await other
    assert await eventually(lambda: numsub(direct, topic) == [0])


# ---- the queue ----


@pytest.mark.spec(INTERFACE)
@pytest.mark.asyncio
async def test_a_stream_too_slow_to_drain_its_queue_gets_one_refresh_all(
    monkeypatch: pytest.MonkeyPatch, item_topic: str, direct: redis.Redis, library: str, bus_url: str
) -> None:
    # A PING every 0.1 s: the confirmed time says when every publish before it has arrived.
    monkeypatch.setattr(conf, "LIVENESS_INTERVAL", 0.1)
    topic = f"{item_topic}:1"
    channel = f"lf:{hashed(topic)}"
    with live(library, bus_url):
        response = await AsyncClient().get(f"{STREAM}?f=rc.item:1&since={now_ms()}")
        reader = StreamReader(response)
        try:
            assert (await reader.frame()).event == "heartbeat"
            direct.publish(channel, "1")
            assert (await reader.frame()).event == "refresh"
            # Not read while these arrive: the body waits at its last frame.
            with direct.pipeline(transaction=False) as pipe:
                for _ in range(conf.QUEUE_SIZE + 1):
                    pipe.publish(channel, "1")
                pipe.execute()
            published = now_ms()
            backend = get_backend()
            assert await eventually(lambda: backend.confirmed_time() > published)

            first = await reader.frame()
            with pytest.raises(TimeoutError):
                await reader.frame(within=1)
        finally:
            await reader.close()

    assert first.event == "refresh-all"


# ---- the command connections ----


@pytest.mark.spec(BACKENDS)
@pytest.mark.asyncio
async def test_command_connections_dont_grow_with_the_streams(
    direct: redis.Redis, build: Callable[[str], PubSubBackend], bus_proxy: Proxy, bus_url: str
) -> None:
    backend = build(bus_proxy.url_for(bus_url))
    topic = a_topic()
    await backend.subscribe([topic])
    before = client_ids(direct, "normal")
    # Every reply 100 ms late, so the reads of every stream are in flight together.
    bus_proxy.latency(100)

    await asyncio.gather(*(backend.last_published([topic]) for _ in range(STREAMS)))

    opened = client_ids(direct, "normal") - before
    assert 0 < len(opened) <= pubsub._COMMAND_CONNECTIONS  # noqa: SLF001
